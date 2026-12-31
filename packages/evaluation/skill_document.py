"""Keep a website upload's SKILL.md metadata outside editable instructions."""

import re

import yaml

from .skill_bundle import UniqueLoader

_FENCE = re.compile(r"(?:\A\ufeff?|(?<=[\r\n]))---[ \t]*(?:\r\n|\r|\n|\Z)")
_SKILL_KEY = re.compile(r"""(?:\A|[\r\n])[ \t]*["']?(?:name|description)["']?[ \t]*:""")


def split_skill_document(content: str) -> tuple[str, str]:
    """Return the original header and body without changing line endings or whitespace."""
    start = _FENCE.match(content)
    if not start:
        return "", content
    end = _FENCE.search(content, start.end())
    source = content[start.end() : end.start() if end else None]
    # A Markdown horizontal rule alone does not turn plain instructions into YAML.
    try:
        metadata = yaml.load(source, Loader=UniqueLoader)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        if _SKILL_KEY.search(source):
            raise ValueError("SKILL.md 文件头不是有效的 YAML，请检查格式和重复字段。") from None
        return "", content
    if not isinstance(metadata, dict) or not {"name", "description"}.intersection(metadata):
        return "", content
    if not end:
        raise ValueError("SKILL.md 文件头缺少结尾的 ---。")
    if not all(
        isinstance(metadata.get(key), str) and metadata[key].strip()
        for key in ("name", "description")
    ):
        raise ValueError("SKILL.md 文件头需要非空的 name 和 description。")
    body = content[end.end() :]
    if not body.strip():
        raise ValueError("SKILL.md 文件头之后缺少正文。")
    return content[: end.end()], body
