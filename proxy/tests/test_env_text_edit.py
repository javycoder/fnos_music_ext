"""洛雪服务把启动失败的源同步回配置时用到的 .env 文本读写（只换一行，不整份渲染）。"""
from proxy import env_merge


def _effective_value(text: str, key: str) -> str:
    return dict(env_merge.parse_env_text(text)[0])[key]


def test_parse_env_text_follows_file_rules():
    text = ("# 注释\n\nexport A=1\n  B = 'it'\\''s'\nC=\"say \\\"hi\\\"\"\r\nnot an assignment\n")
    kv, others = env_merge.parse_env_text(text)
    assert kv == [("A", "1"), ("B", "it's"), ("C", 'say "hi"')]
    assert others == ["# 注释", "not an assignment"]  # 与 parse_env_file 一致：保留注释，丢空行
    assert env_merge.parse_env_text("") == ([], [])
    assert env_merge.parse_env_text(None) == ([], [])


def test_replace_env_value_changes_only_the_effective_assignment_of_that_key():
    text = ("# 头注释\n"
            "LX_SOURCE_LIST='[{\"active\":true}]'\n"
            "LX_SOURCE_URL='https://s/a.js'\r\n"
            "OTHER='1'  # note\n"
            "LX_SOURCE_LIST='dup'\n")
    updated, replaced = env_merge.replace_env_value(text, "LX_SOURCE_LIST", '[{"active":false}]')
    assert replaced is True
    assert updated == (
        "# 头注释\n"
        "LX_SOURCE_LIST='[{\"active\":true}]'\n"
        "LX_SOURCE_URL='https://s/a.js'\r\n"
        "OTHER='1'  # note\n"
        "LX_SOURCE_LIST='[{\"active\":false}]'\n")
    # 新值按文件规则加引号，读回时与写入的一致
    assert _effective_value(updated, "LX_SOURCE_LIST") == '[{"active":false}]'
    quoted, _ = env_merge.replace_env_value("K=1\n", "K", "it's \"ok\"")
    assert _effective_value(quoted, "K") == "it's \"ok\""


def test_replace_env_value_leaves_text_untouched_without_that_key():
    text = "LX_SOURCE_LIST='[]'\nOTHER='1'\n"
    for key in ("MISSING", "LX_SOURCE", "LX_SOURCE_URL", "# LX_SOURCE_LIST"):
        assert env_merge.replace_env_value(text, key, "x") == (text, False)
    assert env_merge.replace_env_value(None, "K", "x") == (None, False)
