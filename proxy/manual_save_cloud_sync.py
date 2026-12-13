"""NAS-resident 24/7 playlist auto-sync, backfill comparison & background download queue.

Runs inside the privileged gateway process on the NAS so scheduled playlist
monitoring, missing-track backfill, and lossless archival continue uninterrupted
even when every desktop client is closed or powered off.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata


DEFAULT_STATE_FILE = "/var/lib/fnmusic-ext/cloud-sync.json"
DEFAULT_MUSIC_DB = "/usr/local/apps/@appdata/trim.music/db/music.db"
MAX_LOGS = 200
MIN_INTERVAL_MIN = 5
MAX_INTERVAL_MIN = 1440
DEFAULT_INTERVAL_MIN = 15

_AUDIO_EXTENSIONS = frozenset({
    ".flac", ".mp3", ".wav", ".aac", ".m4a", ".ogg", ".opus", ".ape", ".alac", ".dsf",
})
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:/|、|,|&|\bfeat\.|\bft\.|\bwith\b)\s*",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")
_FS_UNSAFE_RE = re.compile(r'[\\/:*?"<>|]')
_FS_SEP_RE = re.compile(r"[_/、,]+")
_DB_ARTIST_SEP = "\x1f"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _format_log_time(ts_ms: int | None = None) -> str:
    sec = time.time() if ts_ms is None else ts_ms / 1000.0
    lt = time.localtime(sec)
    return f"{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}"


def normalize_match_text(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("\u00a0", " ")
    return _WS_RE.sub(" ", text).strip().casefold()


def normalize_fs_stem(value: object) -> str:
    text = str(value or "")
    text = _FS_UNSAFE_RE.sub("_", text)
    text = _FS_SEP_RE.sub(" ", text)
    return normalize_match_text(text)


def split_artist_tokens(artist_text: object) -> tuple[str, ...]:
    raw = unicodedata.normalize("NFKC", str(artist_text or ""))
    if _DB_ARTIST_SEP in raw:
        parts = raw.split(_DB_ARTIST_SEP)
    else:
        parts = _ARTIST_SPLIT_RE.split(raw)
    cleaned = [normalize_match_text(p) for p in parts]
    return tuple(p for p in cleaned if p)


def canonical_artist_key(artist_text: object) -> str:
    tokens = split_artist_tokens(artist_text)
    if not tokens:
        return ""
    return "|".join(sorted(set(tokens)))


def _strip_extension(path_str: str) -> str:
    base = path_str.replace("\\", "/").rsplit("/", 1)[-1]
    dot = base.rfind(".")
    return base[:dot] if dot > 0 else base


@dataclass(frozen=True)
class NasMatchRecord:
    guid: str
    title: str
    artists: str
    album: str
    format: str
    bit_depth: int
    sample_rate: int
    bitrate: int
    path: str

    def score(self) -> int:
        is_flac = 1_000_000_000 if self.format == "flac" else 0
        return is_flac + self.sample_rate * max(1, self.bit_depth) + (self.bitrate // 1000)

    def to_dict(self) -> dict:
        return {
            "guid": self.guid,
            "title": self.title,
            "artists": self.artists,
            "album": self.album,
            "format": self.format,
            "bit_depth": self.bit_depth,
            "sample_rate": self.sample_rate,
            "bitrate": self.bitrate,
            "path": self.path,
        }


def _pick_higher(existing: NasMatchRecord | None, candidate: NasMatchRecord) -> NasMatchRecord:
    if existing is None:
        return candidate
    return candidate if candidate.score() > existing.score() else existing


class NasLibraryIndex:
    """In-memory normalized index across official DB tracks & physical audio filenames."""

    def __init__(self, records: Sequence[NasMatchRecord]) -> None:
        self.by_exact_pair: dict[tuple[str, str], NasMatchRecord] = {}
        self.by_sorted_artist_title: dict[tuple[str, str], NasMatchRecord] = {}
        self.by_stem: dict[str, NasMatchRecord] = {}
        self.by_title_only: dict[str, list[NasMatchRecord]] = {}
        self.total_records = len(records)

        for rec in records:
            ntitle = normalize_match_text(rec.title)
            nartist = normalize_match_text(rec.artists)
            if ntitle:
                if nartist:
                    pair = (nartist, ntitle)
                    self.by_exact_pair[pair] = _pick_higher(self.by_exact_pair.get(pair), rec)
                    akey = canonical_artist_key(rec.artists)
                    if akey:
                        apair = (akey, ntitle)
                        self.by_sorted_artist_title[apair] = _pick_higher(
                            self.by_sorted_artist_title.get(apair), rec
                        )
                    stem_key = normalize_fs_stem(f"{rec.artists} - {rec.title}")
                    if stem_key:
                        self.by_stem[stem_key] = _pick_higher(self.by_stem.get(stem_key), rec)
                self.by_title_only.setdefault(ntitle, []).append(rec)

            if rec.path:
                stem = _strip_extension(rec.path)
                nstem = normalize_fs_stem(stem)
                if nstem:
                    self.by_stem[nstem] = _pick_higher(self.by_stem.get(nstem), rec)
                if " - " in stem:
                    s_artist, s_title = stem.split(" - ", 1)
                    ns_artist = normalize_match_text(s_artist)
                    ns_title = normalize_match_text(s_title)
                    if ns_artist and ns_title:
                        spair = (ns_artist, ns_title)
                        self.by_exact_pair[spair] = _pick_higher(self.by_exact_pair.get(spair), rec)
                        sakey = canonical_artist_key(s_artist)
                        if sakey:
                            sapair = (sakey, ns_title)
                            self.by_sorted_artist_title[sapair] = _pick_higher(
                                self.by_sorted_artist_title.get(sapair), rec
                            )

    def match(self, title: str, artist: str) -> NasMatchRecord | None:
        ntitle = normalize_match_text(title)
        nartist = normalize_match_text(artist)
        if not ntitle:
            return None

        if nartist:
            hit = self.by_exact_pair.get((nartist, ntitle))
            if hit is not None:
                return hit
            akey = canonical_artist_key(artist)
            if akey:
                hit = self.by_sorted_artist_title.get((akey, ntitle))
                if hit is not None:
                    return hit
            stem_hit = self.by_stem.get(normalize_fs_stem(f"{artist} - {title}"))
            if stem_hit is not None:
                return stem_hit
            req_tokens = set(split_artist_tokens(artist))
            best: NasMatchRecord | None = None
            if req_tokens:
                for cand in self.by_title_only.get(ntitle, ()):
                    if cand.artists and (req_tokens & set(split_artist_tokens(cand.artists))):
                        best = _pick_higher(best, cand)
            if best is not None:
                return best
        else:
            cands = self.by_title_only.get(ntitle, ())
            if len(cands) == 1:
                return cands[0]
        return None


def load_nas_library_records(
    *,
    music_db_path: str | Path | None = None,
    target_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[list[NasMatchRecord], int]:
    """Load read-only official music.db records + recently written target_dir audio files."""
    records: list[NasMatchRecord] = []
    seen_paths: set[str] = set()
    seen_stems: set[str] = set()

    env = os.environ if environ is None else environ
    db_file = Path(str(music_db_path or env.get("FNMUSIC_MUSIC_DB") or DEFAULT_MUSIC_DB))
    if db_file.is_file():
        query = """
            SELECT t.guid, t.title, al.name AS album,
                   af.path, af.suffix, af.codec, af.bitrate, af.sample_rate, af.bit_depth,
                   (SELECT GROUP_CONCAT(a.name, char(31))
                      FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                     WHERE ta.track_id = t.id) AS artist_values
              FROM track t
              JOIN audio_file af ON af.id = t.audio_file_id
              LEFT JOIN album al ON al.id = t.album_id
             WHERE t.is_audio_file_deleted = 0
               AND t.is_admin_deleted = 0
               AND t.is_cue = 0
               AND af.is_physical_file_deleted = 0
        """
        try:
            with closing(sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=2.0)) as con:
                for row in con.execute(query):
                    guid, title, album, fpath, suffix, codec, bitrate, sr, bd, raw_artists = row
                    path_str = str(fpath or "")
                    if path_str:
                        seen_paths.add(path_str)
                    artist_display = " / ".join(
                        part.strip()
                        for part in str(raw_artists or "").split(_DB_ARTIST_SEP)
                        if part and part.strip()
                    )
                    fmt = str(suffix or codec or "").strip().lower().lstrip(".")
                    if not fmt and path_str and "." in path_str:
                        fmt = path_str.rsplit(".", 1)[-1].lower()
                    rec = NasMatchRecord(
                        guid=str(guid or ""),
                        title=str(title or ""),
                        artists=artist_display,
                        album=str(album or ""),
                        format=fmt,
                        bit_depth=int(bd or 0),
                        sample_rate=int(sr or 0),
                        bitrate=int(bitrate or 0),
                        path=path_str,
                    )
                    records.append(rec)
                    if path_str:
                        seen_stems.add(normalize_fs_stem(_strip_extension(path_str)))
        except sqlite3.Error:
            pass

    if target_dir:
        root = Path(str(target_dir))
        if root.is_dir():
            try:
                for entry in os.scandir(root):
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    ext = Path(entry.name).suffix.lower()
                    if ext not in _AUDIO_EXTENSIONS:
                        continue
                    full_path = entry.path
                    if full_path in seen_paths:
                        continue
                    stem = entry.name[: -len(ext)] if ext else entry.name
                    if normalize_fs_stem(stem) in seen_stems:
                        continue
                    if " - " in stem:
                        s_artist, s_title = stem.split(" - ", 1)
                    else:
                        s_artist, s_title = "", stem
                    records.append(
                        NasMatchRecord(
                            guid=f"fs:{entry.name}",
                            title=s_title.strip(),
                            artists=s_artist.strip(),
                            album="",
                            format=ext.lstrip("."),
                            bit_depth=0,
                            sample_rate=0,
                            bitrate=0,
                            path=full_path,
                        )
                    )
            except OSError:
                pass

    return records, len(records)


def classify_playlist_backfill(
    playlist_id: int,
    playlist_tracks: Sequence[Mapping],
    library_records: Sequence[NasMatchRecord],
    *,
    truncated: bool = False,
    nas_library_total: int | None = None,
) -> dict:
    index = NasLibraryIndex(library_records)
    present_count = 0
    missing_count = 0
    unavailable_count = 0
    items: list[dict] = []

    for track in playlist_tracks:
        title = str(track.get("title") or "")
        artist = str(track.get("artist") or "")
        playable = str(track.get("playable_status") or "").strip().lower()
        hit = index.match(title, artist)
        if hit is not None:
            status = "present"
            reason = "NAS 曲库已存在"
            present_count += 1
        elif playable in ("copyright", "unavailable"):
            status = "unavailable"
            reason = "网易云无版权" if playable == "copyright" else "网易云资源不可用"
            unavailable_count += 1
        else:
            status = "missing"
            reason = "NAS 曲库缺失，可补全"
            missing_count += 1
        items.append({
            "item": dict(track),
            "status": status,
            "reason": reason,
            "nas_match": hit.to_dict() if hit is not None else None,
        })

    return {
        "playlist_id": str(playlist_id),
        "total": len(playlist_tracks),
        "truncated": bool(truncated),
        "nas_library_total": len(library_records) if nas_library_total is None else int(nas_library_total),
        "present_count": present_count,
        "missing_count": missing_count,
        "unavailable_count": unavailable_count,
        "items": items,
    }


def _playlist_fingerprint(playlist_id: int, tracks: Sequence[Mapping]) -> str:
    joined = ",".join(str(int(t.get("song_id") or 0)) for t in tracks)
    return hashlib.sha256(f"{int(playlist_id)}:{joined}".encode("utf-8")).hexdigest()


def _format_save_summary(data: Mapping) -> str:
    parts: list[str] = []
    if data.get("quality_actual_status") == "reported" and data.get("quality_actual"):
        parts.append(str(data["quality_actual"]))
    fmt = str(data.get("format") or "").strip().upper()
    if fmt:
        parts.append(fmt)
    sr = data.get("sr")
    if isinstance(sr, int) and not isinstance(sr, bool) and sr > 0:
        khz = f"{sr / 1000.0:.1f}".rstrip("0").rstrip(".")
        parts.append(f"{khz}kHz")
    br = data.get("br")
    if isinstance(br, int) and not isinstance(br, bool) and br > 0:
        parts.append(f"{round(br / 1000.0)}k")
    return " · ".join(parts) if parts else "已保存到 NAS"


def resolve_default_state_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    explicit = (env.get("FNMUSIC_AUTO_SYNC_STATE_FILE") or "").strip()
    if explicit:
        return Path(explicit)
    jobs_db = (env.get("FNMUSIC_MANUAL_SAVE_JOBS_DB") or "").strip()
    if jobs_db:
        return Path(jobs_db).parent / "cloud-sync.json"
    return Path(DEFAULT_STATE_FILE)


def _atomic_write_json(path: Path, payload: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _default_backfill_state() -> dict:
    return {
        "running": False,
        "stop_requested": False,
        "playlist_id": None,
        "playlist_name": "",
        "quality": "auto",
        "total": 0,
        "done": 0,
        "published": 0,
        "conflict": 0,
        "failed": 0,
        "current_song_id": None,
        "current_song_title": "",
        "progress_text": "",
        "started_at": None,
        "finished_at": None,
        "items_status": {},
    }


class CloudSyncService:
    """Stateful NAS cloud auto-sync & backfill manager with daemon worker threads."""

    def __init__(
        self,
        *,
        state_path: Path | None = None,
        fetch_playlist_tracks: Callable[[int], tuple[list[dict], bool]],
        save_track_fn: Callable[[int, str | None], dict],
        load_library_fn: Callable[[], tuple[list[NasMatchRecord], int]],
        save_lock: threading.Lock | None = None,
        log_fn: Callable[[str], None] | None = None,
        now_ms_fn: Callable[[], int] = _now_ms,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._state_path = (
            resolve_default_state_path(environ=environ)
            if state_path is None
            else Path(state_path)
        )
        self._fetch_playlist_tracks = fetch_playlist_tracks
        self._save_track_fn = save_track_fn
        self._load_library_fn = load_library_fn
        self._save_lock = save_lock if save_lock is not None else threading.Lock()
        self._log_fn = log_fn
        self._now_ms = now_ms_fn

        self._state_lock = threading.RLock()
        self._sync_run_lock = threading.Lock()
        self._backfill_starting = False
        self._pending_sync_all = False
        self._pending_playlist_ids: list[int] = []
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._scheduler_thread: threading.Thread | None = None
        self._backfill_thread: threading.Thread | None = None

        self._state = self._load_or_init_state()

    def _load_or_init_state(self) -> dict:
        base = {
            "enabled": False,
            "interval_min": DEFAULT_INTERVAL_MIN,
            "next_run_at": None,
            "last_run_at": None,
            "subscriptions": {},
            "logs": [],
            "backfill": _default_backfill_state(),
        }
        try:
            raw = self._state_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError, UnicodeError):
            return base
        if not isinstance(parsed, Mapping):
            return base
        enabled = parsed.get("enabled") is True
        interval = parsed.get("interval_min")
        if type(interval) is int and not isinstance(interval, bool):
            interval = max(MIN_INTERVAL_MIN, min(MAX_INTERVAL_MIN, interval))
        else:
            interval = DEFAULT_INTERVAL_MIN
        subs_raw = parsed.get("subscriptions")
        subs: dict[str, dict] = {}
        if isinstance(subs_raw, Mapping):
            for key, row in subs_raw.items():
                if not isinstance(row, Mapping):
                    continue
                pid = row.get("playlist_id")
                if type(pid) is not int or isinstance(pid, bool) or pid <= 0:
                    continue
                known = [
                    int(x) for x in (row.get("known_song_ids") or [])
                    if type(x) is int and not isinstance(x, bool) and x > 0
                ]
                subs[str(pid)] = {
                    "playlist_id": pid,
                    "name": str(row.get("name") or f"歌单 {pid}"),
                    "last_fingerprint": row.get("last_fingerprint") if isinstance(row.get("last_fingerprint"), str) else None,
                    "last_track_count": int(row.get("last_track_count") or 0),
                    "synced_count": int(row.get("synced_count") or 0),
                    "last_checked_at": row.get("last_checked_at") if type(row.get("last_checked_at")) is int else None,
                    "last_synced_at": row.get("last_synced_at") if type(row.get("last_synced_at")) is int else None,
                    "last_status": row.get("last_status") if row.get("last_status") in ("idle", "up-to-date", "synced", "error") else "idle",
                    "last_message": str(row.get("last_message") or ""),
                    "known_song_ids": known,
                }
        logs = [str(line) for line in (parsed.get("logs") or []) if isinstance(line, str)][-MAX_LOGS:]
        bf = _default_backfill_state()
        raw_bf = parsed.get("backfill")
        if isinstance(raw_bf, Mapping):
            bf.update({
                "playlist_id": raw_bf.get("playlist_id") if type(raw_bf.get("playlist_id")) is int else None,
                "playlist_name": str(raw_bf.get("playlist_name") or ""),
                "quality": str(raw_bf.get("quality") or "auto"),
                "total": int(raw_bf.get("total") or 0),
                "done": int(raw_bf.get("done") or 0),
                "published": int(raw_bf.get("published") or 0),
                "conflict": int(raw_bf.get("conflict") or 0),
                "failed": int(raw_bf.get("failed") or 0),
                "progress_text": (
                    "上次 NAS 重启中断了未完成的补全任务，可重新扫描继续"
                    if raw_bf.get("running") is True
                    else str(raw_bf.get("progress_text") or "")
                ),
                "started_at": raw_bf.get("started_at") if type(raw_bf.get("started_at")) is int else None,
                "finished_at": raw_bf.get("finished_at") if type(raw_bf.get("finished_at")) is int else None,
                "items_status": dict(raw_bf.get("items_status")) if isinstance(raw_bf.get("items_status"), Mapping) else {},
            })
        next_run = parsed.get("next_run_at") if type(parsed.get("next_run_at")) is int else None
        if enabled and next_run is None:
            next_run = self._now_ms() + interval * 60_000
        return {
            "enabled": enabled,
            "interval_min": interval,
            "next_run_at": next_run if enabled else None,
            "last_run_at": parsed.get("last_run_at") if type(parsed.get("last_run_at")) is int else None,
            "subscriptions": subs,
            "logs": logs,
            "backfill": bf,
        }

    def _persist_locked(self) -> None:
        try:
            _atomic_write_json(self._state_path, self._state)
        except OSError as exc:
            if self._log_fn is not None:
                self._log_fn(f"cloud-sync-persist-error class={type(exc).__name__}")

    def _append_log(self, msg: str) -> None:
        ts = self._now_ms()
        line = f"[{_format_log_time(ts)}] {msg}"
        with self._state_lock:
            logs: list[str] = self._state["logs"]
            logs.append(line)
            if len(logs) > MAX_LOGS:
                del logs[:-MAX_LOGS]
            self._persist_locked()

    def _running_sync_info(self) -> tuple[bool, int | None]:
        with self._state_lock:
            return bool(self._state.get("_sync_running")), self._state.get("_active_playlist_id")

    def get_state(self) -> dict:
        with self._state_lock:
            subs = [
                {
                    "playlist_id": row["playlist_id"],
                    "name": row["name"],
                    "last_fingerprint": row["last_fingerprint"],
                    "last_track_count": row["last_track_count"],
                    "synced_count": row["synced_count"],
                    "last_checked_at": row["last_checked_at"],
                    "last_synced_at": row["last_synced_at"],
                    "last_status": row["last_status"],
                    "last_message": row["last_message"],
                }
                for row in sorted(
                    self._state["subscriptions"].values(),
                    key=lambda item: int(item["playlist_id"]),
                )
            ]
            bf = dict(self._state["backfill"])
            bf["items_status"] = dict(bf.get("items_status") or {})
            return {
                "enabled": bool(self._state["enabled"]),
                "interval_min": int(self._state["interval_min"]),
                "running": bool(self._state.get("_sync_running")),
                "active_playlist_id": self._state.get("_active_playlist_id"),
                "next_run_at": self._state["next_run_at"],
                "last_run_at": self._state["last_run_at"],
                "subscriptions": subs,
                "backfill": bf,
                "logs": list(self._state["logs"]),
            }

    def set_config(self, *, enabled: bool | None = None, interval_min: int | None = None) -> dict:
        with self._state_lock:
            if interval_min is not None:
                clamped = max(MIN_INTERVAL_MIN, min(MAX_INTERVAL_MIN, int(interval_min)))
                self._state["interval_min"] = clamped
            if enabled is not None:
                self._state["enabled"] = bool(enabled)
            if self._state["enabled"]:
                self._state["next_run_at"] = self._now_ms() + int(self._state["interval_min"]) * 60_000
            else:
                self._state["next_run_at"] = None
            self._persist_locked()
            enabled_now = bool(self._state["enabled"])
            interval_now = int(self._state["interval_min"])
        self._append_log(
            f"NAS 云端定时同步{'已开启' if enabled_now else '已暂停'}"
            f"（每 {interval_now} 分钟巡检一次）"
        )
        self._wake_event.set()
        return self.get_state()

    def clear_logs(self) -> dict:
        with self._state_lock:
            self._state["logs"] = []
            self._persist_locked()
        return self.get_state()

    def subscribe(self, playlist_id: int, *, name: str = "", baseline_only: bool = True) -> dict:
        pid = int(playlist_id)
        if pid <= 0:
            raise ValueError("invalid_playlist_id")
        clean_name = str(name or "").strip()[:120] or f"歌单 {pid}"
        now = self._now_ms()
        known_ids: list[int] = []
        fp: str | None = None
        count = 0
        status = "idle"
        msg = "已加入云端订阅，等待检查"

        if baseline_only:
            tracks, _truncated = self._fetch_playlist_tracks(pid)
            known_ids = [
                int(t["song_id"]) for t in tracks
                if type(t.get("song_id")) is int and t["song_id"] > 0
            ]
            fp = _playlist_fingerprint(pid, tracks)
            count = len(tracks)
            status = "up-to-date"
            msg = f"云端基线已建立（{count} 首，后续仅自动同步新增）"

        with self._state_lock:
            existing = self._state["subscriptions"].get(str(pid))
            self._state["subscriptions"][str(pid)] = {
                "playlist_id": pid,
                "name": clean_name,
                "last_fingerprint": fp if baseline_only else (existing["last_fingerprint"] if existing else None),
                "last_track_count": count if baseline_only else (existing["last_track_count"] if existing else 0),
                "synced_count": existing["synced_count"] if existing else 0,
                "last_checked_at": now if baseline_only else (existing["last_checked_at"] if existing else None),
                "last_synced_at": existing["last_synced_at"] if existing else None,
                "last_status": status if baseline_only else (existing["last_status"] if existing else "idle"),
                "last_message": msg if baseline_only else (existing["last_message"] if existing else msg),
                "known_song_ids": known_ids if baseline_only else (list(existing.get("known_song_ids") or []) if existing else []),
            }
            self._persist_locked()

        self._append_log(
            f"云端订阅歌单「{clean_name}」(#{pid})"
            + (f"：已建立 {count} 首基线，后续自动追新" if baseline_only else "：将在下次/立即检查全量缺失")
        )
        if not baseline_only:
            self.trigger_sync_async(pid)
        return self.get_state()

    def unsubscribe(self, playlist_id: int) -> dict:
        pid = int(playlist_id)
        removed_name = f"歌单 {pid}"
        with self._state_lock:
            row = self._state["subscriptions"].pop(str(pid), None)
            if row is not None:
                removed_name = str(row.get("name") or removed_name)
            self._persist_locked()
        if row is not None:
            self._append_log(f"已取消云端订阅歌单「{removed_name}」(#{pid})")
        return self.get_state()

    def _run_save_locked(self, song_id: int, quality: str | None) -> dict:
        self._save_lock.acquire()
        try:
            return self._save_track_fn(song_id, quality)
        finally:
            self._save_lock.release()

    def _enqueue_sync(self, target_playlist_id: int | None) -> None:
        with self._state_lock:
            if target_playlist_id is None:
                self._pending_sync_all = True
                self._pending_playlist_ids.clear()
            elif not self._pending_sync_all:
                pid = int(target_playlist_id)
                if pid > 0 and pid not in self._pending_playlist_ids:
                    self._pending_playlist_ids.append(pid)

    def _drain_sync_targets(self) -> list[int]:
        with self._state_lock:
            if self._pending_sync_all:
                self._pending_sync_all = False
                self._pending_playlist_ids.clear()
                return [int(r["playlist_id"]) for r in self._state["subscriptions"].values()]
            if self._pending_playlist_ids:
                out: list[int] = []
                for pid in self._pending_playlist_ids:
                    if str(pid) in self._state["subscriptions"]:
                        out.append(pid)
                self._pending_playlist_ids.clear()
                return out
            return []

    def sync_pass_blocking(self, target_playlist_id: int | None = None) -> dict:
        self._enqueue_sync(target_playlist_id)
        if not self._sync_run_lock.acquire(blocking=False):
            return self.get_state()
        try:
            while not self._stop_event.is_set():
                target_ids = self._drain_sync_targets()
                if not target_ids:
                    break
                with self._state_lock:
                    self._state["_sync_running"] = True

                records, _ = self._load_library_fn()
                lib_index = NasLibraryIndex(records)

                for pid in target_ids:
                    if self._stop_event.is_set():
                        break
                    with self._state_lock:
                        self._state["_active_playlist_id"] = pid
                        sub = self._state["subscriptions"].get(str(pid))
                        if sub is None:
                            continue
                        sub_name = str(sub.get("name") or f"歌单 {pid}")
                        prev_fp = sub.get("last_fingerprint")
                        known_set = set(int(x) for x in (sub.get("known_song_ids") or []))
                    try:
                        tracks, _truncated = self._fetch_playlist_tracks(pid)
                    except Exception as exc:  # noqa: BLE001 — isolated per-playlist status
                        self._append_log(f"巡检歌单「{sub_name}」失败：{type(exc).__name__}")
                        with self._state_lock:
                            sub = self._state["subscriptions"].get(str(pid))
                            if sub is not None:
                                sub["last_checked_at"] = self._now_ms()
                                sub["last_status"] = "error"
                                sub["last_message"] = "拉取网易云歌单失败"
                                self._persist_locked()
                        continue

                    fp = _playlist_fingerprint(pid, tracks)
                    if prev_fp == fp:
                        now = self._now_ms()
                        with self._state_lock:
                            sub = self._state["subscriptions"].get(str(pid))
                            if sub is not None:
                                sub["last_checked_at"] = now
                                sub["last_track_count"] = len(tracks)
                                sub["last_status"] = "up-to-date"
                                sub["last_message"] = f"无变化（共 {len(tracks)} 首）"
                                self._persist_locked()
                        self._append_log(f"巡检「{sub_name}」：无更新（{len(tracks)} 首）")
                        continue

                    all_track_ids = {
                        int(t["song_id"]) for t in tracks
                        if type(t.get("song_id")) is int and t["song_id"] > 0
                    }
                    candidates = [
                        t for t in tracks
                        if type(t.get("song_id")) is int
                        and t["song_id"] > 0
                        and t["song_id"] not in known_set
                    ]
                    saved_here = 0
                    conflict_here = 0
                    failed_here = 0
                    succeeded_ids = set(known_set)

                    with self._state_lock:
                        sub = self._state["subscriptions"].get(str(pid))
                        if sub is not None:
                            sub["last_track_count"] = len(tracks)
                            sub["last_message"] = f"正在对比检查 {len(candidates)} 首曲目…"
                            self._persist_locked()

                    for t in candidates:
                        if self._stop_event.is_set():
                            break
                        sid = int(t["song_id"])
                        title = str(t.get("title") or sid)
                        artist = str(t.get("artist") or "")
                        playable = str(t.get("playable_status") or "").strip().lower()

                        if lib_index.match(title, artist) is not None:
                            conflict_here += 1
                            succeeded_ids.add(sid)
                            continue
                        if playable in ("copyright", "unavailable"):
                            succeeded_ids.add(sid)
                            continue

                        try:
                            res = self._run_save_locked(sid, None)
                        except Exception as exc:  # noqa: BLE001 — isolated per-track retry next pass
                            failed_here += 1
                            self._append_log(f"自动同步「{artist} - {title}」异常：{type(exc).__name__}")
                            continue

                        if res.get("ok") is True:
                            saved_here += 1
                            succeeded_ids.add(sid)
                            now_save = self._now_ms()
                            with self._state_lock:
                                sub = self._state["subscriptions"].get(str(pid))
                                if sub is not None:
                                    sub["synced_count"] = int(sub.get("synced_count") or 0) + 1
                                    sub["last_synced_at"] = now_save
                                    sub["known_song_ids"] = sorted(succeeded_ids & all_track_ids)
                                    sub["last_status"] = "synced"
                                    sub["last_message"] = f"同步中：本轮已入库 {saved_here} 首"
                                    self._persist_locked()
                            spec = _format_save_summary(res.get("data") or {})
                            self._append_log(f"云端自动入库：{artist} - {title}（{spec}）")
                        elif res.get("code") == "conflict":
                            conflict_here += 1
                            succeeded_ids.add(sid)
                        else:
                            failed_here += 1
                            msg = str(res.get("message") or res.get("code") or "保存失败")
                            self._append_log(f"自动同步跳过/失败「{artist} - {title}」：{msg}")

                    next_known = sorted(succeeded_ids & all_track_ids)
                    all_clean = failed_here == 0
                    now = self._now_ms()
                    with self._state_lock:
                        sub = self._state["subscriptions"].get(str(pid))
                        if sub is not None:
                            sub["last_checked_at"] = now
                            sub["last_track_count"] = len(tracks)
                            sub["known_song_ids"] = next_known
                            if all_clean:
                                sub["last_fingerprint"] = fp
                            if saved_here > 0 and failed_here == 0:
                                sub["last_status"] = "synced"
                                sub["last_message"] = f"已自动入库 {saved_here} 首"
                            elif failed_here > 0:
                                sub["last_status"] = "error"
                                sub["last_message"] = f"入库 {saved_here} 首，{failed_here} 首待下次重试"
                            else:
                                sub["last_status"] = "up-to-date"
                                sub["last_message"] = f"已是最新（跳过 NAS 已有 {conflict_here} 首）"
                            self._persist_locked()

                    self._append_log(
                        f"巡检「{sub_name}」完成：新入库 {saved_here} 首，已存在跳过 {conflict_here} 首"
                        + (f"，待重试 {failed_here} 首" if failed_here else "")
                    )

                with self._state_lock:
                    self._state["last_run_at"] = self._now_ms()
                    if self._state["enabled"]:
                        self._state["next_run_at"] = (
                            self._state["last_run_at"] + int(self._state["interval_min"]) * 60_000
                        )
                    self._persist_locked()
            return self.get_state()
        finally:
            with self._state_lock:
                self._state["_sync_running"] = False
                self._state["_active_playlist_id"] = None
            self._sync_run_lock.release()

    def trigger_sync_async(self, playlist_id: int | None = None) -> dict:
        def worker() -> None:
            self.sync_pass_blocking(playlist_id)

        threading.Thread(target=worker, name="fnmusic-cloud-sync-now", daemon=True).start()
        return self.get_state()

    def scan_backfill(self, playlist_id: int) -> dict:
        pid = int(playlist_id)
        if pid <= 0:
            raise ValueError("invalid_playlist_id")
        tracks, truncated = self._fetch_playlist_tracks(pid)
        records, lib_total = self._load_library_fn()
        return classify_playlist_backfill(
            pid,
            tracks,
            records,
            truncated=truncated,
            nas_library_total=lib_total,
        )

    def start_backfill(
        self,
        playlist_id: int,
        *,
        playlist_name: str = "",
        quality: str = "auto",
        quality_map: Mapping[int | str, str] | None = None,
        song_ids: Sequence[int] | None = None,
    ) -> dict:
        pid = int(playlist_id)
        if pid <= 0:
            raise ValueError("invalid_playlist_id")
        q_clean = str(quality or "auto").strip().casefold() or "auto"
        q_overrides: dict[int, str] = {}
        if isinstance(quality_map, Mapping):
            for raw_k, raw_v in quality_map.items():
                try:
                    k_id = int(raw_k)
                except (TypeError, ValueError):
                    continue
                v_clean = str(raw_v or "").strip().casefold()
                if k_id > 0 and v_clean and v_clean != "auto":
                    q_overrides[k_id] = v_clean
        with self._state_lock:
            if self._state["backfill"].get("running") is True or self._backfill_starting:
                return {"started": False, "code": "busy", "message": "NAS 后台已有补全任务正在执行", "state": self.get_state()}
            self._backfill_starting = True

        try:
            scan = self.scan_backfill(pid)
            wanted = set(int(x) for x in song_ids) if song_ids else None
            targets = [
                entry["item"]
                for entry in scan["items"]
                if entry["status"] == "missing"
                and (wanted is None or int(entry["item"]["song_id"]) in wanted)
            ]

            now = self._now_ms()
            with self._state_lock:
                if self._state["backfill"].get("running") is True:
                    return {"started": False, "code": "busy", "message": "NAS 后台已有补全任务正在执行", "state": self.get_state()}
                bf = self._state["backfill"]
                bf.update({
                    "running": bool(targets),
                    "stop_requested": False,
                    "playlist_id": pid,
                    "playlist_name": str(playlist_name or f"歌单 {pid}").strip()[:120],
                    "quality": q_clean,
                    "total": len(targets),
                    "done": 0,
                    "published": 0,
                    "conflict": 0,
                    "failed": 0,
                    "current_song_id": None,
                    "current_song_title": "",
                    "progress_text": (
                        f"已提交 NAS 云端后台补全共 {len(targets)} 首缺失曲目（关闭电脑也会继续执行）"
                        if targets
                        else "当前歌单没有需要补全的缺失曲目"
                    ),
                    "started_at": now,
                    "finished_at": None if targets else now,
                    "items_status": {},
                })
                self._persist_locked()

                if not targets:
                    return {"started": False, "code": "nothing_missing", "message": "当前歌单没有需要补全的缺失曲目", "state": self.get_state()}

                def worker() -> None:
                    default_override = None if q_clean == "auto" else q_clean
                    try:
                        for idx, item in enumerate(targets, 1):
                            if self._stop_event.is_set():
                                break
                            with self._state_lock:
                                if self._state["backfill"].get("stop_requested") is True:
                                    bf = self._state["backfill"]
                                    bf["progress_text"] = (
                                        f"已手动停止补全：入库 {bf['published']} · 跳过 {bf['conflict']} · 失败 {bf['failed']}"
                                    )
                                    break
                                sid = int(item["song_id"])
                                title = str(item.get("title") or sid)
                                artist = str(item.get("artist") or "")
                                track_q = q_overrides.get(sid, default_override)
                                bf = self._state["backfill"]
                                bf["current_song_id"] = sid
                                bf["current_song_title"] = f"{artist} - {title}" if artist else title
                                bf["progress_text"] = f"NAS 正在补全 {idx}/{len(targets)}：{bf['current_song_title']}"
                                bf["items_status"][str(sid)] = {"state": "saving", "text": "NAS 抓取封装中…"}
                                self._persist_locked()

                            try:
                                res = self._run_save_locked(sid, track_q)
                            except Exception as exc:  # noqa: BLE001 — isolated per track
                                with self._state_lock:
                                    bf = self._state["backfill"]
                                    bf["done"] += 1
                                    bf["failed"] += 1
                                    bf["items_status"][str(sid)] = {"state": "error", "text": type(exc).__name__}
                                    self._persist_locked()
                                self._append_log(f"补全异常「{artist} - {title}」：{type(exc).__name__}")
                                continue

                            with self._state_lock:
                                bf = self._state["backfill"]
                                bf["done"] += 1
                                if res.get("ok") is True:
                                    bf["published"] += 1
                                    spec = _format_save_summary(res.get("data") or {})
                                    bf["items_status"][str(sid)] = {"state": "saved", "text": spec}
                                    log_msg = f"补全成功：{artist} - {title}（{spec}）"
                                elif res.get("code") == "conflict":
                                    bf["conflict"] += 1
                                    bf["items_status"][str(sid)] = {"state": "conflict", "text": "NAS 已存在同名文件"}
                                    log_msg = f"补全跳过（已存在）：{artist} - {title}"
                                else:
                                    bf["failed"] += 1
                                    msg = str(res.get("message") or res.get("code") or "保存失败")
                                    bf["items_status"][str(sid)] = {"state": "error", "text": msg}
                                    log_msg = f"补全失败「{artist} - {title}」：{msg}"
                                self._persist_locked()
                            self._append_log(log_msg)
                    finally:
                        fin = self._now_ms()
                        with self._state_lock:
                            bf = self._state["backfill"]
                            was_stopped = bf.get("stop_requested") is True
                            bf["running"] = False
                            bf["current_song_id"] = None
                            bf["current_song_title"] = ""
                            bf["finished_at"] = fin
                            if not was_stopped:
                                bf["progress_text"] = (
                                    f"NAS 云端补全完成：入库 {bf['published']} 首 · 已存在跳过 {bf['conflict']} 首 · 失败 {bf['failed']} 首"
                                )
                            final_msg = str(bf.get("progress_text") or "")
                            self._persist_locked()
                        if final_msg:
                            self._append_log(final_msg)

                thread = threading.Thread(target=worker, name="fnmusic-cloud-backfill", daemon=True)
                self._backfill_thread = thread
                thread.start()
        finally:
            with self._state_lock:
                self._backfill_starting = False

        self._append_log(f"开始云端歌单补全（歌单 #{pid}，缺失 {len(targets)} 首，策略={q_clean}）")
        return {"started": True, "code": "ok", "message": "", "state": self.get_state()}

    def stop_backfill(self) -> dict:
        with self._state_lock:
            bf = self._state["backfill"]
            if bf.get("running") is True:
                bf["stop_requested"] = True
                bf["progress_text"] = "正在当前曲目完成后停止补全…"
                self._persist_locked()
        return self.get_state()

    def start_scheduler(self, *, stop_event: threading.Event | None = None) -> threading.Thread:
        if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
            return self._scheduler_thread

        def loop() -> None:
            while not self._stop_event.is_set() and (stop_event is None or not stop_event.is_set()):
                wait_s = 5.0
                run_target: "int | None" = None
                should_run = False
                with self._state_lock:
                    if self._state["enabled"] and self._state["subscriptions"]:
                        now = self._now_ms()
                        next_at = self._state.get("next_run_at")
                        idle_ids = [
                            int(r["playlist_id"])
                            for r in self._state["subscriptions"].values()
                            if r.get("last_status") == "idle"
                        ]
                        if self._pending_sync_all:
                            should_run = True
                            run_target = None
                        elif self._pending_playlist_ids:
                            should_run = True
                            run_target = self._pending_playlist_ids[0]
                        elif next_at is None or now >= next_at:
                            should_run = True
                        elif idle_ids:
                            for idle_pid in idle_ids:
                                if idle_pid not in self._pending_playlist_ids:
                                    self._pending_playlist_ids.append(idle_pid)
                            should_run = True
                            run_target = idle_ids[0]
                        else:
                            wait_s = max(1.0, min(15.0, (next_at - now) / 1000.0))
                if should_run:
                    self.sync_pass_blocking(run_target)
                self._wake_event.wait(timeout=wait_s)
                self._wake_event.clear()

        t = threading.Thread(target=loop, name="fnmusic-cloud-sync-scheduler", daemon=True)
        self._scheduler_thread = t
        t.start()
        return t

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
