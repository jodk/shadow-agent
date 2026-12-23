"""纯文本技能预览：文件边界、受限 YAML 和调用权限。"""

from io import BytesIO
from zipfile import ZipFile

import pytest
import yaml

from react_agent.admin.models import AdminError
from react_agent.admin.skill_preview import (
    MAX_FILE_BYTES,
    SkillDraft,
    parse_skill,
    parse_skill_archive,
)


def _preview(header: str) -> SkillDraft:
    return parse_skill("brief.md", f"---\n{header}\n---\n正文")


def test_plain_text_and_empty_headers_preserve_body() -> None:
    body = "\n # 标题\r\n---\npython_module: ignored.py\n<script>text</script>  \n"
    expected = {
        "name": "brief", "description": "", "body": body, "keywords": [],
        "enabled": True, "user_invocable": True, "disable_model_invocation": False,
    }
    for prefix in ("", "\ufeff", "---\n---\n", "\ufeff--- \r\n# 空头\r\n---\t\r\n"):
        assert parse_skill("brief.MD", prefix + body) == expected
    assert parse_skill("sKiLl.md", "正文")["name"] == ""
    assert parse_skill("a.b.md", "\ufeff\ufeff正文")["body"] == "\ufeff正文"


def test_extract_only_text_fields_and_validate_fallbacks() -> None:
    draft = _preview("""
name: '  '
description: ' '
whenToUse: 摘要
when_to_use: 备用
triggers: [摘要, ' test ']
metadata: {name: ignored, path: /tmp}
python_module: ignored.py
tools: [ignored]
enabled: false
user-invocable: 'oFf'
user_invocable: 0
disable-model-invocation: 1
disable_model_invocation: 'YES'""")
    assert draft == {
        "name": "brief", "description": "摘要", "keywords": ["摘要", "test"], "body": "正文",
        "enabled": False, "user_invocable": False, "disable_model_invocation": True,
    }
    assert _preview("keywords: []\ntriggers: [test]")["keywords"] == []
    assert _preview("when_to_use: 备用")["description"] == "备用"
    assert _preview("description: 首选\nwhenToUse: 备用")["description"] == "首选"
    assert yaml.safe_load("n: 42") == {"n": 42}


@pytest.mark.parametrize("positive,negative", [
    ("true", "false"), ("YES", "No"), ("on", "off"), ("1", "0"),
    ("' true '", "'FALSE'"), ("'1'", "'0'"),
])
def test_explicit_switches(positive: str, negative: str) -> None:
    draft = _preview(f"user_invocable: {negative}\ndisable_model_invocation: {positive}")
    assert draft["user_invocable"] is False and draft["disable_model_invocation"] is True


@pytest.mark.parametrize("header", [
    "name: []", "description: 1", "description: ok\nwhen_to_use: null", "keywords: key",
    "keywords: [' ']", "keywords: []\ntriggers: [true]", "keywords: [ok, 1]",
    "enabled: null", "user-invocable: 'never'", "disable-model-invocation: 0.0",
    "enabled: 2", "enabled: 01", "enabled: +1", "user_invocable: []",
    "user-invocable: no\nuser_invocable: true", "disable-model-invocation: 1\ndisable_model_invocation: off",
    "name: a\nname: b", "metadata: {k: 1, k: 2}", "metadata: {1: x}", "true: value",
    "? [x]\n: y", "<<: {enabled: true}", "metadata: {<<: {a: b}}",
    "name: &ref abc", "name: *ref", "x: &x [*x]", "name: !!str abc", "x: ! abc",
    "x: !!python/object/apply:builtins.print [ignored]", "name: a\n...\n--- {name: b}",
    "%TAG !test! tag:example.com,2000:\n--- {name: a}",
    "[a, b]", "null", "plain", "name: [", 'x: "\\x00"', 'x: "\\uD800"',
    'x: "\\UFFFFFFFF"', 'x: ["\\0"]', "x: 2026-99-99",
])
def test_unsafe_or_ambiguous_header_rejected(header: str) -> None:
    with pytest.raises(AdminError) as exc:
        _preview(header)
    assert (exc.value.status, exc.value.code) == (422, "INVALID_SKILL")


def test_yaml_limits_before_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    def nested(n: int) -> str:
        return "metadata: " + "[" * n + "x" + "]" * n

    def many(n: int) -> str:
        return "metadata: [" + ",".join(["x"] * n) + "]"

    # 根映射也算一层；除数组元素外，还有流、文档、两层集合的首尾和键共 9 个事件。
    assert _preview(nested(7))["body"] == "正文"
    assert _preview(many(4096 - 9))["body"] == "正文"
    monkeypatch.setattr(yaml, "load", lambda *a, **kw: pytest.fail("不应构造对象"))
    for header in (nested(8), many(4096 - 8), "x: &a v", "x: *a", "x: !!str v"):
        with pytest.raises(AdminError):
            _preview(header)


@pytest.mark.parametrize("filename", [
    "", ".md", "  .md", "file.py", "file.zip", "file.md/", "/tmp/file.md", r"dir\file.md",
    "a.md\n", "a\x00.md", "\x7f.md", "a\x85b.md", "字" * 84 + "a.md",
])
def test_filename_is_not_a_path(filename: str) -> None:
    with pytest.raises(AdminError) as exc:
        parse_skill(filename, "正文")
    assert exc.value.code == "INVALID_SKILL"


@pytest.mark.parametrize("text", [
    "\ufeff", " \n\t", "abc\0", "---\nname: 未闭合\n", "---\n---\r\n  ", "---\nname: ok\n---",
])
def test_invalid_text(text: str) -> None:
    with pytest.raises(AdminError) as exc:
        parse_skill("brief.md", text)
    assert exc.value.code == "INVALID_SKILL"


def test_exact_utf8_file_limit_includes_bom_and_header() -> None:
    filename = "字" * 84 + ".md"
    prefix = "\ufeff---\r\nname: 摘要\r\n---\r\n"
    body = "a" * (MAX_FILE_BYTES - len(prefix.encode()))
    assert parse_skill(filename, prefix + body)["body"] == body
    with pytest.raises(AdminError) as exc:
        parse_skill(filename, prefix + body + "\n")
    assert (exc.value.status, exc.value.code) == (413, "SKILL_TOO_LARGE")


def _archive(*files: tuple[str, bytes]) -> bytes:
    output = BytesIO()
    with ZipFile(output, "w") as package:
        for filename, content in files:
            package.writestr(filename, content)
    return output.getvalue()


def test_zip_skill_package_reads_nested_utf8_markdown() -> None:
    archive = _archive(
        (
            "brief/SKILL.md",
            "---\nname: brief\nkeywords: [摘要]\n---\n正文".encode("utf-8"),
        ),
        ("brief/reference.txt", b"ignored by inline skill storage"),
    )
    assert parse_skill_archive("brief.zip", archive) == {
        "name": "brief",
        "description": "",
        "body": "正文",
        "keywords": ["摘要"],
        "enabled": True,
        "user_invocable": True,
        "disable_model_invocation": False,
    }


@pytest.mark.parametrize(
    "files",
    [
        (("../SKILL.md", "正文".encode("utf-8")),),
        (("a.md", "正文".encode("utf-8")), ("b.md", "正文".encode("utf-8"))),
    ],
)
def test_zip_skill_package_rejects_unsafe_or_ambiguous_contents(
    files: tuple[tuple[str, bytes], ...],
) -> None:
    with pytest.raises(AdminError) as exc:
        parse_skill_archive("brief.zip", _archive(*files))
    assert exc.value.code == "INVALID_SKILL"
