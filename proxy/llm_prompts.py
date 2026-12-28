"""大模型推荐提示词：默认模板、用户自定义提示词的存取与拼接。

用户只编辑「推荐要求」这一段；口味数据、候选、输出格式由代码固定追加，
所以提示词改坏也不会导致结果解析失败。.env 严格按行解析、存不下多行文本，
自定义内容以 JSON 字符串编码成一行保存（与 FNMUSIC_LLM_EXTRA_BODY 同一做法）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re

LIKED_PROMPT_ENABLED_KEY = "FNMUSIC_LLM_LIKED_PROMPT_ENABLED"
LIKED_PROMPT_KEY = "FNMUSIC_LLM_LIKED_PROMPT"
DAILY_PROMPT_ENABLED_KEY = "FNMUSIC_LLM_DAILY_PROMPT_ENABLED"
DAILY_PROMPT_KEY = "FNMUSIC_LLM_DAILY_PROMPT"
PROMPT_MAX_CHARS = 6000

# 可用占位符：猜你喜欢用 target / online_need，每日推荐用 count。
# 只替换这几种，其余花括号原样保留（用户在提示词里写 JSON 示例不会被改坏）。
_PLACEHOLDER = re.compile(r"\{(target|online_need|count)\}")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

LIKED_PROMPT = (
    "你是音乐推荐引擎，为用户挑选「猜你喜欢」歌单，共 {target} 首。\n"
    "按用户的歌手、曲风、年代、语种等口味，从本地候选里挑最合适的歌（只能用候选编号，不得编造），"
    "其中约五分之一留给少听的本地歌，用来拓展视野；"
    "本地不够的部分（本次 {online_need} 首）按下面的「线上补足要求」推荐线上歌曲。"
)

# 与改造前的每日推荐提示词逐字相同（到「6. 每项字段」为止），后面由代码追加收听/收藏数据。
DAILY_PROMPT = (
    "你是音乐推荐引擎。根据用户最近收听和收藏口味，生成 {count} 首可在线检索的「每日推荐」候选。\n"
    "\n"
    "必须同时覆盖这些维度（每首标注 dimension）：\n"
    "- artist：同歌手或高度相关合作歌手的其他作品\n"
    "- language：同一语种的其他歌手\n"
    "- genre：相同或相邻曲风（流行/摇滚/民谣/电子/古风/R&B 等）\n"
    "- type：歌曲类型气质（抒情、热血、怀旧、舞曲、ACG 等）\n"
    "\n"
    "约束：\n"
    "1. 不要推荐用户已经收藏或最近听过的「歌名+歌手」组合。\n"
    "2. 不要推荐仅存在于用户本地曲库、网上很难搜到的冷门私货。\n"
    "3. 结果要多样：四个 dimension 都要出现，避免全是同一歌手。\n"
    "4. 必须正好输出 {count} 首。\n"
    "5. 只输出 JSON 数组，不要 markdown，不要解释。\n"
    "6. 每项字段：title, artist, album, language, genre, type, dimension, reason。"
)

TEMPLATES = {"liked": LIKED_PROMPT, "daily": DAILY_PROMPT}


def substitute(template: str, **values: object) -> str:
    """安全替换占位符：只认已提供的几个，未知的花括号写法原样保留。"""
    return _PLACEHOLDER.sub(lambda match: str(values.get(match.group(1), match.group(0))), str(template or ""))


def clean_prompt(label: str, raw: object) -> str:
    """校验用户输入的提示词，返回规整后的文本；不合法时抛 ValueError。"""
    if isinstance(raw, (dict, list)) or raw is None:
        raise ValueError(f"{label}: 期望文本，收到 {type(raw).__name__}")
    text = str(raw).replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > PROMPT_MAX_CHARS:
        raise ValueError(f"{label}: 最多 {PROMPT_MAX_CHARS} 字，现在 {len(text)} 字")
    if _CONTROL_CHARS.search(text):
        raise ValueError(f"{label}: 不能包含换行、制表以外的控制字符")
    return text


def encode_prompt(text: str) -> str:
    """存进 .env 的形态：单行 JSON 字符串。"""
    return json.dumps(str(text or ""), ensure_ascii=False)


def decode_prompt(raw: object) -> str:
    """读出 .env 里的提示词。

    正常是 JSON 字符串，解出原文；手改成裸文本的也按裸文本读；
    写成了 JSON 却不是字符串（null、数字、数组、对象），或引号开头却没闭合的，当空。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        value = json.loads(text)
    except ValueError:
        return "" if text[0] == '"' else text
    return value if isinstance(value, str) else ""


def custom_prompt(enabled_key: str, text_key: str) -> str | None:
    """开关打开且内容非空时返回自定义提示词，否则返回 None（用默认模板）。运行期读环境，热加载即生效。"""
    if os.environ.get(enabled_key, "").strip().lower() not in ("true", "1", "yes"):
        return None
    text = decode_prompt(os.environ.get(text_key, "")).strip()
    return text or None


def liked_instruction(target: int, online_need: int) -> tuple[str, bool]:
    """返回（猜你喜欢的推荐要求, 是否自定义）。"""
    custom = custom_prompt(LIKED_PROMPT_ENABLED_KEY, LIKED_PROMPT_KEY)
    if custom is None:
        return substitute(LIKED_PROMPT, target=target, online_need=online_need), False
    return substitute(custom, target=target, online_need=online_need), True


def daily_instruction(count: int) -> tuple[str, bool]:
    """返回（每日推荐的推荐要求, 是否自定义）。"""
    custom = custom_prompt(DAILY_PROMPT_ENABLED_KEY, DAILY_PROMPT_KEY)
    if custom is None:
        return substitute(DAILY_PROMPT, count=count), False
    return substitute(custom, count=count), True


def active_fingerprint_material() -> dict[str, object]:
    """计入缓存指纹的材料：两个提示词是否自定义、自定义内容的哈希。改提示词即重建歌单。"""
    def digest(text: str | None) -> str:
        return hashlib.sha256(text.encode()).hexdigest()[:16] if text else ""

    return {
        "liked": digest(custom_prompt(LIKED_PROMPT_ENABLED_KEY, LIKED_PROMPT_KEY)),
        "daily": digest(custom_prompt(DAILY_PROMPT_ENABLED_KEY, DAILY_PROMPT_KEY)),
    }
