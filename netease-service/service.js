/**
 * NetEase music adapter service implementing fnmusic-ext HTTP contract
 * Powered by @neteasecloudmusicapienhanced/api
 */
const express = require('express');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const os = require('os');
const QRCode = require('qrcode');
const axios = require('axios');

const QUALITY_WHITELIST = new Set(['standard', 'higher', 'exhigh', 'lossless', 'hires', 'jymaster', 'sky']);
const TRANSIENT_UPSTREAM_CODES = new Set([-448, -447, -460, -462, 408, 429, 500, 502, 503, 504]);
const RATE_LIMIT_UPSTREAM_CODES = new Set([-448, -447, -460, -462, 429]);

const QUALITY_SLOTS = [
  ['l', 'standard', 'mp3', 128000],
  ['m', 'higher', 'mp3', 192000],
  ['h', 'exhigh', 'mp3', 320000],
  ['sq', 'lossless', 'flac', 999000],
  ['hr', 'hires', 'flac', 999000],
];

function nonnegativeIntOrZero(val) {
  try {
    const n = parseInt(val, 10);
    return Number.isFinite(n) && n > 0 ? n : 0;
  } catch {
    return 0;
  }
}

function artistCount(val) {
  const count = typeof val === 'string' && /^\d+$/.test(val) ? Number(val) : val;
  return Number.isSafeInteger(count) && count >= 0 ? count : null;
}

function mapQualitySlots(raw) {
  if (!raw || typeof raw !== 'object') return {};
  const out = {};
  for (const [field, tier, ext, nominalBr] of QUALITY_SLOTS) {
    const slot = raw[field];
    if (!slot || typeof slot !== 'object') continue;
    out[tier] = {
      ext,
      file_size: nonnegativeIntOrZero(slot.size),
      br: nonnegativeIntOrZero(slot.br) || nominalBr,
    };
  }
  return out;
}

function mapPrivilegeMaxbr(privilege) {
  if (!privilege || typeof privilege !== 'object') return 0;
  return nonnegativeIntOrZero(privilege.maxbr);
}

function computeManualSaveMeta(item, privilege = null, vipEntitled = true) {
  const priv = (privilege && typeof privilege === 'object')
    ? privilege
    : (item && typeof item.privilege === 'object' && item.privilege ? item.privilege : {});
  const maxBrLevel = String(priv.maxBrLevel || '').trim().toLowerCase();
  const plLevel = String(priv.plLevel || '').trim().toLowerCase();
  const dlLevel = String(priv.dlLevel || '').trim().toLowerCase();
  const maxbr = nonnegativeIntOrZero(priv.maxbr);
  const fee = (priv.fee !== undefined && priv.fee !== null)
    ? nonnegativeIntOrZero(priv.fee)
    : nonnegativeIntOrZero(item && item.fee);

  const hasSq = Boolean(item && item.sq)
    || maxBrLevel === 'lossless'
    || maxBrLevel === 'hires'
    || maxBrLevel === 'jymaster'
    || maxBrLevel === 'sky'
    || maxbr >= 999000;
  const hasHr = Boolean(item && item.hr)
    || maxBrLevel === 'hires'
    || maxBrLevel === 'jymaster';
  const hasJm = Boolean(item && (item.jm || item.jyeff))
    || maxBrLevel === 'jymaster';
  const hasSky = maxBrLevel === 'sky' || plLevel === 'sky' || dlLevel === 'sky';

  let maxQuality = 'standard';
  if (hasSky) {
    maxQuality = 'sky';
  } else if (hasJm) {
    maxQuality = 'jymaster';
  } else if (hasHr) {
    maxQuality = 'hires';
  } else if (hasSq) {
    maxQuality = 'lossless';
  } else if ((item && item.h) || maxBrLevel === 'exhigh' || maxbr >= 320000) {
    maxQuality = 'exhigh';
  } else if ((item && item.m) || maxBrLevel === 'higher' || maxbr >= 192000) {
    maxQuality = 'higher';
  }

  const rawSt = priv.st;
  const st = (rawSt !== undefined && rawSt !== null && rawSt !== '') ? Number(rawSt) : null;
  const freeTrialPriv = (priv.freeTrialPrivilege && typeof priv.freeTrialPrivilege === 'object')
    ? priv.freeTrialPrivilege
    : {};
  const resConsumable = Boolean(freeTrialPriv.resConsumable);

  let playableStatus = 'ok';
  if (st !== null && Number.isFinite(st) && st < 0) {
    playableStatus = 'copyright';
  } else if (fee === 4) {
    playableStatus = 'paid_album';
  } else if (resConsumable || (plLevel === 'none' && fee === 1) || (fee === 1 && !vipEntitled)) {
    playableStatus = 'vip_required';
  }

  return {
    has_sq: hasSq,
    has_hr: hasHr,
    has_jm: hasJm,
    has_sky: hasSky,
    max_quality: maxQuality,
    playable_status: playableStatus,
    fee,
  };
}

function mapSongDetail(item, privilege = null, vipEntitled = true) {
  const sid = item.id || item.song_id || 0;
  const songId = nonnegativeIntOrZero(sid);
  const name = String(item.name || item.title || item.song_name || '');
  const rawArtists = Array.isArray(item.ar)
    ? item.ar
    : (Array.isArray(item.artists) ? item.artists : []);
  const artists = rawArtists
    .filter(a => a && a.name)
    .map(a => ({
      id: nonnegativeIntOrZero(a.id),
      name: String(a.name),
    }));
  let artist = '';
  if (artists.length > 0) {
    artist = artists.map(a => a.name).join(' / ');
  } else if (item.artist) {
    artist = String(item.artist);
  }
  const al = item.al || item.album || {};
  const albumName = String(al.name || item.album_name || '');
  const albumPicUrl = String(al.picUrl || al.pic_url || item.album_pic_url || '');
  const durationMs = nonnegativeIntOrZero(item.dt || item.duration || 0);
  const priv = privilege || (typeof item.privilege === 'object' ? item.privilege : null);
  const meta = computeManualSaveMeta(item, priv, vipEntitled);
  return {
    song_id: songId,
    name,
    artist,
    artists,
    artist_id: artists.length > 0 ? artists[0].id : 0,
    album_name: albumName,
    album_id: nonnegativeIntOrZero(al.id || item.album_id || 0),
    album_pic_url: albumPicUrl,
    duration_ms: durationMs,
    has_sq: meta.has_sq,
    has_hr: meta.has_hr,
    has_jm: meta.has_jm,
    has_sky: meta.has_sky,
    max_quality: meta.max_quality,
    playable_status: meta.playable_status,
    qualities: mapQualitySlots(item),
    maxbr: mapPrivilegeMaxbr(priv),
    fee: meta.fee,
  };
}

function cleanLyric(rawLyric) {
  if (!rawLyric || typeof rawLyric !== 'string') return '';
  return rawLyric
    .split(/\r?\n/)
    .filter(line => {
      const trimmed = line.trim();
      if (!trimmed) return true;
      if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
        return false;
      }
      return true;
    })
    .join('\n');
}

function cookieToJson(cookie) {
  if (!cookie) return {};
  if (typeof cookie === 'object') return cookie;
  const out = {};
  cookie.split(';').forEach(pair => {
    const [k, ...v] = pair.trim().split('=');
    if (k) out[decodeURIComponent(k)] = decodeURIComponent(v.join('='));
  });
  return out;
}

function cookieObjToString(cookieObj) {
  if (!cookieObj || typeof cookieObj !== 'object') return '';
  return Object.entries(cookieObj)
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v || '')}`)
    .join('; ');
}

function createService(options = {}) {
  const sdk = options.sdk || require('@neteasecloudmusicapienhanced/api');
  const clock = options.clock || {
    now: () => Date.now(),
    monotonicMs: () => performance.now(),
  };
  const timeoutMs = options.timeoutMs || 10000;
  const retryDelayMs = options.retryDelayMs !== undefined ? options.retryDelayMs : 300;
  const cacheMax = options.cacheMax || 4096;

  const dataDir = options.dataDir || process.env.SOURCES_DATA_DIR || path.join(process.cwd(), 'sources-data');
  const defaultSessionFile = path.join(dataDir, 'netease', 'session.json');
  const sessionFile = options.sessionFile || process.env.NETEASE_SESSION_FILE || defaultSessionFile;
  const envFile = options.envFile !== undefined
    ? options.envFile
    : (process.env.FNMUSIC_ENV_FILE || '/repo/.env');

  let generation = 0;
  let session = null;
  let isInitializing = false;
  let initPromise = null;
  let isInitialized = false;

  // Playback resolution caches: key -> [data, expireMonotonicMs]
  const playbackCache = new Map();
  const inflightTasks = new Map();

  // State caches
  let cachedLoginState = null; // { loggedIn, expireMonotonicMs, uid, profile }
  let cachedVipState = null;   // { entitled, expireMonotonicMs }

  function loadSessionFromDisk() {
    try {
      if (fs.existsSync(sessionFile)) {
        const content = fs.readFileSync(sessionFile, 'utf-8');
        const data = JSON.parse(content);
        if (data && typeof data === 'object') {
          session = data;
          if (typeof data.generation === 'number') {
            generation = Math.max(generation, data.generation);
          }
          return session;
        }
      }
    } catch (err) {
      // ignore load errors
    }
    return null;
  }

  function saveSessionToDisk(newSessionData) {
    try {
      const dir = path.dirname(sessionFile);
      fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
      try {
        fs.chmodSync(dir, 0o700);
      } catch {}

      const tempFile = `${sessionFile}.${Date.now()}.tmp`;
      fs.writeFileSync(tempFile, JSON.stringify(newSessionData, null, 2), { mode: 0o600 });
      try {
        fs.chmodSync(tempFile, 0o600);
      } catch {}
      fs.renameSync(tempFile, sessionFile);
      session = newSessionData;
    } catch (err) {
      throw new Error(`Failed to persist session: ${err.message}`);
    }
  }

  function getCookieString() {
    if (!session) {
      loadSessionFromDisk();
    }
    if (session) {
      let cookie = session.cookie_str || (session.cookies ? cookieObjToString(session.cookies) : '');
      const deviceId = session.device_id || session.cookies?.deviceId;
      if (deviceId && !/(?:^|;\s*)deviceId=/.test(cookie)) {
        cookie += `${cookie ? '; ' : ''}deviceId=${encodeURIComponent(deviceId)}`;
      }
      if (cookie) return cookie;
    }
    return process.env.NETEASE_COOKIE || '';
  }

  function resetCaches(reason = '') {
    generation += 1;
    playbackCache.clear();
    cachedLoginState = null;
    cachedVipState = null;
  }

  // Initial setup: load session
  loadSessionFromDisk();

  async function ensureInitialized() {
    if (isInitialized) return true;
    if (initPromise) return initPromise;
    initPromise = (async () => {
      try {
        // Ensure SDK temporary directory in dedicated runtime
        const dedicatedTmp = path.join(dataDir, 'netease', 'tmp');
        fs.mkdirSync(dedicatedTmp, { recursive: true, mode: 0o700 });
        if (!process.env.TMPDIR) {
          process.env.TMPDIR = dedicatedTmp;
        }
        if (typeof sdk.generateConfig === 'function') {
          await sdk.generateConfig();
        } else {
          try {
            const genConfig = require('@neteasecloudmusicapienhanced/api/generateConfig');
            if (typeof genConfig === 'function') {
              await genConfig();
            }
          } catch {}
        }
        isInitialized = true;
        return true;
      } catch (err) {
        // initialization warning
        return false;
      } finally {
        initPromise = null;
      }
    })();
    return initPromise;
  }

  async function checkLoginStatus(forceFresh = false) {
    const nowMs = clock.monotonicMs();
    if (!forceFresh && cachedLoginState && cachedLoginState.expireMonotonicMs > nowMs) {
      return cachedLoginState;
    }
    const currentGen = generation;
    try {
      const cookie = getCookieString();
      const res = await sdk.login_status({ cookie, timeout: timeoutMs });
      if (currentGen !== generation) return checkLoginStatus(true);
      const profile = res && res.body && res.body.data && res.body.data.profile ? res.body.data.profile : null;
      const account = res && res.body && res.body.data && res.body.data.account ? res.body.data.account : null;
      const userId = profile && profile.userId ? profile.userId : (account && account.id ? account.id : 0);
      const loggedIn = Boolean(profile && userId);
      const ttlMs = loggedIn ? 300000 : 60000;
      cachedLoginState = {
        loggedIn,
        user_id: userId,
        nickname: profile ? profile.nickname || '' : '',
        profile,
        account,
        expireMonotonicMs: nowMs + ttlMs,
      };
      return cachedLoginState;
    } catch (err) {
      if (currentGen !== generation) return checkLoginStatus(true);
      cachedLoginState = {
        loggedIn: false,
        user_id: 0,
        nickname: '',
        profile: null,
        account: null,
        expireMonotonicMs: nowMs + 60000,
      };
      return cachedLoginState;
    }
  }

  async function checkVipEntitled(forceFresh = false) {
    const nowMs = clock.monotonicMs();
    if (!forceFresh && cachedVipState && cachedVipState.expireMonotonicMs > nowMs) {
      return cachedVipState.entitled;
    }
    const login = await checkLoginStatus(forceFresh);
    let entitled = false;
    if (login && login.profile) {
      entitled = nonnegativeIntOrZero(login.profile.vipType) > 0;
    }
    cachedVipState = {
      entitled,
      expireMonotonicMs: nowMs + 300000,
    };
    return entitled;
  }

  async function markNeedsVip(rows) {
    if (!Array.isArray(rows) || rows.length === 0) return rows;
    const isVip = await checkVipEntitled();
    if (isVip) return rows;
    for (const row of rows) {
      if (row && typeof row === 'object' && row.fee === 1) {
        row.needs_vip = true;
      }
    }
    return rows;
  }

  async function filterPlayableSongIds(ids) {
    if (!Array.isArray(ids) || ids.length === 0) return new Set();
    const cookie = getCookieString();
    let urlsData = null;
    try {
      const res = await sdk.song_url_v1({ id: ids.map(Number).join(','), level: 'standard', cookie, timeout: timeoutMs });
      if (res && res.body && Array.isArray(res.body.data)) {
        urlsData = res.body.data;
      }
    } catch {
      // Query exception should not disguise songs as unusable; fallback to song_url
      try {
        const res = await sdk.song_url({ id: ids.join(','), cookie, timeout: timeoutMs });
        if (res && res.body && Array.isArray(res.body.data)) {
          urlsData = res.body.data;
        }
      } catch {}
    }

    if (!Array.isArray(urlsData)) {
      // Query exception: cannot determine, so don't filter out all
      return new Set(ids.map(Number));
    }

    const login = await checkLoginStatus();
    const playable = new Set();
    for (const item of urlsData) {
      if (!item || typeof item !== 'object') continue;
      const sid = nonnegativeIntOrZero(item.id || item.song_id);
      if (!sid) continue;
      const url = item.url ? String(item.url).trim() : '';
      const code = item.code;
      const fee = nonnegativeIntOrZero(item.fee);
      const freeTrial = item.freeTrialInfo;

      if (!url || code === 404) continue;
      if (freeTrial && Object.keys(freeTrial).length > 0 && freeTrial !== 'null') continue;
      if (!login.loggedIn && fee !== 0 && fee !== 8) continue;

      playable.add(sid);
    }
    return playable;
  }

  function isTransientSdkError(err) {
    if (!err || typeof err !== 'object') return false;
    const bodyCode = Number(err.body && err.body.code);
    if (Number.isFinite(bodyCode) && TRANSIENT_UPSTREAM_CODES.has(bodyCode)) return true;
    const status = Number(err.status);
    if (Number.isFinite(status) && (status === 408 || status === 429 || status >= 500)) return true;
    const code = String(err.code || '');
    const msg = String(err.message || '');
    return code === 'ECONNABORTED' || code === 'ETIMEDOUT' || /timeout/i.test(msg);
  }

  async function callSdkWithRetry(fn, retries = 1) {
    let lastErr;
    for (let attempt = 0; attempt <= retries; attempt += 1) {
      try {
        return await fn();
      } catch (err) {
        lastErr = err;
        if (attempt >= retries || !isTransientSdkError(err)) {
          throw err;
        }
        if (retryDelayMs > 0) {
          await new Promise(resolve => setTimeout(resolve, retryDelayMs));
        }
      }
    }
    throw lastErr;
  }

  function hasEmbeddedTrackDetails(item) {
    if (!item || typeof item !== 'object') return false;
    const sid = nonnegativeIntOrZero(item.id || item.song_id);
    if (!sid || !(item.name || item.title || item.song_name)) return false;
    return (
      Array.isArray(item.ar)
      || Array.isArray(item.artists)
      || typeof item.artist === 'string'
      || Boolean(item.al || item.album || item.album_name)
      || Number.isFinite(Number(item.dt ?? item.duration ?? item.duration_ms))
    );
  }

  async function resolveTracksFromPlaylistDetail(pResp, targetIds, vipEntitled = true) {
    if (!Array.isArray(targetIds) || targetIds.length === 0) return [];
    const parsedIds = targetIds.map(nonnegativeIntOrZero).filter(x => x > 0);
    if (parsedIds.length === 0) return [];

    const pl = pResp && pResp.body && pResp.body.playlist ? pResp.body.playlist : {};
    const embeddedTracks = Array.isArray(pl.tracks) ? pl.tracks : [];
    const privileges = pResp && pResp.body && Array.isArray(pResp.body.privileges) ? pResp.body.privileges : [];
    const privMap = new Map();
    for (const p of privileges) {
      if (p && p.id) privMap.set(nonnegativeIntOrZero(p.id), p);
    }

    const rowMap = new Map();
    for (const item of embeddedTracks) {
      if (!hasEmbeddedTrackDetails(item)) continue;
      const sid = nonnegativeIntOrZero(item.id || item.song_id);
      if (sid && !rowMap.has(sid)) {
        rowMap.set(sid, mapSongDetail(item, privMap.get(sid), vipEntitled));
      }
    }

    const missingIds = parsedIds.filter(sid => !rowMap.has(sid));
    if (missingIds.length > 0) {
      const fetched = await batchSongDetails(missingIds, vipEntitled);
      for (const row of fetched) {
        if (row && row.song_id && !rowMap.has(row.song_id)) {
          rowMap.set(row.song_id, row);
        }
      }
    }
    return parsedIds.map(sid => rowMap.get(sid)).filter(Boolean);
  }

  async function batchSongDetails(ids, vipEntitled = true) {
    if (!Array.isArray(ids) || ids.length === 0) return [];
    const cookie = getCookieString();
    const parsedIds = ids.map(nonnegativeIntOrZero).filter(x => x > 0);
    if (parsedIds.length === 0) return [];

    const allRows = [];
    for (let i = 0; i < parsedIds.length; i += 100) {
      const batch = parsedIds.slice(i, i + 100);
      const res = await callSdkWithRetry(() => sdk.song_detail({ ids: batch.join(','), cookie, timeout: timeoutMs }));
      const songs = res && res.body && Array.isArray(res.body.songs) ? res.body.songs : [];
      const privileges = res && res.body && Array.isArray(res.body.privileges) ? res.body.privileges : [];
      const privMap = new Map();
      for (const p of privileges) {
        if (p && p.id) privMap.set(nonnegativeIntOrZero(p.id), p);
      }
      for (const s of songs) {
        if (s && s.id) {
          const sid = nonnegativeIntOrZero(s.id);
          allRows.push(mapSongDetail(s, privMap.get(sid), vipEntitled));
        }
      }
    }

    const rowMap = new Map();
    for (const r of allRows) {
      rowMap.set(r.song_id, r);
    }
    return parsedIds.map(sid => rowMap.get(sid)).filter(Boolean);
  }

  async function getSongUrlAsync(songId, quality, fresh = false, purpose = 'playback', contextGeneration = 0) {
    const sid = nonnegativeIntOrZero(songId);
    if (!sid) throw new Error('Invalid song_id');
    if (!QUALITY_WHITELIST.has(quality)) {
      const err = new Error(`Invalid quality ${JSON.stringify(quality)}`);
      err.status = 400;
      throw err;
    }
    purpose = String(purpose).trim().toLowerCase() === 'download' ? 'download' : 'playback';
    const ctxGen = Math.max(0, parseInt(contextGeneration, 10) || 0);

    const cacheKey = `${generation}:${sid}:${quality}:${purpose}:${ctxGen}`;
    const nowMs = clock.monotonicMs();

    if (!fresh) {
      const cached = playbackCache.get(cacheKey);
      if (cached && cached.expireMonotonicMs > nowMs) {
        const remainingS = Math.max(0.0, (cached.expireMonotonicMs - nowMs) / 1000.0);
        return {
          ...cached.item,
          reuse_for_s: remainingS,
          expiry_source: 'policy',
        };
      }
    }

    let task = inflightTasks.get(cacheKey);
    if (!task) {
      task = (async () => {
        const currentGen = generation;
        const cookie = getCookieString();
        let res;
        try {
          res = await sdk.song_url_v1({ id: sid, level: quality, cookie, timeout: timeoutMs });
        } catch (upstreamErr) {
          if (upstreamErr.code === 'ECONNABORTED' || upstreamErr.message?.includes('timeout')) {
            const err = new Error('NetEase playback resolution timed out');
            err.status = 504;
            throw err;
          }
          const err = new Error(`NetEase playback request failed: ${upstreamErr.message}`);
          err.status = 502;
          throw err;
        }

        if (currentGen !== generation) {
          const err = new Error('login state changed');
          err.status = 502;
          throw err;
        }

        if (!res || !res.body || !Array.isArray(res.body.data)
            || (res.body.code && res.body.code !== 200)) {
          const err = new Error('invalid playback response');
          err.status = 502;
          throw err;
        }
        const rows = res.body.data;
        const item = rows.length > 0 && rows[0] && typeof rows[0] === 'object'
          ? rows[0]
          : { id: sid, code: 404, url: null };

        if (item.url && !String(item.url).startsWith('http://') && !String(item.url).startsWith('https://')) {
          const err = new Error('invalid playback URL');
          err.status = 502;
          throw err;
        }

        const itemCode = Number(item.code);
        const deniedNoUrl = !item.url && (itemCode === -110 || itemCode === -105 || itemCode === 403 || itemCode === 404);
        if (item.code && item.code !== 200 && item.code !== 404 && !deniedNoUrl) {
          const err = new Error('invalid playback status');
          err.status = 502;
          throw err;
        }

        const normalizedItem = (!item.url && (!item.code || item.code === 200 || deniedNoUrl))
          ? { ...item, code: 404, url: null }
          : item;

        const expi = Number(normalizedItem.expi) || 0;
        let ttlS = 300;
        if (normalizedItem.url) {
          ttlS = expi > 0 ? Math.min(Math.max(expi - 60, 1), 600) : 300;
        } else {
          ttlS = 60;
        }

        const expireMonotonicMs = clock.monotonicMs() + ttlS * 1000;
        if (playbackCache.size >= cacheMax) {
          const oldestKey = playbackCache.keys().next().value;
          playbackCache.delete(oldestKey);
        }
        playbackCache.set(cacheKey, { item: normalizedItem, expireMonotonicMs });

        return {
          ...normalizedItem,
          reuse_for_s: ttlS,
          expiry_source: 'policy',
        };
      })();

      inflightTasks.set(cacheKey, task);
      const clearTask = () => {
        if (inflightTasks.get(cacheKey) === task) {
          inflightTasks.delete(cacheKey);
        }
      };
      task.then(clearTask, clearTask);
    }

    return task;
  }

  function publicSummary(item, kind = 'playlist') {
    if (!item || typeof item !== 'object') return {};
    const creator = item.creator && typeof item.creator === 'object' ? item.creator : {};
    const cover = String(
      item.coverImgUrl || item.cover_url || item.picUrl || item.cover || ''
    );
    let updated = 0;
    try {
      const rawUp = item.updateTime || item.trackNumberUpdateTime || 0;
      updated = Math.floor(nonnegativeIntOrZero(rawUp) / 1000);
    } catch {}
    return {
      id: String(item.id || ''),
      kind,
      source: 'netease',
      name: String(item.name || ''),
      cover_url: cover,
      track_count: nonnegativeIntOrZero(item.trackCount || item.trackcount || 0),
      author: String(item.nickname || creator.nickname || ''),
      description: String(item.description || item.copywriter || ''),
      updated_at: updated,
    };
  }

  // Setup Express App
  const app = express();
  app.use(express.json());
  app.use(express.urlencoded({ extended: true }));

  // 1. Health check
  app.get('/healthz', (req, res) => {
    res.json({
      status: 'ok',
      source: 'netease',
      provider: 'netease',
      upstream: '@neteasecloudmusicapienhanced/api',
      version: '4.41.1',
    });
  });

  // 2. Search
  app.get('/api/v1/search', async (req, res, next) => {
    try {
      const keyword = String(req.query.keyword || '').trim();
      if (!keyword) {
        return res.status(400).json({ detail: 'keyword cannot be empty' });
      }
      const typeStr = String(req.query.type || 'song').trim();
      const validTypes = new Set(['song', 'album', 'artist', 'playlist']);
      if (!validTypes.has(typeStr)) {
        return res.status(400).json({ detail: `Invalid type '${typeStr}'` });
      }
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 20, 1), 100);
      const offset = Math.max(parseInt(req.query.offset, 10) || 0, 0);
      const modeRaw = String(req.query.mode || 'playback').trim().toLowerCase();
      const searchMode = modeRaw === 'manual_save' ? 'manual_save' : 'playback';

      const typeMap = { song: 1, album: 10, artist: 100, playlist: 1000 };
      const typeCode = typeMap[typeStr] || 1;
      const cookie = getCookieString();

      let searchRes = null;
      let fallbackNeeded = false;

      if (offset > 0) {
        // Deep pagination
        try {
          searchRes = await sdk.cloudsearch({ keywords: keyword, type: typeCode, limit, offset, cookie, timeout: timeoutMs });
        } catch {
          fallbackNeeded = true;
        }
      } else {
        try {
          searchRes = await sdk.cloudsearch({ keywords: keyword, type: typeCode, limit, offset, cookie, timeout: timeoutMs });
          if (!searchRes || !searchRes.body || searchRes.body.code === 405) {
            fallbackNeeded = true;
          }
        } catch {
          fallbackNeeded = true;
        }
      }

      if (fallbackNeeded) {
        try {
          searchRes = await sdk.search({ keywords: keyword, type: typeCode, limit, offset, cookie, timeout: timeoutMs });
        } catch {
          return res.json({ ok: true, code: 200, data: [] });
        }
      }

      const result = searchRes && searchRes.body ? (searchRes.body.result || searchRes.body) : {};
      if (typeStr === 'song') {
        const rawSongs = Array.isArray(result.songs) ? result.songs : [];
        const vipEntitled = searchMode === 'manual_save' ? await checkVipEntitled() : true;
        let mapped = null;
        if (searchMode === 'manual_save' && fallbackNeeded && rawSongs.length > 0 && typeof sdk.song_detail === 'function') {
          try {
            const rawIds = rawSongs.map(s => nonnegativeIntOrZero(s.id || s.song_id)).filter(x => x > 0);
            const enriched = await batchSongDetails(rawIds, vipEntitled);
            if (enriched.length > 0) {
              mapped = enriched.map(detail => ({
                ...detail,
                id: detail.song_id,
                song_name: detail.name,
                title: detail.name,
                album: detail.album_name,
                duration: detail.duration_ms / 1000.0,
                quality: detail.has_sq ? 'lossless' : 'exhigh',
              }));
            }
          } catch {}
        }
        if (!mapped) {
          mapped = rawSongs.map(s => {
            const detail = mapSongDetail(s, null, vipEntitled);
            return {
              ...detail,
              id: detail.song_id,
              song_name: detail.name,
              title: detail.name,
              album: detail.album_name,
              duration: detail.duration_ms / 1000.0,
              quality: detail.has_sq ? 'lossless' : 'exhigh',
            };
          });
        }
        if (searchMode === 'manual_save') {
          return res.json({ ok: true, code: 200, data: mapped, mode: 'manual_save' });
        }
        const songIds = mapped.map(x => x.song_id).filter(x => x > 0);
        if (songIds.length > 0) {
          const playable = await filterPlayableSongIds(songIds);
          if (playable.size > 0) {
            mapped = mapped.filter(x => playable.has(x.song_id));
          }
        }
        return res.json({ ok: true, code: 200, data: mapped });
      }
      if (typeStr === 'album') {
        const albums = Array.isArray(result.albums) ? result.albums : [];
        return res.json({ ok: true, code: 200, data: albums });
      }
      if (typeStr === 'artist') {
        const artists = (Array.isArray(result.artists) ? result.artists : []).map(a => ({
          id: nonnegativeIntOrZero(a.id),
          name: String(a.name || ''),
          picUrl: String(a.picUrl || a.img1v1Url || ''),
          alias: Array.isArray(a.alias) ? a.alias : [],
          albumSize: artistCount(a.albumSize),
          musicSize: artistCount(a.musicSize),
        })).filter(a => a.id && a.name);
        return res.json({ ok: true, code: 200, data: artists });
      }
      if (typeStr === 'playlist') {
        const playlists = Array.isArray(result.playlists) ? result.playlists : [];
        return res.json({ ok: true, code: 200, data: playlists });
      }

      return res.json({ ok: true, code: 200, data: [] });
    } catch (err) {
      next(err);
    }
  });

  // 3. Song info
  app.get('/api/v1/song/:song_id/info', async (req, res, next) => {
    try {
      const songId = nonnegativeIntOrZero(req.params.song_id);
      if (!songId) return res.status(400).json({ detail: 'Invalid song_id' });
      const cookie = getCookieString();
      const detailRes = await sdk.song_detail({ ids: String(songId), cookie, timeout: timeoutMs });
      const songs = detailRes && detailRes.body && Array.isArray(detailRes.body.songs) ? detailRes.body.songs : [];
      if (songs.length === 0) {
        return res.status(404).json({ detail: 'Song not found' });
      }
      return res.json({ ok: true, data: songs[0] });
    } catch (err) {
      next(err);
    }
  });

  // 4. Songs detail
  app.get('/api/v1/songs/detail', async (req, res, next) => {
    try {
      const idsParam = String(req.query.ids || '').trim();
      if (!idsParam) {
        return res.status(422).json({ detail: 'ids parameter is required' });
      }
      const tokens = idsParam.split(',').map(s => s.trim());
      const ids = [];
      for (const t of tokens) {
        if (!t) return res.status(422).json({ detail: 'Empty id in ids list' });
        const val = parseInt(t, 10);
        if (!Number.isFinite(val) || val <= 0) {
          return res.status(422).json({ detail: `Invalid id '${t}'` });
        }
        ids.push(val);
      }
      if (ids.length < 1 || ids.length > 100) {
        return res.status(422).json({ detail: 'ids count must be 1..100' });
      }

      const vipEntitled = await checkVipEntitled();
      const details = await batchSongDetails(ids, vipEntitled);
      return res.json({ ok: true, data: details });
    } catch (err) {
      next(err);
    }
  });

  // 5. Song URL
  app.get('/api/v1/song/:song_id/url', async (req, res, next) => {
    try {
      const songId = nonnegativeIntOrZero(req.params.song_id);
      if (!songId) return res.status(400).json({ detail: 'Invalid song_id' });
      const quality = String(req.query.quality || 'exhigh').trim().toLowerCase();
      const fresh = req.query.fresh === '1' || req.query.fresh === 'true';
      const purpose = String(req.query.purpose || 'playback');
      const generationArg = parseInt(req.query.generation, 10) || 0;

      const item = await getSongUrlAsync(songId, quality, fresh, purpose, generationArg);
      return res.json({ ok: true, data: item });
    } catch (err) {
      if (err.status) {
        return res.status(err.status).json({ detail: err.message });
      }
      next(err);
    }
  });

  // 6. Song lyric
  app.get('/api/v1/song/:song_id/lyric', async (req, res, next) => {
    try {
      const songId = nonnegativeIntOrZero(req.params.song_id);
      if (!songId) return res.status(400).json({ detail: 'Invalid song_id' });
      const cookie = getCookieString();
      let rawLrc = '';
      let rawTlrc = '';

      try {
        const resLyric = await sdk.lyric_new({ id: songId, cookie, timeout: timeoutMs });
        if (resLyric && resLyric.body) {
          rawLrc = resLyric.body.lrc?.lyric || '';
          rawTlrc = resLyric.body.tlyric?.lyric || '';
        }
      } catch {
        try {
          const resLyric = await sdk.lyric({ id: songId, cookie, timeout: timeoutMs });
          if (resLyric && resLyric.body) {
            rawLrc = resLyric.body.lrc?.lyric || '';
            rawTlrc = resLyric.body.tlyric?.lyric || '';
          }
        } catch {}
      }

      return res.json({
        ok: true,
        data: {
          lyric: cleanLyric(rawLrc),
          tlyric: cleanLyric(rawTlrc),
        },
      });
    } catch (err) {
      next(err);
    }
  });

  // 7. Artist
  app.get('/api/v1/artist/:artist_id', async (req, res, next) => {
    try {
      const artistId = nonnegativeIntOrZero(req.params.artist_id);
      if (!artistId) return res.status(400).json({ detail: 'Invalid artist_id' });
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 20, 1), 100);
      const cookie = getCookieString();

      const resp = await sdk.artists({ id: artistId, cookie, timeout: timeoutMs });
      const body = resp && resp.body ? resp.body : {};
      const hotSongs = Array.isArray(body.hotSongs) ? body.hotSongs.slice(0, limit) : [];
      return res.json({
        ok: true,
        code: 200,
        data: hotSongs,
        artist: body.artist || {},
        hotSongs,
      });
    } catch (err) {
      next(err);
    }
  });

  // 7.1 Artist tracks (native paging; proxy maps to official artistGUID lists)
  app.get('/api/v1/artist/:artist_id/tracks', async (req, res, next) => {
    try {
      const artistId = nonnegativeIntOrZero(req.params.artist_id);
      if (!artistId) return res.status(400).json({ detail: 'Invalid artist_id' });
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 50, 1), 100);
      const offset = Math.max(parseInt(req.query.offset, 10) || 0, 0);
      const order = String(req.query.order || 'hot').trim() === 'time' ? 'time' : 'hot';
      const cookie = getCookieString();

      const resp = await sdk.artist_songs({ id: artistId, limit, offset, order, cookie, timeout: timeoutMs });
      const body = resp && resp.body ? resp.body : {};
      if (!Array.isArray(body.songs)) return res.status(502).json({ ok: false, detail: 'Invalid artist songs' });
      const songs = body.songs;
      const privileges = Array.isArray(body.privileges) ? body.privileges : [];
      const privilegeMap = new Map(privileges.map(p => [Number(p && p.id), p]));
      const data = songs.map(song => mapSongDetail(song, privilegeMap.get(Number(song.id))));
      return res.json({
        ok: true,
        code: 200,
        data,
        total: artistCount(body.total),
      });
    } catch (err) {
      next(err);
    }
  });

  // 7.2 Artist albums (native paging)
  app.get('/api/v1/artist/:artist_id/albums', async (req, res, next) => {
    try {
      const artistId = nonnegativeIntOrZero(req.params.artist_id);
      if (!artistId) return res.status(400).json({ detail: 'Invalid artist_id' });
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 50, 1), 100);
      const offset = Math.max(parseInt(req.query.offset, 10) || 0, 0);
      const cookie = getCookieString();

      const resp = await sdk.artist_album({ id: artistId, limit, offset, cookie, timeout: timeoutMs });
      const body = resp && resp.body ? resp.body : {};
      if (!Array.isArray(body.hotAlbums)) return res.status(502).json({ ok: false, detail: 'Invalid artist albums' });
      const albums = body.hotAlbums;
      const data = albums.filter(Boolean).map(album => {
        const artists = (Array.isArray(album.artists) ? album.artists : [])
          .filter(artist => artist && artist.name)
          .map(artist => ({ id: nonnegativeIntOrZero(artist.id), name: String(artist.name) }));
        return {
          id: nonnegativeIntOrZero(album.id),
          name: String(album.name || ''),
          picUrl: String(album.picUrl || ''),
          artistName: artists.map(artist => artist.name).join(' / '),
          artists,
          size: nonnegativeIntOrZero(album.size),
          publishTime: nonnegativeIntOrZero(album.publishTime),
        };
      }).filter(album => album.id && album.name);
      return res.json({
        ok: true,
        code: 200,
        data,
        total: artistCount(body.artist?.albumSize),
      });
    } catch (err) {
      next(err);
    }
  });

  // 8. Album
  app.get('/api/v1/album/:album_id', async (req, res, next) => {
    try {
      const albumId = nonnegativeIntOrZero(req.params.album_id);
      if (!albumId) return res.status(400).json({ detail: 'Invalid album_id' });
      const cookie = getCookieString();

      const resp = await sdk.album({ id: albumId, cookie, timeout: timeoutMs });
      const body = resp && resp.body ? resp.body : {};
      const songs = Array.isArray(body.songs) ? body.songs : [];
      return res.json({
        ok: true,
        code: 200,
        data: songs,
        songs,
        album: body.album || {},
      });
    } catch (err) {
      next(err);
    }
  });

  // 9. Playlist
  app.get('/api/v1/playlist/:playlist_id', async (req, res, next) => {
    try {
      const playlistId = nonnegativeIntOrZero(req.params.playlist_id);
      if (!playlistId) return res.status(400).json({ detail: 'Invalid playlist_id' });
      const cookie = getCookieString();

      const resp = await sdk.playlist_detail({ id: playlistId, cookie, timeout: timeoutMs });
      const body = resp && resp.body ? resp.body : {};
      return res.json({
        ok: true,
        code: 200,
        data: body.playlist || {},
        playlist: body.playlist || {},
      });
    } catch (err) {
      next(err);
    }
  });

  // 10. User playlists
  app.get('/api/v1/user/playlists', async (req, res, next) => {
    try {
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 100, 1), 100);
      const login = await checkLoginStatus();
      if (!login.loggedIn || !login.user_id) {
        return res.json({ ok: false, error: 'not_logged_in', logged_in: false });
      }
      const cookie = getCookieString();
      const resp = await sdk.user_playlist({ uid: login.user_id, limit, offset: 0, cookie, timeout: timeoutMs });
      const rows = resp && resp.body && Array.isArray(resp.body.playlist) ? resp.body.playlist : [];
      const playlists = rows.map(it => ({
        playlist_id: nonnegativeIntOrZero(it.id),
        name: String(it.name || ''),
        cover_url: String(it.coverImgUrl || it.cover_url || ''),
        track_count: nonnegativeIntOrZero(it.trackCount || it.track_count || 0),
        created_at: Math.floor(nonnegativeIntOrZero(it.createTime) / 1000) || Math.floor(Date.now() / 1000),
        updated_at: Math.floor(nonnegativeIntOrZero(it.updateTime) / 1000) || Math.floor(Date.now() / 1000),
        user_id: nonnegativeIntOrZero(it.userId || it.user_id || 0),
        special_type: nonnegativeIntOrZero(it.specialType || it.special_type || 0),
      })).filter(x => x.playlist_id > 0);

      return res.json({
        ok: true,
        data: playlists,
        account_uid: login.user_id,
        logged_in: true,
      });
    } catch (err) {
      next(err);
    }
  });

  // 11. User playlist tracks
  // Supports offset/limit paging so playlists larger than the single-batch cap
  // (e.g. ~4000-track "My Favorite Music") can be fetched in full by the proxy.
  // The legacy single-call shape ({ok, data:[...]}) is preserved; total/offset/
  // limit are additive metadata for paging clients.
  app.get('/api/v1/user/playlists/:playlist_id/tracks', async (req, res, next) => {
    try {
      const playlistId = nonnegativeIntOrZero(req.params.playlist_id);
      if (!playlistId) return res.status(400).json({ detail: 'Invalid playlist_id' });
      const login = await checkLoginStatus();
      if (!login.loggedIn) {
        return res.json({ ok: false, error: 'not_logged_in', logged_in: false });
      }
      const offset = Math.max(0, parseInt(req.query.offset, 10) || 0);
      // Song details are fetched from netease in batches of 100; a page cap of
      // 1000 keeps one request within the netease "no more than 1000 songs per
      // song/detail call" contract while remaining backward compatible.
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 1000, 1), 1000);
      const cookie = getCookieString();
      const resp = await callSdkWithRetry(() => sdk.playlist_detail({ id: playlistId, cookie, timeout: timeoutMs }));
      const playlist = resp && resp.body && resp.body.playlist ? resp.body.playlist : null;
      if (!playlist || !Array.isArray(playlist.trackIds)) {
        return res.json({ ok: false, error: 'playlist not found or inaccessible', logged_in: true });
      }
      const trackIds = playlist.trackIds.map(t => (typeof t === 'object' ? t.id : t)).map(nonnegativeIntOrZero).filter(x => x > 0);
      const slicedIds = trackIds.slice(offset, offset + limit);
      const vipEntitled = await checkVipEntitled();
      const detailed = await resolveTracksFromPlaylistDetail(resp, slicedIds, vipEntitled);
      const marked = await markNeedsVip(detailed);
      return res.json({
        ok: true,
        data: marked,
        total: trackIds.length,
        offset,
        limit
      });
    } catch (err) {
      next(err);
    }
  });

  // 11b. Read-only playlist member snapshot for manual-save job verification
  const SNAPSHOT_MAX_POSITIONS = 1000;
  const SNAPSHOT_VERSION_FIELDS = ['updateTime', 'trackUpdateTime', 'trackNumberUpdateTime'];
  const SNAPSHOT_ARTIFACT = Object.freeze({
    provider: 'netease',
    package: 'fnmusic-netease',
    version: '1.0.0',
    wheel_sha256: '0'.repeat(64),
    installed_version: '1.0.0',
    dist_info_present: true,
  });

  function readEnvFileFlags(filePath) {
    const out = {};
    if (!filePath || typeof filePath !== 'string') return out;
    try {
      if (!fs.existsSync(filePath)) return out;
      const content = fs.readFileSync(filePath, 'utf-8');
      for (const rawLine of content.split(/\r?\n/)) {
        let line = rawLine.trim();
        if (!line || line.startsWith('#')) continue;
        if (line.startsWith('export ')) line = line.slice(7).trim();
        const eq = line.indexOf('=');
        if (eq <= 0) continue;
        const key = line.slice(0, eq).trim();
        let val = line.slice(eq + 1).trim();
        if (
          val.length >= 2
          && ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'")))
        ) {
          val = val.slice(1, -1);
        }
        out[key] = val;
      }
    } catch {}
    return out;
  }

  function pickNonEmptyFlag(source, keys) {
    for (const k of keys) {
      const val = source[k];
      if (val !== undefined && String(val).trim() !== '') {
        return String(val);
      }
    }
    return '';
  }

  function isSnapshotProducerEnabled() {
    if (typeof options.snapshotEnabled === 'boolean') {
      return options.snapshotEnabled;
    }
    const keys = ['FNMUSIC_PLAYLIST_MANIFEST_READONLY', 'FNMUSIC_MANUAL_SAVE_PLAYLIST_ENABLED'];
    const fileFlags = readEnvFileFlags(envFile);
    const candidate = pickNonEmptyFlag(fileFlags, keys) || pickNonEmptyFlag(process.env, keys);
    return new Set(['1', 'true', 'yes', 'on']).has(candidate.trim().toLowerCase());
  }

  function isPositiveSafeInt(val) {
    return typeof val === 'number' && Number.isSafeInteger(val) && val > 0;
  }

  function isNonNegativeSafeInt(val) {
    return typeof val === 'number' && Number.isSafeInteger(val) && val >= 0;
  }

  function snapshotPayload({
    status,
    errorCode,
    playlistId,
    accountUid = null,
    trackCount = null,
    versions = [],
    positions = [],
    enumerationComplete = false,
    fingerprint = null,
  }) {
    return {
      ok: true,
      status,
      error_code: errorCode,
      schema_version: 1,
      provider: 'netease',
      account_uid: accountUid,
      playlist_id: playlistId,
      track_count: trackCount,
      position_count: positions.length,
      enumeration_complete: enumerationComplete,
      source_fingerprint: fingerprint,
      source_versions: versions,
      positions,
      metadata_status: 'not_requested',
      metadata_complete: false,
      import_ready: false,
      production_ready: false,
      provider_verified: false,
      source_artifact: { ...SNAPSHOT_ARTIFACT },
      artifact_error_code: null,
    };
  }

  function extractAccountBody(resp) {
    if (!resp || typeof resp !== 'object') return null;
    const body = resp.body;
    if (!body || typeof body !== 'object') return null;
    if (body.data && typeof body.data === 'object' && !body.account && !body.profile) {
      return body.data;
    }
    return body;
  }

  function isSnapshotAccountLoggedOut(accountBody) {
    if (!accountBody || typeof accountBody !== 'object') return true;
    if (accountBody.code === 301) return true;
    if (
      accountBody.account
      && accountBody.account.anonimousUser === true
      && !(accountBody.profile && isPositiveSafeInt(accountBody.profile.userId))
    ) {
      return true;
    }
    if (accountBody.account || accountBody.profile) return false;
    return 'code' in accountBody;
  }

  function normalizeSnapshotObservation(accountBody, playlistBody, expectedPlaylistId) {
    if (isSnapshotAccountLoggedOut(accountBody)) {
      return { failure: { status: 'not_logged_in', errorCode: 'NOT_LOGGED_IN' } };
    }
    if (!accountBody || typeof accountBody !== 'object' || !playlistBody || typeof playlistBody !== 'object') {
      return { failure: { status: 'unsupported', errorCode: 'UNSUPPORTED_SOURCE' } };
    }
    if (accountBody.code !== 200 || playlistBody.code !== 200) {
      return { failure: { status: 'upstream_error', errorCode: 'SOURCE_READ_FAILED' } };
    }
    const account = accountBody.account;
    if (!account || typeof account !== 'object' || !isPositiveSafeInt(account.id)) {
      return { failure: { status: 'unsupported', errorCode: 'UNSUPPORTED_SOURCE' } };
    }
    const playlist = playlistBody.playlist;
    if (!playlist || typeof playlist !== 'object') {
      return { failure: { status: 'unsupported', errorCode: 'UNSUPPORTED_SOURCE' } };
    }
    if (!isPositiveSafeInt(playlist.id) || playlist.id !== expectedPlaylistId) {
      return { failure: { status: 'unsupported', errorCode: 'PLAYLIST_ID_MISMATCH' } };
    }
    const trackCount = playlist.trackCount;
    const trackIds = playlist.trackIds;
    if (!isNonNegativeSafeInt(trackCount) || !Array.isArray(trackIds)) {
      return { failure: { status: 'unsupported', errorCode: 'UNSUPPORTED_SOURCE' } };
    }
    if (trackCount > SNAPSHOT_MAX_POSITIONS || trackIds.length > SNAPSHOT_MAX_POSITIONS) {
      return { failure: { status: 'unsupported', errorCode: 'POSITION_LIMIT_EXCEEDED' } };
    }
    const versions = [];
    for (const field of SNAPSHOT_VERSION_FIELDS) {
      if (!(field in playlist) || playlist[field] === null || playlist[field] === undefined) continue;
      const val = playlist[field];
      if (!isNonNegativeSafeInt(val)) {
        return { failure: { status: 'unsupported', errorCode: 'UNSUPPORTED_SOURCE' } };
      }
      if (val > 0) {
        versions.push([field, val]);
      }
    }
    if (versions.length === 0) {
      return { failure: { status: 'unsupported', errorCode: 'UNSUPPORTED_SOURCE' } };
    }
    const positions = [];
    for (let idx = 0; idx < trackIds.length; idx += 1) {
      const entry = trackIds[idx];
      const rawId = (entry && typeof entry === 'object' && !Array.isArray(entry) && 'id' in entry)
        ? entry.id
        : entry;
      const rawIdJson = JSON.stringify(rawId === undefined ? null : rawId);
      if (isPositiveSafeInt(rawId)) {
        positions.push({ position: idx + 1, track_id: rawId, error_code: null, rawIdJson });
      } else {
        positions.push({ position: idx + 1, track_id: null, error_code: 'INVALID_TRACK_ID', rawIdJson });
      }
    }
    return {
      snapshot: {
        schema_version: 1,
        provider: 'netease',
        account_uid: account.id,
        playlist_id: playlist.id,
        track_count: trackCount,
        versions,
        positions,
      },
    };
  }

  function snapshotFingerprint(snap) {
    const canonicalObj = {
      account_uid: snap.account_uid,
      ordered_ids: snap.positions.map(p => (p.error_code === null ? p.track_id : { invalid: p.rawIdJson })),
      playlist_id: snap.playlist_id,
      provider: snap.provider,
      schema_version: snap.schema_version,
      track_count: snap.track_count,
      versions: snap.versions,
    };
    return crypto.createHash('sha256').update(JSON.stringify(canonicalObj)).digest('hex');
  }

  async function observeSnapshotOnce(playlistId) {
    try {
      const cookie = getCookieString();
      let accResp;
      if (typeof sdk.user_account === 'function') {
        accResp = await sdk.user_account({ cookie, timeout: timeoutMs });
      } else if (typeof sdk.login_status === 'function') {
        accResp = await sdk.login_status({ cookie, timeout: timeoutMs });
      } else {
        return { failure: { status: 'unsupported', errorCode: 'UNSUPPORTED_SOURCE' } };
      }
      const accBody = extractAccountBody(accResp);
      if (isSnapshotAccountLoggedOut(accBody)) {
        return { failure: { status: 'not_logged_in', errorCode: 'NOT_LOGGED_IN' } };
      }
      const plResp = await sdk.playlist_detail({ id: playlistId, n: 1001, s: 0, cookie, timeout: timeoutMs });
      return normalizeSnapshotObservation(accBody, plResp ? plResp.body : null, playlistId);
    } catch {
      return { failure: { status: 'upstream_error', errorCode: 'SOURCE_READ_FAILED' } };
    }
  }

  app.get('/api/v1/user/playlists/:playlist_id/member-snapshot', async (req, res) => {
    if (!isSnapshotProducerEnabled()) {
      return res.status(503).json({ ok: false, error: 'manifest_disabled' });
    }
    const rawId = String(req.params.playlist_id || '').trim();
    if (!/^[1-9]\d{0,18}$/.test(rawId)) {
      return res.status(400).json({ detail: 'Invalid playlist_id' });
    }
    const playlistId = Number(rawId);
    if (!Number.isSafeInteger(playlistId) || playlistId <= 0) {
      return res.json(snapshotPayload({
        status: 'unsupported',
        errorCode: 'UNSUPPORTED_SOURCE',
        playlistId: null,
      }));
    }

    const obs1 = await observeSnapshotOnce(playlistId);
    if (obs1.failure) {
      return res.json(snapshotPayload({
        status: obs1.failure.status,
        errorCode: obs1.failure.errorCode,
        playlistId,
      }));
    }
    const obs2 = await observeSnapshotOnce(playlistId);
    if (obs2.failure) {
      return res.json(snapshotPayload({
        status: obs2.failure.status,
        errorCode: obs2.failure.errorCode,
        playlistId,
      }));
    }

    const before = obs1.snapshot;
    const after = obs2.snapshot;
    let driftCode = null;
    if (before.account_uid !== after.account_uid) {
      driftCode = 'ACCOUNT_CHANGED';
    } else if (before.playlist_id !== after.playlist_id) {
      driftCode = 'PLAYLIST_CHANGED';
    } else if (JSON.stringify(before.versions) !== JSON.stringify(after.versions)) {
      driftCode = 'SOURCE_VERSION_CHANGED';
    } else if (before.track_count !== after.track_count) {
      driftCode = 'TRACK_COUNT_CHANGED';
    } else if (before.positions.length !== after.positions.length) {
      driftCode = 'TRACK_SEQUENCE_CHANGED';
    } else {
      for (let i = 0; i < before.positions.length; i += 1) {
        if (before.positions[i].track_id !== after.positions[i].track_id
          || before.positions[i].error_code !== after.positions[i].error_code
          || before.positions[i].rawIdJson !== after.positions[i].rawIdJson) {
          driftCode = 'TRACK_SEQUENCE_CHANGED';
          break;
        }
      }
    }

    const stripRaw = rows => rows.map(({ position, track_id, error_code }) => ({
      position,
      track_id,
      error_code,
    }));
    const fp = snapshotFingerprint(after);
    const outPositions = stripRaw(after.positions);

    if (driftCode) {
      return res.json(snapshotPayload({
        status: 'source_changed',
        errorCode: driftCode,
        playlistId: after.playlist_id,
        accountUid: after.account_uid,
        trackCount: after.track_count,
        versions: after.versions,
        positions: outPositions,
        enumerationComplete: false,
        fingerprint: fp,
      }));
    }
    if (after.track_count !== after.positions.length) {
      return res.json(snapshotPayload({
        status: 'incomplete',
        errorCode: 'TRACK_COUNT_MISMATCH',
        playlistId: after.playlist_id,
        accountUid: after.account_uid,
        trackCount: after.track_count,
        versions: after.versions,
        positions: outPositions,
        enumerationComplete: false,
        fingerprint: fp,
      }));
    }
    if (after.positions.some(p => p.error_code !== null)) {
      return res.json(snapshotPayload({
        status: 'incomplete',
        errorCode: 'INVALID_TRACK_ID',
        playlistId: after.playlist_id,
        accountUid: after.account_uid,
        trackCount: after.track_count,
        versions: after.versions,
        positions: outPositions,
        enumerationComplete: false,
        fingerprint: fp,
      }));
    }
    return res.json(snapshotPayload({
      status: 'complete',
      errorCode: null,
      playlistId: after.playlist_id,
      accountUid: after.account_uid,
      trackCount: after.track_count,
      versions: after.versions,
      positions: outPositions,
      enumerationComplete: true,
      fingerprint: fp,
    }));
  });

  // 12. Recommend songs
  app.get('/api/v1/recommend/songs', async (req, res, next) => {
    try {
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 30, 10), 60);
      const login = await checkLoginStatus();
      if (!login.loggedIn) {
        return res.json({ ok: false, error: 'not_logged_in', logged_in: false });
      }
      const cookie = getCookieString();
      const resp = await sdk.recommend_songs({ cookie, timeout: timeoutMs });
      const dataRows = resp && resp.body && resp.body.data ? (resp.body.data.dailySongs || resp.body.data) : [];
      const rawIds = Array.isArray(dataRows) ? dataRows.map(x => nonnegativeIntOrZero(x.id || x.song_id)).filter(x => x > 0) : [];
      const slicedIds = rawIds.slice(0, 100);
      const detailed = await batchSongDetails(slicedIds);
      const marked = await markNeedsVip(detailed);
      const playable = await filterPlayableSongIds(marked.map(x => x.song_id));
      const filtered = marked.filter(x => playable.has(x.song_id)).slice(0, limit);
      return res.json({ ok: true, data: filtered, logged_in: true });
    } catch (err) {
      next(err);
    }
  });

  // 13. Toplist
  app.get('/api/v1/toplist', async (req, res, next) => {
    try {
      const rawIndex = req.query.index;
      const index = rawIndex !== undefined && rawIndex !== null && rawIndex !== ''
        ? parseInt(rawIndex, 10)
        : -1;
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 60, 1), 100);
      const cookie = getCookieString();

      const resp = await sdk.toplist({ cookie, timeout: timeoutMs });
      const list = resp && resp.body && Array.isArray(resp.body.list) ? resp.body.list : [];
      if (Number.isNaN(index) || index < 0) {
        return res.json({ ok: true, code: 200, data: list });
      }
      if (index >= list.length) {
        return res.json({ ok: true, data: [], index });
      }
      const targetBoard = list[index];
      const boardId = nonnegativeIntOrZero(targetBoard.id);
      if (!boardId) {
        return res.json({ ok: true, data: [], index });
      }
      const plResp = await callSdkWithRetry(() => sdk.playlist_detail({ id: boardId, cookie, timeout: timeoutMs }));
      const pl = plResp && plResp.body && plResp.body.playlist ? plResp.body.playlist : null;
      const trackIds = pl && Array.isArray(pl.trackIds)
        ? pl.trackIds.map(t => (typeof t === 'object' ? t.id : t)).map(nonnegativeIntOrZero).filter(x => x > 0)
        : [];
      const slicedIds = trackIds.slice(0, 100);
      const detailed = await resolveTracksFromPlaylistDetail(plResp, slicedIds);
      const marked = await markNeedsVip(detailed);
      const playable = await filterPlayableSongIds(marked.map(x => x.song_id));
      const filtered = marked.filter(x => playable.has(x.song_id)).slice(0, limit);
      return res.json({ ok: true, data: filtered, index });
    } catch (err) {
      next(err);
    }
  });

  // 14. Public playlists capabilities
  app.get('/api/v1/public-playlists/capabilities', async (req, res) => {
    const login = await checkLoginStatus();
    res.json({
      ok: true,
      provider: 'netease',
      sources: [{
        id: 'netease',
        name: '网易云音乐',
        playback_available: true,
        channels: [
          { id: 'recommend', name: '推荐歌单', login_required: false },
          { id: 'top', name: '热门与分类', login_required: false },
          { id: 'highquality', name: '精品歌单', login_required: false },
          { id: 'search', name: '搜索歌单', login_required: false },
          { id: 'charts', name: '排行榜', login_required: false },
          { id: 'account_recommend', name: '账号推荐歌单', login_required: true },
        ],
        logged_in: login.loggedIn,
      }],
    });
  });

  // 15. Public playlists categories
  app.get('/api/v1/public-playlists/categories', async (req, res, next) => {
    try {
      const source = String(req.query.source || 'netease');
      if (!['netease', 'wy', '163'].includes(source)) {
        return res.status(400).json({ detail: 'unsupported source' });
      }
      const kind = String(req.query.kind || 'playlist');
      if (kind === 'chart') {
        return res.json({
          ok: true,
          categories: [{ id: '', name: '全部' }],
          tags: [],
          sorts: [],
        });
      }

      const cookie = getCookieString();
      const catResp = await sdk.playlist_catlist({ cookie, timeout: timeoutMs });
      const catBody = catResp && catResp.body ? catResp.body : {};
      const names = catBody.categories || {};
      const subs = Array.isArray(catBody.sub) ? catBody.sub : [];
      const grouped = {};
      for (const raw of subs) {
        if (!raw || !raw.name) continue;
        const grp = String(names[String(raw.category)] || '其他');
        if (!grouped[grp]) grouped[grp] = [];
        grouped[grp].push({ id: String(raw.name), name: String(raw.name) });
      }

      let highqualityTags = [];
      try {
        const hqResp = await sdk.playlist_highquality_tags({ cookie, timeout: timeoutMs });
        const hqBody = hqResp && hqResp.body ? hqResp.body : {};
        const tags = Array.isArray(hqBody.tags) ? hqBody.tags : [];
        highqualityTags = tags.map(t => ({ id: String(t.name), name: String(t.name) }));
      } catch {}

      const categories = [{ id: '', name: '全部' }];
      for (const [name, rows] of Object.entries(grouped)) {
        categories.push({ id: name, name, list: rows });
      }

      return res.json({
        ok: true,
        categories,
        tags: grouped,
        highquality_tags: highqualityTags,
      });
    } catch (err) {
      next(err);
    }
  });

  // 16. Public playlists
  app.get('/api/v1/public-playlists', async (req, res, next) => {
    try {
      const source = String(req.query.source || 'netease');
      if (!['netease', 'wy', '163'].includes(source)) {
        return res.status(400).json({ detail: 'unsupported source' });
      }
      const channel = String(req.query.channel || 'top');
      const validChannels = new Set(['recommend', 'top', 'highquality', 'search', 'charts', 'account_recommend']);
      if (!validChannels.has(channel)) {
        return res.status(400).json({ detail: `unsupported channel ${channel}` });
      }
      const category = String(req.query.category || '');
      const sort = String(req.query.sort || 'hot');
      const keyword = String(req.query.keyword || '').trim();
      const page = Math.max(parseInt(req.query.page, 10) || 1, 1);
      const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 30, 1), 50);
      const cursor = String(req.query.cursor || '');
      const cookie = getCookieString();

      if (channel === 'search') {
        if (!keyword) {
          return res.status(400).json({ detail: 'keyword is required for search channel' });
        }
        const offset = (page - 1) * limit;
        const requested = parseInt(req.query.timeout_ms, 10);
        const budgetMs = Number.isFinite(requested) && requested > 0
          ? Math.min(timeoutMs, requested)
          : timeoutMs;
        const sResp = await sdk.cloudsearch({
          keywords: keyword, type: 1000, limit, offset, cookie, timeout: budgetMs,
        });
        const resObj = sResp && sResp.body && sResp.body.result ? sResp.body.result : {};
        const rows = Array.isArray(resObj.playlists) ? resObj.playlists : [];
        const total = nonnegativeIntOrZero(resObj.playlistCount);
        const items = rows.map(r => publicSummary(r, 'playlist'));
        const hasMore = rows.length > 0 && (total ? page * limit < total : true);
        return res.json({ ok: true, items, raw_count: rows.length, total, has_more: hasMore });
      }

      if (channel === 'charts') {
        const cResp = await sdk.toplist({ cookie, timeout: timeoutMs });
        const rows = cResp && cResp.body && Array.isArray(cResp.body.list) ? cResp.body.list : [];
        const items = rows.map(r => publicSummary(r, 'chart'));
        return res.json({ ok: true, items, total: items.length, has_more: false });
      }

      if (channel === 'recommend') {
        const pResp = await sdk.personalized({ limit: Math.min(limit, 30), cookie, timeout: timeoutMs });
        const rows = pResp && pResp.body && Array.isArray(pResp.body.result) ? pResp.body.result : [];
        const items = rows.map(r => publicSummary(r, 'playlist'));
        return res.json({ ok: true, items, has_more: false });
      }

      if (channel === 'account_recommend') {
        const login = await checkLoginStatus();
        if (!login.loggedIn) {
          return res.json({ ok: false, error: 'not_logged_in', logged_in: false });
        }
        const arResp = await sdk.recommend_resource({ cookie, timeout: timeoutMs });
        if (arResp && arResp.body && arResp.body.code === 301) {
          return res.json({ ok: false, error: 'not_logged_in', logged_in: false });
        }
        const rows = arResp && arResp.body && Array.isArray(arResp.body.recommend) ? arResp.body.recommend : [];
        const items = rows.map(r => publicSummary(r, 'playlist'));
        return res.json({ ok: true, items, has_more: false });
      }

      if (channel === 'highquality') {
        const params = { limit, cookie, timeout: timeoutMs };
        if (category) params.cat = category;
        if (cursor) params.before = cursor;
        const hqResp = await sdk.top_playlist_highquality(params);
        const hqBody = hqResp && hqResp.body ? hqResp.body : {};
        const rows = Array.isArray(hqBody.playlists) ? hqBody.playlists : [];
        let nextCursor = '';
        if (rows.length > 0) {
          const last = rows[rows.length - 1];
          nextCursor = String(last.updateTime || '');
        }
        const items = rows.map(r => publicSummary(r, 'playlist'));
        const total = nonnegativeIntOrZero(hqBody.total);
        const hasMore = rows.length > 0 && Boolean(hqBody.more);
        return res.json({ ok: true, items, total, has_more: hasMore, next_cursor: nextCursor });
      }

      // channel === 'top'
      const offset = (page - 1) * limit;
      const topResp = await sdk.top_playlist({
        cat: category || '全部',
        order: sort === 'new' ? 'new' : 'hot',
        offset,
        limit,
        cookie,
        timeout: timeoutMs,
      });
      const topBody = topResp && topResp.body ? topResp.body : {};
      const rows = Array.isArray(topBody.playlists) ? topBody.playlists : [];
      const total = nonnegativeIntOrZero(topBody.total);
      const items = rows.map(r => publicSummary(r, 'playlist'));
      const hasMore = Boolean(topBody.more) || (total ? page * limit < total : rows.length > 0);
      return res.json({ ok: true, items, total, has_more: hasMore });
    } catch (err) {
      next(err);
    }
  });

  // 17. Public playlist detail
  app.get('/api/v1/public-playlists/:playlist_id', async (req, res, next) => {
    try {
      const playlistId = nonnegativeIntOrZero(req.params.playlist_id);
      if (!playlistId) return res.status(400).json({ detail: 'Invalid playlist_id' });
      const kind = String(req.query.kind || 'playlist');
      const cookie = getCookieString();

      const pResp = await callSdkWithRetry(() => sdk.playlist_detail({ id: playlistId, cookie, timeout: timeoutMs }));
      const pl = pResp && pResp.body && pResp.body.playlist ? pResp.body.playlist : null;
      if (!pl || !pl.id) {
        return res.status(404).json({ detail: `playlist ${playlistId} not found` });
      }
      return res.json({ ok: true, data: publicSummary(pl, kind === 'chart' ? 'chart' : 'playlist') });
    } catch (err) {
      next(err);
    }
  });

  // 18. Public playlist tracks
  app.get('/api/v1/public-playlists/:playlist_id/tracks', async (req, res, next) => {
    try {
      const playlistId = nonnegativeIntOrZero(req.params.playlist_id);
      if (!playlistId) return res.status(400).json({ detail: 'Invalid playlist_id' });
      const cookie = getCookieString();

      const pResp = await callSdkWithRetry(() => sdk.playlist_detail({ id: playlistId, cookie, timeout: timeoutMs }));
      const pl = pResp && pResp.body && pResp.body.playlist ? pResp.body.playlist : null;
      if (!pl || !Array.isArray(pl.trackIds)) {
        const respCode = pResp && pResp.body ? pResp.body.code : undefined;
        const login = await checkLoginStatus(respCode === 301 || respCode === 401);
        if (!login.loggedIn) {
          return res.json({ ok: false, error: 'not_logged_in', logged_in: false });
        }
        return res.status(502).json({ detail: `playlist ${playlistId} tracks unavailable` });
      }
      const trackIds = pl.trackIds.map(t => (typeof t === 'object' ? t.id : t)).map(nonnegativeIntOrZero).filter(x => x > 0);
      const seen = new Set();
      const dedupedIds = [];
      let truncated = false;
      for (const sid of trackIds) {
        if (seen.has(sid)) continue;
        if (dedupedIds.length >= 1000) {
          truncated = true;
          break;
        }
        seen.add(sid);
        dedupedIds.push(sid);
      }
      const vipEntitled = await checkVipEntitled();
      const detailed = await resolveTracksFromPlaylistDetail(pResp, dedupedIds, vipEntitled);
      const marked = await markNeedsVip(detailed);
      const total = Math.max(trackIds.length, nonnegativeIntOrZero(pl.trackCount));
      return res.json({
        ok: true,
        data: marked,
        total,
        truncated: truncated || total > 1000,
      });
    } catch (err) {
      next(err);
    }
  });

  // 19. Auth status
  app.get('/api/v1/auth/status', async (req, res, next) => {
    try {
      const login = await checkLoginStatus(true);
      return res.json({
        ok: true,
        code: 200,
        data: {
          code: 200,
          logged_in: login.loggedIn,
          user_id: login.user_id,
          nickname: login.nickname,
          profile: login.profile,
        },
      });
    } catch (err) {
      next(err);
    }
  });

  // 20. Auth login (QR creation)
  app.post('/api/v1/auth/login', async (req, res, next) => {
    try {
      const keyResp = await sdk.login_qr_key({});
      const unikey = keyResp?.body?.data?.unikey || keyResp?.body?.unikey || '';
      if (!unikey) {
        return res.status(502).json({ error: 'upstream_error', stderr: 'Missing unikey in auth login response' });
      }
      const qrUrl = `https://music.163.com/login?codekey=${unikey}`;
      let qrAscii = '';
      try {
        qrAscii = await QRCode.toString(qrUrl, { type: 'terminal', small: true });
      } catch {}
      let qrimg = '';
      try {
        const createResp = await sdk.login_qr_create({ key: unikey, qrimg: true });
        qrimg = createResp?.body?.data?.qrimg || '';
      } catch {}

      return res.json({
        ok: true,
        code: 200,
        data: {
          code: 200,
          unikey,
          codekey: unikey,
          qr_url: qrUrl,
          qr_ascii: qrAscii,
          qrimg,
        },
      });
    } catch (err) {
      next(err);
    }
  });

  // 21. Auth login check
  app.get('/api/v1/auth/login/check', async (req, res, next) => {
    try {
      const unikey = String(req.query.unikey || '').trim();
      if (!unikey) {
        return res.status(400).json({ detail: 'unikey cannot be empty' });
      }
      const checkResp = await sdk.login_qr_check({ key: unikey });
      const body = checkResp?.body || {};
      const code = body.code;

      if (code === 803) {
        // Login success: extract cookie, persist session atomically, increment generation, clear caches
        let cookieStr = '';
        if (typeof body.cookie === 'string') {
          cookieStr = body.cookie;
        } else if (Array.isArray(checkResp.cookie) && checkResp.cookie.length > 0) {
          cookieStr = checkResp.cookie.join('; ');
        }
        const cookieObj = cookieToJson(cookieStr);
        const nextGen = generation + 1;
        const newSession = {
          version: 1,
          generation: nextGen,
          device_id: global.deviceId || '',
          cookies: cookieObj,
          cookie_str: cookieStr,
          updated_at: Math.floor(clock.now() / 1000),
          expires_at: Math.floor(clock.now() / 1000) + 30 * 86400,
        };
        saveSessionToDisk(newSession);
        resetCaches('login success 803');
      }

      return res.json({
        ok: true,
        code: 200,
        data: body,
      });
    } catch (err) {
      next(err);
    }
  });

  // 22. QR PNG
  const qrPngHandler = async (req, res, next) => {
    try {
      const keyResp = await sdk.login_qr_key({});
      const unikey = keyResp?.body?.data?.unikey || keyResp?.body?.unikey || '';
      if (!unikey) {
        return res.status(502).json({ error: 'upstream_error', stderr: 'Missing unikey in auth login response' });
      }
      const qrUrl = `https://music.163.com/login?codekey=${unikey}`;
      const buf = await QRCode.toBuffer(qrUrl, { type: 'png', margin: 2, width: 256 });
      res.setHeader('Content-Type', 'image/png');
      return res.send(buf);
    } catch (err) {
      next(err);
    }
  };
  app.get('/api/v1/auth/login/qr.png', qrPngHandler);
  app.get('/api/v1/auth/qr.png', qrPngHandler);

  // 23. QR ASCII text
  const qrTextHandler = async (req, res, next) => {
    try {
      const keyResp = await sdk.login_qr_key({});
      const unikey = keyResp?.body?.data?.unikey || keyResp?.body?.unikey || '';
      if (!unikey) {
        return res.status(502).json({ error: 'upstream_error', stderr: 'Missing unikey in auth login response' });
      }
      const qrUrl = `https://music.163.com/login?codekey=${unikey}`;
      let ascii = await QRCode.toString(qrUrl, { type: 'terminal', small: true });
      if (!ascii.endsWith('\n')) ascii += '\n';
      res.setHeader('Content-Type', 'text/plain; charset=utf-8');
      return res.send(ascii);
    } catch (err) {
      next(err);
    }
  };
  app.get('/api/v1/auth/login/qr', qrTextHandler);
  app.get('/api/v1/auth/qr', qrTextHandler);

  // General error handler
  app.use((err, req, res, next) => {
    const body = err && typeof err.body === 'object' ? err.body : null;
    const rawCode = body ? Number(body.code) : NaN;
    const bodyCode = Number.isFinite(rawCode) && rawCode !== 0 ? rawCode : null;
    const upstreamMsg = body ? String(body.msg || body.message || '').trim() : '';
    let status = Number(err && err.status) || 500;
    if (body && status === 400) {
      status = bodyCode !== null && RATE_LIMIT_UPSTREAM_CODES.has(bodyCode) ? 503 : 502;
    }
    const message = (err && err.message)
      || upstreamMsg
      || (bodyCode !== null ? `Upstream error ${bodyCode}` : 'Internal Server Error');
    if (status >= 500 || bodyCode !== null) {
      console.warn(`[netease-service] ${req.method} ${req.path} -> HTTP ${status} (code=${bodyCode ?? 'none'}): ${message}`);
    }
    const payload = {
      ok: false,
      error: message,
      detail: message,
    };
    if (bodyCode !== null) {
      payload.upstream_code = bodyCode;
    }
    res.status(status).json(payload);
  });

  return {
    app,
    ensureInitialized,
    getGeneration: () => generation,
    getSession: () => session,
    resetCaches,
    getSongUrlAsync,
    batchSongDetails,
    filterPlayableSongIds,
    checkLoginStatus,
    checkVipEntitled,
    saveSession: saveSessionToDisk,
    loadSession: loadSessionFromDisk,
  };
}

module.exports = {
  createService,
  mapQualitySlots,
  mapSongDetail,
  cleanLyric,
  QUALITY_WHITELIST,
};
