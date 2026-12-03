"""智能分段插件内部模块。"""
from __future__ import annotations

import math
import re
import unicodedata

from astrbot.api import logger

from .core import _as_nonneg_int, is_action_only_text, is_ascii_alnum, is_non_natural_language
from .protection import has_protected_block, is_markdown_document
from .boundary import (
    _ends_at_hard_sentence,
    _force_split_by_symbols,
    _mask_inline_atoms,
    _MIN_FRAGMENT_CHARS,
    _normalize_cut_words,
    _no_split_guard,
    _pick_priority_cut,
    _restore_inline_atoms,
)


# 单次打包允许的最大切分次数，纯属防御上限，正常输入远达不到。
_MAX_CUT_ITERATIONS = 4096

# 切点两侧都不短于目标长度的该比例时才算「均衡切点」。
_CUT_BALANCED_RATIO = 0.5

# 段落分隔只由空行承担；单换行仍视为同一段落内的软换行。
_PARAGRAPH_TRAIL_CHARS = " \t\u3000"

# 协议标记（[At:]/[Face:]/[CQ:]，允许连续多个）整段不可拆。
_PROTOCOL_MARKER_RE = re.compile(r"(?:\[(?:At|Face|CQ):[^\[\]]*\]\s*)+")

# _mask_inline_atoms 生成的占位符形如 \x00<前缀><编号>\x00。
_ATOM_PLACEHOLDER_RE = re.compile(r"\x00([A-Z])(\d+)\x00")


def _is_protocol_marker_segment(text: str) -> bool:
    """整段是否只由一个或多个协议标记组成，不含普通正文。"""
    stripped = str(text or "").strip()
    if not stripped.startswith(("[At:", "[Face:", "[CQ:")):
        return False
    return _PROTOCOL_MARKER_RE.fullmatch(stripped) is not None


def _ends_with_paragraph_break(text: str) -> bool:
    """判断文本末尾（忽略行尾空白）是否停在空行（两个及以上换行）上。"""
    core = text.rstrip(_PARAGRAPH_TRAIL_CHARS)
    if not core.endswith("\n"):
        return False
    # CRLF 的 \r 也要从行尾簇里剥掉，否则 "\r\n\r\n" 只数到一个 \n。
    trailing = core[len(core.rstrip("\r\n" + _PARAGRAPH_TRAIL_CHARS)):]
    return trailing.count("\n") >= 2


def compute_target_segment_length(
    text: str,
    max_segments: int | str = 0,
    max_chars_per_segment: int | str = 0,
    sentence_lengths: list[int] | None = None,
) -> int:
    """Compute the code-layer target length for ordinary chat segments."""
    max_segs = _as_nonneg_int(max_segments)
    max_chars = _as_nonneg_int(max_chars_per_segment)

    total = len(str(text or ""))
    if sentence_lengths:
        avg = sum(sentence_lengths) / len(sentence_lengths)
        # 固定 20 字下限会让短消息被强行拼到 20 字；改为随平均句长增长的
        # 软下限：至少给平均句长再留 8 字，同时保留 1.5 倍均长的主预算。
        target = max(round(avg * 1.5), round(avg + 8))
    else:
        target = max(90 + round(total * 0.06), 100)
    if max_segs > 0:
        target = max(target, math.ceil(total / max_segs))
    if max_chars > 0:
        target = min(target, max_chars)
    return max(1, target)


_ASCII_SENTENCE_TAIL_CHARS = frozenset(".!?,;:\"'")


def _join_adjacent(left: str, right: str) -> str:
    """Join two segments without physically gluing ASCII words together.

    只负责补空格，不负责长度：调用方用 ``len(merged)`` 判断是否接受合并。
    若在这里为凑长度上限退回无空格拼接，就会出现「p.m.We」这类粘连。
    """
    if not left:
        return right
    if not right:
        return left
    if left[-1].isspace() or right[0].isspace():
        return left + right
    # 英文句子合并：左段以句末标点结尾、右段以字母数字开头时同样要补空格，
    # 否则「5 p.m.」+「We ran」会粘成「p.m.We」。
    if (
        is_ascii_alnum(right[0])
        and (is_ascii_alnum(left[-1]) or left[-1] in _ASCII_SENTENCE_TAIL_CHARS)
    ):
        return left + " " + right
    return left + right


def _merge_to_global_max(
    segments: list[str],
    max_segments: int,
    max_chars: int,
) -> list[str]:
    """全局合并普通文本段以满足硬段数，同时保护动作段与受保护块不被合并。"""
    if max_segments <= 0 or len(segments) <= max_segments:
        return list(segments)
    result = list(segments)
    while len(result) > max_segments:
        best_index: int | None = None
        best_length: int | None = None
        for index in range(len(result) - 1):
            left = result[index]
            right = result[index + 1]
            if (
                is_action_only_text(left)
                or is_action_only_text(right)
                or _is_unsplittable_segment(left)
                or _is_unsplittable_segment(right)
                or has_protected_block(left)
                or has_protected_block(right)
                or _ends_with_paragraph_break(left)
            ):
                continue
            merged = _join_adjacent(left, right)
            if max_chars > 0 and len(merged) > max_chars:
                continue
            if best_length is None or len(merged) < best_length:
                best_index = index
                best_length = len(merged)
        if best_index is None:
            break
        result[best_index] = _join_adjacent(
            result[best_index],
            result[best_index + 1],
        )
        del result[best_index + 1]
    return result


def _force_join_for_cap(left: str, right: str) -> str:
    """Join adjacent segments for the final hard cap without losing content.

    受保护块（JSON/代码等）之间保留空行分隔以维持结构可读性；
    动作段与普通正文直接连排，避免聊天气泡内出现无意义空行。
    """
    if has_protected_block(left) or has_protected_block(right):
        return left.rstrip() + "\n\n" + right.lstrip()
    left_body = left.rstrip()
    right_body = right.lstrip()
    left_ws = left[len(left_body):]
    right_ws = right[: len(right) - len(right_body)]
    # 硬上限合并也不能把行/段落边界粘掉：任一侧带换行时保留一个换行。
    if "\n" in left_ws or "\n" in right_ws:
        return left_body + "\n" + right_body
    return _join_adjacent(left_body, right_body)


def _force_merge_to_max_segments(
    segments: list[str],
    max_segments: int,
) -> list[str]:
    """Final fallback that guarantees the segment count hard cap is met."""
    if max_segments <= 0 or len(segments) <= max_segments:
        return list(segments)

    result = list(segments)
    while len(result) > max_segments:
        # 循环条件保证 result 至少两段，range 非空，首轮必选出 best_index。
        best_index = 0
        best_length: int | None = None
        for index in range(len(result) - 1):
            merged = _force_join_for_cap(result[index], result[index + 1])
            if best_length is None or len(merged) < best_length:
                best_index = index
                best_length = len(merged)
        result[best_index] = _force_join_for_cap(
            result[best_index],
            result[best_index + 1],
        )
        del result[best_index + 1]
    return result


def _split_at_priority_cut(
    text: str,
    max_chars: int,
    no_split_around: list[str] | None = None,
) -> tuple[str, str] | None:
    """按标点优先级在超长 text 内切出一段，返回 (前段, 后段)。

    只服务硬单条长度约束：text 超过 max_chars 时，在标点候选里选离
    单条上限最近的切点，尽量减少段数；找不到可用候选时返回 None，
    由调用方走纯物理拆分兜底。no_split_around 保护的切点不参与选点。
    """
    if not _should_priority_cut(text, max_chars):
        return None
    position = _pick_priority_cut(
        text,
        max_chars,
        max_chars,
        max(_MIN_FRAGMENT_CHARS, round(max_chars * _CUT_BALANCED_RATIO)),
        no_split_around=no_split_around,
    )
    if position is None:
        return None
    head = text[:position].strip()
    tail = text[position:].lstrip()
    if not head or not tail:
        return None
    return head, tail


def _should_priority_cut(text: str, max_chars: int) -> bool:
    """判断片段是否值得按标点切分：仅当超过硬单条长度。

    目标长度只驱动合并（join 到 target 封口），不驱动句内切分——
    段落由完整句子组成是更高优先级，超过目标长度的完整句子保持完整。
    """
    return max_chars > 0 and len(text) > max_chars


def _cut_text_to_max(
    text: str,
    max_chars: int,
    no_split_around: list[str] | None = None,
) -> list[str]:
    """把普通文本按标点优先级切到每段不超过硬单条长度；未超限时原样返回。"""
    current = text.strip()
    if not current:
        return []
    parts: list[str] = []
    iterations = 0
    while max_chars > 0 and len(current) > max_chars and iterations < _MAX_CUT_ITERATIONS:
        split = _split_at_priority_cut(current, max_chars, no_split_around)
        if split is None:
            break
        head, tail = split
        if len(tail) >= len(current):
            break
        parts.append(head)
        current = tail
        iterations += 1
    if current:
        if max_chars > 0 and len(current) > max_chars:
            # 标点切分压不到 max_chars 以内时，交回既有的纯物理超长拆分，
            # 保证单段不超过 max_chars（受保护块与原子段不经过本函数）。
            parts.extend(_hard_split_overlong(current, max_chars))
        else:
            parts.append(current)
    return [part for part in parts if part]


def pack_segments_to_target(
    segments: list[str],
    target: int,
    max_segments: int | str = 0,
    max_chars_per_segment: int | str = 0,
    no_split_around: list[str] | None = None,
) -> list[str]:
    """把原子段按句子边界打包到目标长度附近，段落由完整句子组成。

    合并在完整句子之间进行（join 到 target 封口），不在跨句合并块内部
    做句内切分；句内标点切分只用于单个句子超过硬单条长度的场景。
    动作段与受保护块保持原子性，硬上限仍由既有逻辑兜底。
    no_split_around 非空时，紧跟保护词的标点切点不参与选点（§5.4），
    但硬上限兜底的物理拆分不受其约束。
    """
    max_segs = _as_nonneg_int(max_segments)
    max_chars = _as_nonneg_int(max_chars_per_segment)
    effective_target = max(1, int(target))

    # 不在此处 strip：片段边缘的空白/换行是 ASCII 句间空格与段落分隔的
    # 唯一载体，_join_adjacent 依赖它决定是否补空格或保留换行。只在最终
    # 输出时清理首尾。
    cleaned = [seg for seg in segments if seg and seg.strip()]
    if not cleaned:
        return []

    packed = _pack_with_priority_cuts(
        cleaned, effective_target, max_chars, allow_cut=True,
        no_split_around=no_split_around,
    )
    if max_segs > 0 and len(packed) > max_segs:
        # 标点切分把段数顶过 max_segments 时回退到不切分的原贪心结果：
        # 否则硬上限阶段会强制合并出超过 max_chars_per_segment 的段，属于退步。
        plain = _pack_with_priority_cuts(
            cleaned, effective_target, max_chars, allow_cut=False,
            no_split_around=no_split_around,
        )
        if len(plain) < len(packed):
            packed = plain

    if max_segs > 0:
        packed = _merge_to_global_max(packed, max_segs, max_chars or effective_target)
        if len(packed) > max_segs:
            forced = _force_merge_to_max_segments(packed, max_segs)
            # 强制合并只有真的产生装不下的段时才尝试拼回重排，
            # 避免重排改写大量本可合规收场的布局。
            if _has_overlong_ordinary_segment(forced, max_chars):
                repacked = _repack_within_caps(
                    packed, effective_target, max_segs, max_chars,
                    no_split_around=no_split_around,
                )
            else:
                repacked = None
            if repacked is None:
                if _has_overlong_ordinary_segment(forced, max_chars):
                    logger.warning(
                        "文本长度超过 max_segments * max_chars_per_segment，"
                        "无法同时满足段数上限与单条长度上限；已优先压缩段数，"
                        "允许单条超过 max_chars_per_segment"
                    )
                packed = forced
            else:
                packed = repacked
    attached = _attach_protocol_marker_segments(packed)
    return [segment.strip() for segment in attached if segment.strip()]


def _has_overlong_ordinary_segment(segments: list[str], max_chars: int) -> bool:
    """是否存在会破坏硬单条长度的普通段（受保护块与原子段豁免）。"""
    if max_chars <= 0:
        return False
    return any(
        len(segment) > max_chars and not _is_unsplittable_segment(segment)
        for segment in segments
    )


def _pack_with_priority_cuts(
    cleaned: list[str],
    target: int,
    max_chars: int,
    *,
    allow_cut: bool,
    no_split_around: list[str] | None = None,
) -> list[str]:
    """按目标长度打包已清洗的原子段；allow_cut 为假时保持原贪心边界。"""

    def _flush(current_text: str) -> list[str]:
        if not current_text:
            return []
        if _is_unsplittable_segment(current_text):
            return [current_text]
        if allow_cut:
            return _cut_text_to_max(current_text, max_chars, no_split_around)
        # 不切分模式只做硬单条长度兜底，不做标点优先选点，
        # 保证该分支输出的是最接近原贪心边界的布局。
        if max_chars > 0 and len(current_text) > max_chars:
            return _hard_split_overlong(current_text, max_chars)
        return [current_text]

    packed: list[str] = []
    current = ""
    for segment in cleaned:
        if _is_protocol_marker_segment(segment):
            # 句末标记优先并入前一段；只有合并后超过硬单条长度时才
            # 留给收尾阶段挂回前段，避免在 _cut_text_to_max 中断开标记。
            candidate = _join_adjacent(current, segment) if current else segment
            if current and max_chars > 0 and len(candidate) > max_chars:
                packed.extend(_flush(current))
                current = segment
            else:
                current = candidate
            continue
        if _is_unsplittable_segment(segment):
            if current:
                packed.extend(_flush(current))
                current = ""
            packed.append(segment)
            continue
        if not current:
            current = segment
            continue
        if _ends_with_paragraph_break(current):
            packed.extend(_flush(current))
            current = segment
            continue
        # 2026-09-13 用户裁定：省略号开头的段是独立停顿起手（「……是老师
        # 画的吗。」），不并入前段，避免「句号+省略号」符号连排在段尾。
        if segment.lstrip().startswith(("…", "...")):
            packed.extend(_flush(current))
            current = segment
            continue
        if _ends_at_hard_sentence(current):
            packed.extend(_flush(current))
            current = segment
            continue
        candidate = _join_adjacent(current, segment)
        if len(candidate) <= target:
            current = candidate
            continue
        # 合并块超目标长度时在句边界封口，不做跨句的句内切分：
        # 段落始终由完整句子组成，句内切分只保留给单个超长句子
        # （由 _flush 的 _cut_text_to_max 在该句子内按标点降级处理）。
        packed.extend(_flush(current))
        current = segment
    if current:
        packed.extend(_flush(current))
    return packed


def _repack_within_caps(
    segments: list[str],
    target: int,
    max_segments: int,
    max_chars: int,
    no_split_around: list[str] | None = None,
) -> list[str] | None:
    """合并死锁且容量可行时的自救：拼回长文本按标点重新切分。

    切分布局可能让「连续划分成 max_segments 个不超过 max_chars 的块」无解，
    此时把同 run 的文本段按原顺序拼回，再按标点优先级与硬单条长度重切。
    每轮的目标长度取 max(target, 剩余均摊 share)：share 更大说明容量紧张，
    必须按均摊收口才能装进剩余段数预算，硬上限优先于目标长度。
    受保护块绝不允许拼回（会被拆坏），出现即放弃；返回 None 表示无法在
    硬上限内重排，由调用方走强制合并兜底。
    """
    if max_segments <= 0 or max_chars <= 0:
        return None
    for segment in segments:
        if (
            has_protected_block(segment)
            or is_markdown_document(segment)
            or is_non_natural_language(segment)
            or is_action_only_text(segment)
            or _is_protocol_marker_segment(segment)
        ):
            return None
    total = sum(len(segment) for segment in segments)
    if total > max_segments * max_chars:
        return None
    joined = ""
    for segment in segments:
        joined = _join_adjacent(joined, segment)
    if not joined:
        return None

    parts: list[str] = []
    current = joined
    remaining = max_segments
    while remaining > 1 and len(current) > max_chars:
        share = -(-len(current) // remaining)
        goal = max(target, share)
        # 切点必须给尾部留出剩余段数装得下的空间，否则尾段会越过硬单条长度。
        min_position = len(current) - (remaining - 1) * max_chars
        position = _pick_priority_cut(
            current,
            goal,
            max_chars,
            max(_MIN_FRAGMENT_CHARS, round(share * _CUT_BALANCED_RATIO)),
            min_position,
            no_split_around=no_split_around,
        )
        if position is None:
            # 没有可用标点/空白候选：按硬单条上限物理切，避免一次切出
            # 多于剩余段数的块；行内代码/链接由 _hard_split_overlong 保护。
            chunks = _hard_split_overlong(current, max_chars)
            if len(chunks) > remaining:
                # 原子段本身超长时退到均摊切一刀，保证推进。
                cut = min(max_chars, max(share, min_position))
                if cut <= 0 or cut >= len(current):
                    return None
                parts.append(current[:cut].strip())
                current = current[cut:].lstrip()
                remaining -= 1
                continue
            if len(chunks) <= 1:
                return None
            parts.extend(chunks[:-1])
            current = chunks[-1]
            remaining -= len(chunks) - 1
            continue
        head = current[:position].strip()
        tail = current[position:].lstrip()
        if not head or not tail or len(tail) >= len(current):
            return None
        parts.append(head)
        current = tail
        remaining -= 1
    parts.append(current)
    if len(parts) > max_segments:
        return None
    if any(len(part) > max_chars for part in parts):
        return None
    return parts


def _is_unsplittable_segment(segment: str) -> bool:
    """Return True for protected JSON/Markdown/protocol-marker segments that must not be cut."""
    stripped = str(segment or "").strip()
    if not stripped:
        return True
    return (
        is_action_only_text(stripped)
        or is_non_natural_language(stripped)
        or is_markdown_document(stripped)
        or _is_protocol_marker_segment(stripped)
    )


def _attach_protocol_marker_segments(segments: list[str]) -> list[str]:
    """把纯协议标记片段并入相邻正文，保证标记不单独成条。

    句末标记并入前一段末尾；段首标记作为前缀并入下一段开头。前一段是
    受保护块时不直接追加（避免破坏围栏行），改挂到下一段开头。
    """
    result: list[str] = []
    pending_prefix = ""
    for segment in segments:
        if _is_protocol_marker_segment(segment):
            if result and not has_protected_block(result[-1]):
                result[-1] = _join_adjacent(result[-1], segment)
            else:
                pending_prefix = _join_adjacent(pending_prefix, segment)
            continue
        if pending_prefix:
            segment = _join_adjacent(pending_prefix, segment)
            pending_prefix = ""
        result.append(segment)
    if pending_prefix:
        result.append(pending_prefix)
    return result


def _ends_with_force_symbol(text: str, symbols: list[str] | None) -> bool:
    """段尾是否正好落在强制切分符号上（该符号按约定留在前段末尾）。"""
    if not symbols:
        return False
    ending = unicodedata.normalize("NFKC", text.rstrip())
    for symbol in symbols:
        key = unicodedata.normalize("NFKC", str(symbol))
        if key and ending.endswith(key):
            return True
    return False


def merge_short_tail_segment(
    segments: list[str],
    max_chars: int,
    threshold: int,
    *,
    force_split_symbols: list[str] | None = None,
) -> list[str]:
    """短尾合并（§5.3）：所有切分与约束完成后只检查最后一段。

    末段长度 ≤ threshold 且前后两段都不是原子块/受保护块时并入前一段；
    合并后超过 max_chars 则放弃（硬单条长度优先）。单次合并，不递归。
    强制切分产生的短尾不合并：配置约定「其他规则都拦不住」。
    """
    if threshold <= 0 or len(segments) < 2:
        return list(segments)
    tail = segments[-1].strip()
    previous = segments[-2].strip()
    if not tail or len(tail) > threshold:
        return list(segments)
    if _ends_with_paragraph_break(segments[-2]):
        return list(segments)
    if _ends_with_force_symbol(previous, force_split_symbols):
        return list(segments)
    if (
        _is_unsplittable_segment(tail)
        or _is_unsplittable_segment(previous)
        or has_protected_block(tail)
        or has_protected_block(previous)
    ):
        return list(segments)
    merged = _join_adjacent(previous, tail)
    if max_chars > 0 and len(merged) > max_chars:
        return list(segments)
    return segments[:-2] + [merged]


def apply_no_split_boundaries(
    segments: list[str],
    no_split_around: list[str] | None,
    max_chars: int = 0,
) -> list[str]:
    """llm 引擎重建后的确定性边界过滤（§5.4）。

    重建边界之后紧跟保护词（允许中间有空白，全半角等价）时移除该边界，
    把相邻两段按原顺序合回。原子块与受保护块不参与合并；合并后超过
    max_chars 时保持原边界（硬上限优先于软约束）。
    """
    guarded_keys, max_key_len = _normalize_cut_words(no_split_around)
    if not guarded_keys or len(segments) < 2:
        return list(segments)
    result = [segments[0]]
    for segment in segments[1:]:
        previous = result[-1]
        guarded = _no_split_guard(segment, 0, guarded_keys, max_key_len)
        mergeable = (
            guarded
            and not _is_unsplittable_segment(previous)
            and not _is_unsplittable_segment(segment)
            and not has_protected_block(previous)
            and not has_protected_block(segment)
        )
        if mergeable:
            merged = _join_adjacent(previous, segment)
            if max_chars <= 0 or len(merged) <= max_chars:
                result[-1] = merged
                continue
        result.append(segment)
    return result


def _atom_local_index(
    atoms: list[str], token_prefix: str, token_number: int
) -> int | None:
    """占位符在本批 atoms 中的下标；不属于本批（外层掩码）时返回 None。"""
    token_ids = getattr(atoms, "token_ids", None)
    if token_ids is not None:
        try:
            return token_ids.index(token_number)
        except ValueError:
            return None
    atom_prefix = getattr(atoms, "prefix", "A")
    if token_prefix != atom_prefix:
        return None
    if 0 <= token_number < len(atoms):
        return token_number
    return None


def _split_by_symbols_outside_atoms(text: str, symbols: list[str]) -> list[str]:
    """按强制符号切分文本，行内原子占位符作为整体不参与匹配。

    _force_split_by_symbols 会把行内代码/链接/URL/CQ 掩码成含 ``A`` 与数字
    的占位符，再在掩码文本上查找符号；若配置的符号本身是 ``A``、数字或
    ``\\x00``，占位符会被命中并切断。这里先切出占位符，只在普通文本块上
    调用符号切分，再把原子按原顺序拼回，保证原文不变。
    """
    masked, atoms = _mask_inline_atoms(text)
    if not atoms and not _ATOM_PLACEHOLDER_RE.search(masked):
        return _force_split_by_symbols(text, symbols)

    pieces: list[str] = []
    current = ""
    cursor = 0
    for match in _ATOM_PLACEHOLDER_RE.finditer(masked):
        chunk = masked[cursor : match.start()]
        if chunk:
            split_parts = _force_split_by_symbols(chunk, symbols)
            current += split_parts[0]
            for part in split_parts[1:]:
                pieces.append(current)
                current = part
        atom_index = _atom_local_index(atoms, match.group(1), int(match.group(2)))
        # 不属于本批的占位符来自外层掩码，原样保留交给外层还原。
        current += match.group(0) if atom_index is None else atoms[atom_index]
        cursor = match.end()
    tail = masked[cursor:]
    if tail:
        split_parts = _force_split_by_symbols(tail, symbols)
        current += split_parts[0]
        for part in split_parts[1:]:
            pieces.append(current)
            current = part
    if current:
        pieces.append(current)
    return pieces or [text]


def apply_force_split_to_segments(
    segments: list[str],
    symbols: list[str] | None,
) -> list[str]:
    """llm 引擎重建后的确定性强制再切分（§5.5）。

    对每个非受保护片段按强制符号切开（符号保留在前段末尾）；受保护块
    与原子段保持完整。切分后的段数与长度超限由后续硬上限逻辑兜底。
    """
    if not symbols:
        return list(segments)
    result: list[str] = []
    for segment in segments:
        if _is_unsplittable_segment(segment) or has_protected_block(segment):
            result.append(segment)
            continue
        result.extend(_split_by_symbols_outside_atoms(segment, symbols))
    return result


def force_split_outside_inline_atoms(
    segments: list[str],
    symbols: list[str] | None,
) -> list[str]:
    """按强制符号切分，行内代码/链接/URL 内的同名符号不参与切分。"""
    return apply_force_split_to_segments(segments, symbols)


def _is_symbol_only_piece(segment: str, symbols: list[str]) -> bool:
    """片段除强制符号外没有别的可见字符（符号可能长于一个字符、全半角等价）。"""
    rest = unicodedata.normalize("NFKC", segment.strip())
    if not rest:
        return False
    normalized = sorted(
        {
            unicodedata.normalize("NFKC", str(symbol))
            for symbol in symbols
            if str(symbol)
        },
        key=len,
        reverse=True,
    )
    if not normalized:
        return False
    progressed = True
    while progressed and rest:
        progressed = False
        for symbol in normalized:
            if rest.startswith(symbol):
                rest = rest[len(symbol) :]
                progressed = True
                break
    return not rest


def attach_symbol_only_pieces(
    segments: list[str],
    symbols: list[str] | None,
) -> list[str]:
    """把只剩强制符号的片段挂回前一段末尾（§5.5「符号留在前段末尾」）。

    打包后再按符号切分时，若某段以符号开头，切分会产出一个只含符号的
    片段；按既定语义它属于前一条消息的结尾，不能单独成条。前一段是受
    保护块时改与下一段合并：拼到闭合围栏后会把围栏行破坏掉。
    """
    if not symbols:
        return list(segments)
    attached: list[str] = []
    index = 0
    total = len(segments)
    # 首段没有前一段可挂：收集连续纯符号前缀，整体并入下一段开头。
    if total and _is_symbol_only_piece(segments[0], symbols):
        leading = ""
        while index < total and _is_symbol_only_piece(segments[index], symbols):
            leading += segments[index]
            index += 1
        if index < total:
            attached.append(leading + segments[index])
            index += 1
        else:
            attached.append(leading)
    while index < total:
        segment = segments[index]
        if attached and _is_symbol_only_piece(segment, symbols):
            if not has_protected_block(attached[-1]):
                attached[-1] = attached[-1] + segment
                index += 1
                continue
            next_segment = segments[index + 1] if index + 1 < total else ""
            if (
                next_segment
                and not _is_unsplittable_segment(next_segment)
                and not has_protected_block(next_segment)
            ):
                attached.append(segment + next_segment)
                index += 2
                continue
        attached.append(segment)
        index += 1
    return attached


def _adjust_cut_outside_atom(masked: str, cut: int) -> int:
    """切点落在行内原子占位符内部时，退到占位符之前（占位符在行首则之后）。"""
    for match in _ATOM_PLACEHOLDER_RE.finditer(masked):
        if match.start() < cut < match.end():
            return match.start() if match.start() > 0 else match.end()
    return cut


def _hard_split_overlong(segment: str, max_chars: int) -> list[str]:
    """Split a long ordinary segment at punctuation or whitespace.

    行内代码、链接与裸 URL 先整体掩码，切点落在原子内部时退到原子之外，
    保证这些内容不会被从中间切断；单个原子本身超过上限时整段保留。
    """
    if max_chars <= 0:
        # 上限为 0 表示不限制；此处必须提前返回，否则下面的循环不会推进。
        return [segment]
    masked, atoms = _mask_inline_atoms(segment)
    if atoms or _ATOM_PLACEHOLDER_RE.search(masked):
        parts: list[str] = []
        remaining = masked
        while len(remaining) > max_chars:
            cut = max_chars
            for separator in ("\n", "，", ",", "、", "；", ";", "。", "！", "？", " "):
                idx = remaining.rfind(separator, 0, cut)
                if idx > max_chars // 2:
                    cut = idx + len(separator)
                    break
            cut = _adjust_cut_outside_atom(remaining, cut)
            if cut <= 0 or cut >= len(remaining):
                break
            parts.append(_restore_inline_atoms(remaining[:cut].strip(), atoms))
            remaining = remaining[cut:].strip()
        if remaining:
            parts.append(_restore_inline_atoms(remaining, atoms))
        return parts or [segment]
    parts = []
    remaining = segment
    while len(remaining) > max_chars:
        cut = max_chars
        for separator in ("\n", "，", ",", "、", "；", ";", "。", "！", "？", " "):
            idx = remaining.rfind(separator, 0, cut)
            if idx > max_chars // 2:
                cut = idx + len(separator)
                break
        parts.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        parts.append(remaining)
    return parts
