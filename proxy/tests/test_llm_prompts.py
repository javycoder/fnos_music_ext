"""自定义提示词：默认模板、存取、每日推荐拼接；全程不联网。"""
import json
import os
from pathlib import Path

import pytest

from proxy import llm_prompts as lp
from proxy import recommend as rec

CLEAN = [
    key for key in ("FNMUSIC_LLM_LIKED_PROMPT_ENABLED", "FNMUSIC_LLM_LIKED_PROMPT",
                    "FNMUSIC_LLM_DAILY_PROMPT_ENABLED", "FNMUSIC_LLM_DAILY_PROMPT")
    if key in os.environ
]


@pytest.fixture(autouse=True)
def clean_prompt_env(monkeypatch):
    for key in CLEAN:
        monkeypatch.delenv(key, raising=False)
    yield


def legacy_daily(count, history_block, fav_block):
    """改造前 build_llm_prompt 的原文。"""
    return f"""你是音乐推荐引擎。根据用户最近收听和收藏口味，生成 {count} 首可在线检索的「每日推荐」候选。

必须同时覆盖这些维度（每首标注 dimension）：
- artist：同歌手或高度相关合作歌手的其他作品
- language：同一语种的其他歌手
- genre：相同或相邻曲风（流行/摇滚/民谣/电子/古风/R&B 等）
- type：歌曲类型气质（抒情、热血、怀旧、舞曲、ACG 等）

约束：
1. 不要推荐用户已经收藏或最近听过的「歌名+歌手」组合。
2. 不要推荐仅存在于用户本地曲库、网上很难搜到的冷门私货。
3. 结果要多样：四个 dimension 都要出现，避免全是同一歌手。
4. 必须正好输出 {count} 首。
5. 只输出 JSON 数组，不要 markdown，不要解释。
6. 每项字段：title, artist, album, language, genre, type, dimension, reason。

最近收听：
{history_block}

收藏：
{fav_block}
"""


def test_default_daily_prompt_is_byte_identical_to_legacy():
    assert rec.build_llm_prompt([], [], 36) == legacy_daily(36, "（暂无最近播放）", "（暂无收藏）")
    seeds = [{"title": "晴天", "artist": "周杰伦", "playedAt": 5}, {"title": "海阔天空", "artist": "Beyond"}]
    favs = [{"title": "My Favorite", "artist": "A", "album": "专辑"}]
    prompt = rec.build_llm_prompt(seeds, favs, 10)
    head = legacy_daily(10, "（暂无最近播放）", "（暂无收藏）").split("\n\n最近收听：")[0]
    assert prompt.startswith(head + "\n\n最近收听：\n")
    assert "1. 《晴天》 / 周杰伦" in prompt and "1. 《My Favorite》 / A" in prompt
    assert prompt.endswith("\n\n收藏：\n1. 《My Favorite》 / A / 专辑:专辑 / 语言:英语 / 曲风:- / 来源:-\n")


def test_custom_daily_prompt_keeps_data_and_pins_output_contract(monkeypatch):
    custom = "多给我推荐 {count} 首老歌\n歌名里带 {{花括号}} 也别动 {unknown}"
    monkeypatch.setenv("FNMUSIC_LLM_DAILY_PROMPT", json.dumps(custom, ensure_ascii=False))
    monkeypatch.setenv("FNMUSIC_LLM_DAILY_PROMPT_ENABLED", "true")
    prompt = rec.build_llm_prompt([], [{"title": "My Favorite", "artist": "A"}], 12)
    assert prompt.startswith("多给我推荐 12 首老歌\n歌名里带 {{花括号}} 也别动 {unknown}\n\n最近收听：\n（暂无最近播放）\n")
    assert "\n\n收藏：\n1. 《My Favorite》 / A / 专辑:- / 语言:" in prompt
    assert prompt.endswith("来源:-\n\n输出要求：只输出 JSON 数组，不要 markdown，不要解释；正好 12 项，"
                           "每项字段：title, artist, album, language, genre, type, dimension, reason。")
    # 开关一关就回到默认模板，文本留着不动
    monkeypatch.setenv("FNMUSIC_LLM_DAILY_PROMPT_ENABLED", "false")
    assert rec.build_llm_prompt([], [], 12) == legacy_daily(12, "（暂无最近播放）", "（暂无收藏）")
    assert lp.custom_prompt(lp.DAILY_PROMPT_ENABLED_KEY, lp.DAILY_PROMPT_KEY) is None
    assert os.environ["FNMUSIC_LLM_DAILY_PROMPT"]


def test_enabled_switch_never_uses_empty_or_broken_text(monkeypatch):
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT_ENABLED", "true")
    for raw in ("", "   ", json.dumps(""), json.dumps("   "), "null", "123", "[]", '{"a":"b"}', '"未闭合'):
        monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT", raw)
        instruction, customized = lp.liked_instruction(target=20, online_need=3)
        assert not customized and instruction == lp.substitute(lp.LIKED_PROMPT, target=20, online_need=3)
    assert lp.active_fingerprint_material() == {"liked": "", "daily": ""}
    # 手改成裸文本的照样能用
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT", "只推老歌 {target} 首")
    assert lp.liked_instruction(5, 0) == ("只推老歌 5 首", True)


def test_prompt_switch_reads_environment_at_call_time(monkeypatch):
    text = json.dumps("凭你自己的知识推荐 {target} 首", ensure_ascii=False)
    assert lp.custom_prompt(lp.LIKED_PROMPT_ENABLED_KEY, lp.LIKED_PROMPT_KEY) is None
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT", text)
    assert lp.custom_prompt(lp.LIKED_PROMPT_ENABLED_KEY, lp.LIKED_PROMPT_KEY) is None
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT_ENABLED", "true")
    assert lp.liked_instruction(7, 2) == ("凭你自己的知识推荐 7 首", True)
    material = lp.active_fingerprint_material()
    assert material["liked"] and material["daily"] == ""
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT", json.dumps("换一份要求"))
    assert lp.active_fingerprint_material() != material


def test_clean_prompt_rejects_unusable_text():
    label = "「猜你喜欢」提示词"
    assert lp.clean_prompt(label, "  第一行\r\n第二行\t缩进  ") == "第一行\n第二行\t缩进"
    with pytest.raises(ValueError, match="最多 6000 字"):
        lp.clean_prompt(label, "长" * (lp.PROMPT_MAX_CHARS + 1))
    assert len(lp.clean_prompt(label, "长" * lp.PROMPT_MAX_CHARS)) == lp.PROMPT_MAX_CHARS
    with pytest.raises(ValueError, match="控制字符"):
        lp.clean_prompt(label, "含\x00空字符")
    with pytest.raises(ValueError, match="控制字符"):
        lp.clean_prompt(label, "纵向\t制表\x0b符")
    with pytest.raises(ValueError, match="期望文本"):
        lp.clean_prompt(label, {"title": "not text"})
    with pytest.raises(ValueError, match="期望文本"):
        lp.clean_prompt(label, None)


def test_encode_decode_roundtrip_stays_on_one_line():
    text = '第一行 "带引号" \\反斜杠\\\n第二行 \'单引号\' {target} emoji 🎵\n\t第三行'
    stored = lp.encode_prompt(text)
    assert "\n" not in stored and "\r" not in stored and stored.startswith('"')
    assert lp.decode_prompt(stored) == text
    assert lp.decode_prompt("") == "" and lp.decode_prompt(None) == ""
    # 手改成裸文本的值按裸文本读；以引号开头却不是合法 JSON 字符串的当空
    assert lp.decode_prompt("裸文本 {target}") == "裸文本 {target}"
    assert lp.decode_prompt('{"a":"b"}') == "" and lp.decode_prompt('"未闭合') == ""


def test_env_roundtrip_through_the_real_parser(tmp_path):
    """存进去的值要能被 .env 解析器原样读回：单行、引号与反斜杠都不走样。"""
    from proxy.env_merge import parse_env_text, quote_env_value

    text = 'It\'s "quoted" \\ back\n{"json":["示例"]}\n第二行'
    content = f"FNMUSIC_LLM_LIKED_PROMPT={quote_env_value(lp.encode_prompt(text))}\nFNMUSIC_LIKED_SIZE=20\n"
    path = tmp_path / ".env"
    path.write_text(content, encoding="utf-8")
    assert len(content.strip().splitlines()) == 2
    values = dict(parse_env_text(content)[0])
    assert lp.decode_prompt(values["FNMUSIC_LLM_LIKED_PROMPT"]) == text
    assert values["FNMUSIC_LIKED_SIZE"] == "20"


def test_substitute_only_touches_known_placeholders():
    assert lp.substitute("{target}|{online_need}|{count}|{foo} {{bar}}", target=1, online_need=2, count=3) == (
        "1|2|3|{foo} {{bar}}")
    assert lp.substitute(None, target=1) == "" and lp.substitute("{target}") == "{target}"
