"""智能分段插件内部模块。"""
from __future__ import annotations

import re

from astrbot.api import logger

from .core import is_non_natural_language
from .protection import _MD_HR_RE, _MD_LIST_LINE_RE, _MD_QUOTE_RE, _is_table_delimiter, _is_table_row, _quoted_fence, _split_quote_prefix, has_protected_block, is_markdown_document, split_protected_blocks

_MDIT_INSTANCE = None


_MDIT_AVAILABLE = False


try:
    from markdown_it import MarkdownIt
    from mdit_plain.renderer import RendererPlain

    _MDIT_INSTANCE = MarkdownIt(renderer_cls=RendererPlain)
    _MDIT_AVAILABLE = True
except Exception:
    _MDIT_INSTANCE = None
    _MDIT_AVAILABLE = False


_HEAVY_FALLBACK_WARNED = False


# 私有区单字符：markdown-it 不解析，渲染前替换行首 `>`，渲染后还原。
_QUOTE_PLACEHOLDER = "\ue000"

# 行内字面量占位符：代码跨度内容、词内星号对暂存于此，markdown-it 不解析，
# mdit 渲染（heavy）或其余行内替换（light）完成后统一还原。
_LITERAL_OPEN = "\ue001"
_LITERAL_CLOSE = "\ue002"
_ESCAPE_OPEN = "\ue003"
_ESCAPE_CLOSE = "\ue004"

# CommonMark 代码跨度：N 个连续反引号开启，同长度反引号闭合；内容按字面保留。
_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")

# 反斜杠转义的星号：不是强调标记，不能被斜体规则改写。
_ESCAPED_STAR_RE = re.compile(r"(?<!\\)\\\*")


def _stash_literal(literals: list[str], value: str) -> str:
    literals.append(value)
    return f"{_LITERAL_OPEN}{len(literals) - 1}{_LITERAL_CLOSE}"


def _restore_literals(text: str, literals: list[str]) -> str:
    for index, literal in enumerate(literals):
        text = text.replace(f"{_LITERAL_OPEN}{index}{_LITERAL_CLOSE}", literal)
    return text


def _warn_heavy_fallback_once() -> None:
    global _HEAVY_FALLBACK_WARNED
    if _HEAVY_FALLBACK_WARNED:
        return
    _HEAVY_FALLBACK_WARNED = True
    logger.warning(
        "mdit_plain/markdown-it-py 不可用，heavy Markdown 清洗降级为内容保全式正则"
    )


def _render_heavy_markdown(text: str) -> str:
    """Render pre-cleaned Markdown to plain text when the real renderer exists."""
    if _MDIT_AVAILABLE and _MDIT_INSTANCE is not None:
        # mdit 按 CommonMark 把行首 `>` 当引用标记；颜文字 `>_<`、`>ω<`、
        # `>3<`、`>///<` 的 `>` 先用私有区字符占位，渲染后还原。
        protected = re.sub(
            r"^>(?!\s|[A-Za-z\u4e00-\u9fff「『《【])",
            _QUOTE_PLACEHOLDER,
            text,
            flags=re.MULTILINE,
        )
        try:
            rendered = _MDIT_INSTANCE.render(protected).strip()
        except Exception:
            _warn_heavy_fallback_once()
            rendered = protected
        return rendered.replace(_QUOTE_PLACEHOLDER, ">")
    _warn_heavy_fallback_once()
    return text


def _strip_strong_marker(
    match: re.Match[str], literal_stash: list[str]
) -> str:
    """Drop one `**...**` pair unless a star touches an ASCII word character.

    与单星号规则一致：`2**3**4`、`a**2` 这类幂运算/词内符号不是强调，
    整段字面暂存，避免 heavy 路径交给 markdown-it 二次解析。
    """
    text = match.string
    before = text[match.start() - 1] if match.start() else ""
    after = text[match.end()] if match.end() < len(text) else ""
    if (before.isascii() and before.isalnum()) or (
        after.isascii() and after.isalnum()
    ):
        return _stash_literal(literal_stash, match.group(0))
    return match.group(1)


def _strip_italic_marker(
    match: re.Match[str], literal_stash: list[str]
) -> str:
    """Drop one `*...*` pair unless a star touches an ASCII word character.

    星号任一侧紧贴 ASCII 字母/数字时是乘法或单词内符号（`2*3*4`、
    `foo*bar*baz`），不能当强调删除；整段字面暂存为占位符，避免
    markdown-it 在 heavy 路径上二次解析成强调。
    """
    text = match.string
    before = text[match.start() - 1] if match.start() else ""
    after = text[match.end()] if match.end() < len(text) else ""
    if (before.isascii() and before.isalnum()) or (
        after.isascii() and after.isalnum()
    ):
        return _stash_literal(literal_stash, match.group(0))
    return match.group(1)


def _clean_inline_markdown(
    text: str, literal_stash: list[str] | None = None
) -> str:
    """Strip inline Markdown markers while keeping the visible content.

    literal_stash 非 None 时（heavy 路径），代码跨度内容与词内星号对保留为
    占位符并追加到该列表，需在 mdit 渲染后由调用方统一还原；为 None 时
    本函数内自行还原（light 路径）。反斜杠转义的 `\\*` 在所有路径下都先
    暂存、返回前原样还原，不参与强调匹配。
    """
    literals: list[str] = [] if literal_stash is None else literal_stash
    escapes: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        return _stash_literal(literals, match.group(2))

    def _stash_escape(match: re.Match[str]) -> str:
        escapes.append(match.group(0))
        return f"{_ESCAPE_OPEN}{len(escapes) - 1}{_ESCAPE_CLOSE}"

    # 代码跨度（支持 CommonMark 的 N 个连续反引号）内不解析任何
    # Markdown 标记：先占位保护其字面内容，完成其余替换后再还原
    # （反引号随占位一并去掉）。
    cleaned = _CODE_SPAN_RE.sub(_stash_code, text)
    # `\*` 是转义星号，不是强调标记；暂存后原样还原，不删星号、不改
    # 反斜杠与相邻文本。
    cleaned = _ESCAPED_STAR_RE.sub(_stash_escape, cleaned)
    cleaned = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", r"\1 (\2)", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", cleaned)
    cleaned = re.sub(
        r"\*\*(.+?)\*\*",
        lambda match: _strip_strong_marker(match, literals),
        cleaned,
    )
    # 强调标记的内侧不接空白：`5 * 3 = 15` 是乘法，不是斜体，
    # 星号必须原样保留；`*斜体*`（中文常见，无空格）仍正常清洗。
    cleaned = re.sub(
        r"(?<!\*)\*(?![\s*])(.+?)(?<![\s*])\*(?!\*)",
        lambda match: _strip_italic_marker(match, literals),
        cleaned,
    )
    # 删除线必须不紧贴单词/数字：`10~~20 度` 是区间，不是删除线。
    cleaned = re.sub(r"(?<!\w)~~(?!\s)(.+?)(?<!\s)~~(?!\w)", r"\1", cleaned)
    for index, literal in enumerate(escapes):
        cleaned = cleaned.replace(f"{_ESCAPE_OPEN}{index}{_ESCAPE_CLOSE}", literal)
    if literal_stash is None:
        cleaned = _restore_literals(cleaned, literals)
    return cleaned


def clean_light_markdown(text: str) -> str:
    """Clean only light inline Markdown and preserve protected structures."""
    if not text:
        return text
    if is_non_natural_language(text) or is_markdown_document(text):
        return text
    if has_protected_block(text):
        return text
    return _clean_inline_markdown(text)


def _strip_table_markers(chunk: str) -> str:
    rows: list[str] = []
    for line in chunk.splitlines():
        stripped = line.strip()
        if _is_table_delimiter(stripped) or re.match(r"^\|[\s:\-|]+\|\s*$", stripped):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        rows.append(" | ".join(cells))
    return "\n".join(rows)


def _strip_list_markers(chunk: str) -> str:
    cleaned_lines: list[str] = []
    for line in chunk.splitlines():
        cleaned = re.sub(
            r"^(\s*(?:[-*+]|\d+\.)\s+)\[[ xX]\]\s*",
            r"\1",
            line,
        )
        cleaned = re.sub(r"^[-*+]\s+", "", cleaned)
        cleaned = re.sub(r"^\d+\.\s+", "", cleaned)
        cleaned_lines.append(cleaned)
    return "\n".join(cleaned_lines)


def _clean_heavy_text_regex(
    text: str, literal_stash: list[str] | None = None
) -> str:
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if _MD_HR_RE.match(stripped):
            continue
        cleaned = re.sub(r"^#{1,6}\s+", "", line)
        if _MD_QUOTE_RE.match(cleaned):
            cleaned = re.sub(r"^>\s?", "", cleaned)
        cleaned = re.sub(r"^[-*+]\s+", "", cleaned)
        cleaned = re.sub(r"^\d+\.\s+", "", cleaned)
        cleaned = _clean_inline_markdown(cleaned, literal_stash)
        cleaned_lines.append(cleaned)
    return "\n".join(cleaned_lines).strip()


def _clean_markdown_region_heavy(
    text: str, literal_stash: list[str] | None = None
) -> str:
    """Clean a merged Markdown region while preserving code/table/list content.

    闭合围栏的分段由 ``_clean_code_span`` 处理，这里只收到普通文本与
    未闭合围栏——未闭合围栏按正文清洗，不再当作代码块吞行。
    """
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if _MD_HR_RE.match(stripped):
            continue
        if _is_table_row(stripped):
            cleaned_lines.append(
                _clean_inline_markdown(_strip_table_markers(line), literal_stash)
            )
            continue
        if _MD_LIST_LINE_RE.match(stripped):
            cleaned_lines.append(
                _clean_inline_markdown(_strip_list_markers(line), literal_stash)
            )
            continue
        cleaned = re.sub(r"^#{1,6}\s+", "", line)
        if _MD_QUOTE_RE.match(cleaned):
            cleaned = re.sub(r"^>\s?", "", cleaned)
        cleaned = re.sub(r"^[-*+]\s+", "", cleaned)
        cleaned = re.sub(r"^\d+\.\s+", "", cleaned)
        cleaned_lines.append(_clean_inline_markdown(cleaned, literal_stash))
    return "\n".join(cleaned_lines).strip()


def _opening_fence_marker(line: str) -> tuple[str, int] | None:
    """行首（可带引用前缀）开启围栏的字符与长度；行内围栏返回 None。"""
    quoted = _quoted_fence(line)
    if quoted is not None:
        return quoted[0], quoted[1]
    match = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
    if match is None:
        return None
    if match.group(1)[0] in match.group(2):
        return None
    return match.group(1)[0], len(match.group(1))


def _is_opening_fence_line(line: str) -> bool:
    """整行开启围栏：行首围栏串，其后为空或信息串。

    同一行再出现同种围栏字符说明这是行内代码（`` ```code``` ``），不是围栏行。
    """
    return _opening_fence_marker(line) is not None


def _is_closing_fence_line(
    line: str, fence_char: str, fence_len: int, quoted: bool
) -> bool:
    """整行闭合围栏：同字符且不短于开启围栏，引用围栏可丢引用前缀。"""
    payload = _split_quote_prefix(line)[1] if quoted else line
    match = re.match(r"^\s*(`{3,}|~{3,})[ \t]*$", payload)
    if match is None:
        return False
    marker = match.group(1)
    return marker[0] == fence_char and len(marker) >= fence_len


def _split_code_spans(text: str) -> list[str]:
    """Split text into closed code spans and ordinary Markdown spans.

    开启围栏只在行首（可带引用前缀/缩进），闭合围栏必须独占一行；行中的
    同字符围栏或单行行内代码都不是围栏边界。未闭合的围栏留在文本流里按
    正文处理。
    """
    lines = text.splitlines()
    parts: list[str] = []
    pending: list[str] = []
    index = 0
    while index < len(lines):
        opening = _opening_fence_marker(lines[index])
        if opening is None:
            pending.append(lines[index])
            index += 1
            continue
        quoted = _quoted_fence(lines[index]) is not None
        close_index = None
        for probe in range(index + 1, len(lines)):
            if _is_closing_fence_line(
                lines[probe], opening[0], opening[1], quoted
            ):
                close_index = probe
                break
        if close_index is None:
            pending.append(lines[index])
            index += 1
            continue
        if pending:
            parts.append("\n".join(pending))
            pending = []
        parts.append("\n".join(lines[index : close_index + 1]))
        index = close_index + 1
    if pending:
        parts.append("\n".join(pending))
    return parts


def _opening_fence_prose(line: str) -> str:
    """开围栏行中围栏标记之前的引用正文；没有则返回空串。"""
    if _quoted_fence(line) is None:
        return ""
    prefix, payload = _split_quote_prefix(line)
    match = re.search(r"(`{3,}|~{3,})", payload)
    if match is None:
        return ""
    before = payload[: match.start()]
    if not before.strip():
        return ""
    return prefix + before


def _clean_code_span(span: str) -> str:
    lines = span.splitlines()
    opening = _opening_fence_marker(lines[0]) if lines else None
    if len(lines) < 2 or opening is None:
        return span
    quoted = _quoted_fence(lines[0]) is not None
    if not _is_closing_fence_line(
        lines[-1], opening[0], opening[1], quoted
    ):
        # 未闭合围栏（含单行行内 ```code```）：按正文原样保留，不剥围栏行。
        return span
    body = lines[1:-1]
    # 引用正文后接围栏（> 示例：```python）时保留围栏前的正文，
    # 只剥围栏标记与语言标识。
    prose = _opening_fence_prose(lines[0])
    if prose:
        body = [prose, *body]
    return "\n".join(body)


def _clean_heavy_chunk_with_mdit(text: str, *, markdown_region: bool) -> str:
    """Clean heavy Markdown while keeping code block bodies untouched by the renderer."""
    cleaned_parts: list[str] = []
    literals: list[str] = []
    for part in _split_code_spans(text):
        part_lines = part.splitlines()
        if part_lines and _is_opening_fence_line(part_lines[0]):
            cleaned_parts.append(_clean_code_span(part))
            continue
        if markdown_region:
            cleaned_parts.append(
                _render_heavy_markdown(
                    _clean_markdown_region_heavy(part, literals)
                )
            )
        else:
            cleaned_parts.append(
                _render_heavy_markdown(_clean_heavy_text_regex(part, literals))
            )
    return _restore_literals("\n".join(cleaned_parts).strip(), literals)


def clean_heavy_markdown(text: str) -> str:
    """Clean all Markdown while preserving JSON and code/table/list content."""
    if not text:
        return text
    chunks = split_protected_blocks(text)
    if not chunks:
        return text

    cleaned_parts: list[str] = []
    for kind, chunk in chunks:
        if kind == "json":
            cleaned_parts.append(chunk)
        elif kind == "markdown":
            cleaned_parts.append(
                _clean_heavy_chunk_with_mdit(chunk, markdown_region=True)
            )
        else:
            cleaned_parts.append(
                _clean_heavy_chunk_with_mdit(chunk, markdown_region=False)
            )
    return "\n".join(part for part in cleaned_parts if part is not None).strip()


def clean_markdown_by_mode(text: str, mode: str) -> str:
    """Apply the configured Markdown cleaning mode."""
    normalized_mode = str(mode or "light").strip().lower()
    if normalized_mode == "heavy":
        return clean_heavy_markdown(text)
    if normalized_mode == "light":
        return clean_light_markdown(text)
    return text
