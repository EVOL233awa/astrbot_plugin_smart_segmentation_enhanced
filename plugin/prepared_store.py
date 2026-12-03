"""预处理分段缓存：存储、自愈拼合与事件直取。

从 main.py 拆出（行为等价）。实例状态 ``_prepared_segments`` 由
main.SmartSegmentationPlugin.__init__ 初始化，本模块仅作类型声明。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from . import _PREPARED_EXTRA_KEY, _PREPARED_SEGMENT_TTL_SECONDS
from .settings import SegmentationSettings
from ..segmentation import (
    align_prepared_in_outbound,
    hash_normalized_text,
    is_action_only_text,
    local_fallback_split,
    normalize_content_key,
    normalize_response_text_for_key,
    reconstruct_segments_from_model_output,
    stabilize_segment_lengths,
)


@dataclass(slots=True)
class PreparedSegments:
    segments: list[str]
    raw_norm_text: str  # 缓存此分段对应的原始文本规范化表示，用作自愈拼合时的唯一基准
    expires_at: float
    match_key: str = ""


def _rebuild_prepared_segments(
    segments: list[str],
    outbound_text: str,
) -> list[str] | None:
    """用预分段边界在 outbound 原文上重建，保留新插入的 emoji/标点。

    预分段只提供切点，重建后的段文本全部来自 outbound，因此正文内部
    新增字符不会丢失；签名校验不通过时返回 None，由调用方本地重切。
    """
    rebuilt = reconstruct_segments_from_model_output(
        list(segments),
        outbound_text,
        max_segments=0,
    )
    if not rebuilt:
        return None
    if normalize_content_key("".join(rebuilt)) != normalize_content_key(
        outbound_text
    ):
        return None
    return rebuilt


def _merge_non_alnum_edges(
    segments: list[str],
    outbound_text: str,
    prepared_text: str,
) -> list[str] | None:
    """outbound 只在头/尾多了非字母数字内容时，把差异贴回首/末段。

    内容签名忽略标点与 emoji，所以这类差异会被签名判成「同一文本」；直接
    返回 prepared 分段会让新增的 emoji/标点从消息里消失。
    """
    if not segments or not outbound_text or not prepared_text:
        return None
    index = outbound_text.find(prepared_text)
    if index < 0:
        return None
    prefix = outbound_text[:index]
    suffix = outbound_text[index + len(prepared_text):]
    if normalize_content_key(prefix) or normalize_content_key(suffix):
        return None
    merged = list(segments)
    if prefix.strip():
        merged[0] = prefix + merged[0]
    if suffix.strip():
        merged[-1] = merged[-1] + suffix
    return merged


class PreparedStoreMixin:
    """预处理分段缓存池：由 main.SmartSegmentationPlugin 组合使用。"""

    # 以下实例属性由 main.__init__ 统一初始化，此处仅作类型声明。
    _prepared_segments: dict[tuple[str, str], PreparedSegments]

    def _store_prepared_segments(
        self,
        session: str,
        response_text: str,
        segments: list[str],
    ) -> None:
        """将预处理的分段结果及原始文本的特征摘要写入高速缓存。"""
        self._prune_expired_prepared_segments()
        text_hash = hash_normalized_text(response_text)
        normalized_session = str(session or "").strip()
        if not normalized_session or not text_hash:
            return

        # 缓存分段结果的同时，缓存其原始文本的规范化特征，作为未来恢复拼接拼合的基准
        self._prepared_segments[(normalized_session, text_hash)] = PreparedSegments(
            segments=list(segments),
            raw_norm_text=normalize_response_text_for_key(response_text),
            expires_at=time.monotonic() + _PREPARED_SEGMENT_TTL_SECONDS,
            match_key=normalize_content_key(response_text),
        )

    def _take_prepared_segments_from_event(
        self,
        event: AstrMessageEvent,
        outbound_text: str,
        *,
        settings: SegmentationSettings,
    ) -> list[str] | None:
        """Use segments bound to the current event before falling back to hashing."""
        extra = event.get_extra(_PREPARED_EXTRA_KEY, None)
        if not isinstance(extra, dict):
            return None

        prepared_text = str(extra.get("text") or "")
        prepared_segments = extra.get("segments")
        if not prepared_text or not isinstance(prepared_segments, list):
            return None
        if not prepared_segments:
            return []

        if outbound_text == prepared_text:
            return list(prepared_segments)

        merged_edges = _merge_non_alnum_edges(
            list(prepared_segments),
            outbound_text,
            prepared_text,
        )
        if merged_edges is not None:
            return merged_edges

        outbound_key = normalize_content_key(outbound_text)
        prepared_key = normalize_content_key(prepared_text)
        if outbound_key == prepared_key:
            # 内容签名忽略标点/emoji；只在头尾差异已由 _merge_non_alnum_edges
            # 处理时才能直接复用预分段。走到这里说明中间有插入或被改写字符，
            # 按预分段边界在 outbound 原文上重建，保留这些字符。
            return _rebuild_prepared_segments(prepared_segments, outbound_text)
        if outbound_key.startswith(prepared_key) and outbound_text.startswith(
            prepared_text
        ):
            segments = list(prepared_segments)
            suffix = outbound_text[len(prepared_text) :]
            # 补切预算与已有段数对齐，避免叠加后超出 max_segments
            # 触发装饰阶段的强制合并、破坏预处理分段边界。
            budget = (
                self._aligned_split_budget(segments, settings)
                if settings.max_segments > 0
                else 0
            )
            suffix_segments = local_fallback_split(
                suffix,
                budget,
                settings.max_chars_per_segment,
                pause_min_chars=settings.ellipsis_pause_min_chars,
                **self._split_option_kwargs(settings),
            )
            segments.extend(suffix_segments)
            return segments
        # Tool Loop / 中间插件改写会在 prepared 文本头部或尾部插入内容，
        # 按内容签名在 outbound 中定位 prepared，头部/尾部只补切插入部分，
        # 预处理的分段边界全部保留。
        aligned = align_prepared_in_outbound(outbound_text, prepared_text)
        if aligned is not None:
            head, middle, tail = aligned
            if normalize_response_text_for_key(
                middle
            ) != normalize_response_text_for_key(prepared_text):
                # prepared 段内部被改写/插入了字符（如开头 emoji 归入
                # middle），缓存分段无法覆盖，按预分段边界重建 outbound。
                return _rebuild_prepared_segments(
                    prepared_segments,
                    outbound_text,
                )
            segments = list(prepared_segments)
            segments = self._prepend_aligned_parts(
                segments,
                head,
                settings,
            )
            segments = self._append_aligned_parts(
                segments,
                tail,
                settings,
            )
            # 补切预算「至少保留 1 段以不丢内容」可能让总段数超出
            # max_segments（池内已占满时），此处强制合并兜底保证段数达标。
            if settings.max_segments > 0 and len(segments) > settings.max_segments:
                segments = stabilize_segment_lengths(
                    segments,
                    max_segments=settings.max_segments,
                    max_chars_per_segment=settings.max_chars_per_segment,
                    pause_min_chars=settings.ellipsis_pause_min_chars,
                    remove_thinking=settings.strip_thinking_tags,
                )
            return segments
        return None

    def _aligned_split_budget(self, segments: list[str], settings: SegmentationSettings) -> int:
        """计算对齐补切的段数预算：尽量不超出 max_segments，但至少保留 1 段以不丢内容。"""
        max_segments = settings.max_segments
        if max_segments <= 0:
            return 0
        return max(1, max_segments - len(segments))

    def _prepend_aligned_parts(
        self,
        segments: list[str],
        head_text: str,
        settings: SegmentationSettings,
    ) -> list[str]:
        """对 prepared 之前的插入文本按剩余段数预算本地补切并前置拼接。"""
        if not str(head_text or "").strip():
            return segments
        if segments and not normalize_content_key(head_text):
            # 纯符号/emoji 的前导插入跟着首段走，不单独占一条气泡。
            merged = list(segments)
            merged[0] = head_text + merged[0]
            return merged
        head_segments = local_fallback_split(
            head_text,
            self._aligned_split_budget(segments, settings),
            settings.max_chars_per_segment,
            pause_min_chars=settings.ellipsis_pause_min_chars,
            **self._split_option_kwargs(settings),
        )
        return head_segments + segments

    def _append_aligned_parts(
        self,
        segments: list[str],
        tail_text: str,
        settings: SegmentationSettings,
    ) -> list[str]:
        """对 prepared 之后的插入文本本地补切并后置拼接。"""
        if not str(tail_text or "").strip():
            return segments
        if segments and not normalize_content_key(tail_text):
            # 纯符号/emoji 的尾部插入跟着末段走，不单独占一条气泡。
            merged = list(segments)
            merged[-1] = merged[-1] + tail_text
            return merged
        budget = self._aligned_split_budget(segments, settings)
        tail_segments = local_fallback_split(
            tail_text,
            budget,
            settings.max_chars_per_segment,
            pause_min_chars=settings.ellipsis_pause_min_chars,
            **self._split_option_kwargs(settings),
        )
        return segments + tail_segments

    def _pop_prepared_segments(
        self,
        session: str,
        outbound_text: str,
        *,
        min_length: int = 15,
        max_segments: int = 0,
        max_chars_per_segment: int = 0,
        ellipsis_pause_min_chars: int = 4,
        force_split_symbols: list[str] | None = None,
        no_split_around: list[str] | None = None,
        merge_short_tail: bool = False,
        short_tail_threshold: int = 2,
        remove_thinking: bool = True,
    ) -> list[str] | None:
        """从预存库中获取分段结果（精确匹配 -> 顺序贪婪组合自愈 -> 本地高精分段兜底）。"""
        self._prune_expired_prepared_segments()
        normalized_session = str(session or "").strip()
        norm_outbound = normalize_response_text_for_key(outbound_text)
        if not normalized_session or not norm_outbound:
            return None
        # 短于 min_length 的 outbound 不应借用缓存里的旧分段：内容签名忽略
        # 标点，短文本极易与历史长文本的片段撞签名，复用后会把一条短回复
        # 拆成多条。
        if len(outbound_text) < min_length:
            return None

        # 1. 精确哈希匹配
        text_hash = hash_normalized_text(outbound_text)
        entry = self._prepared_segments.pop((normalized_session, text_hash), None)
        if entry is not None:
            return list(entry.segments)

        # 2. 顺序自愈：先用内容签名精确匹配，再按内容签名前缀贪婪拼接。
        # 内容签名忽略空白、大小写与标点，可覆盖 Markdown 清洗和 Tool Loop 合并带来的文本差异。
        session_entries = {
            key: val
            for key, val in self._prepared_segments.items()
            if key[0] == normalized_session
        }
        if session_entries:
            outbound_match_key = normalize_content_key(outbound_text)
            outbound_norm_text = normalize_response_text_for_key(outbound_text)
            for key, entry in session_entries.items():
                if entry.match_key and entry.match_key == outbound_match_key:
                    if outbound_norm_text != entry.raw_norm_text:
                        # 签名相同但正文内部有差异（emoji/标点被插入或
                        # 改写）：按预分段边界重建 outbound，保留新字符。
                        rebuilt = _rebuild_prepared_segments(
                            entry.segments,
                            outbound_text,
                        )
                        if rebuilt is not None:
                            self._prepared_segments.pop(key, None)
                            return rebuilt
                        continue
                    self._prepared_segments.pop(key, None)
                    return list(entry.segments)

            remaining = outbound_match_key
            assembled_segs = []
            matched_keys = []
            while remaining:
                best_match_len = 0
                best_match_segs = None
                best_match_key = None
                for key, val in session_entries.items():
                    piece = val.match_key
                    if (
                        piece == outbound_match_key
                        and outbound_norm_text != val.raw_norm_text
                    ):
                        # 整段签名相同但正文内部有差异，不能靠贪婪拼合复用。
                        continue
                    if piece and remaining.startswith(piece):
                        piece_length = len(piece)
                        if piece_length > best_match_len:
                            best_match_len = piece_length
                            best_match_segs = val.segments
                            best_match_key = key
                if best_match_segs is not None and best_match_key:
                    assembled_segs.extend(best_match_segs)
                    remaining = remaining[best_match_len:]
                    matched_keys.append(best_match_key)
                    # 同一缓存条目只能消费一次，避免重复文本把同一条目
                    # 反复拼进结果。
                    session_entries.pop(best_match_key, None)
                else:
                    break

            if not remaining and assembled_segs:
                for m_key in matched_keys:
                    self._prepared_segments.pop(m_key, None)
                return assembled_segs

            # 2.5 contains 对齐：prepared 文本出现在 outbound 中间
            # （Tool Loop 头部插入等场景，前缀拼合无法命中）。
            best_aligned_key: str | None = None
            best_aligned_entry: Any = None
            best_aligned_parts: tuple[str, str, str] | None = None
            for key, val in session_entries.items():
                if not val.match_key or len(val.match_key) < 8:
                    continue
                aligned = align_prepared_in_outbound(
                    outbound_text, val.raw_norm_text
                )
                if aligned is None:
                    continue
                if (
                    best_aligned_parts is None
                    or len(val.match_key) > len(
                        session_entries[best_aligned_key].match_key or ""
                    )
                ):
                    best_aligned_key = key
                    best_aligned_entry = val
                    best_aligned_parts = aligned
            if (
                best_aligned_key
                and best_aligned_entry is not None
                and best_aligned_parts is not None
            ):
                self._prepared_segments.pop(best_aligned_key, None)
                head, middle, tail = best_aligned_parts
                if normalize_response_text_for_key(
                    middle
                ) != best_aligned_entry.raw_norm_text:
                    # 缓存段内部出现新增字符时不能整段替换，按预分段边界
                    # 在 outbound 原文上重建，保留新增的 emoji/标点。
                    return _rebuild_prepared_segments(
                        best_aligned_entry.segments,
                        outbound_text,
                    )
                pooled_settings = SegmentationSettings(
                    max_segments=max_segments,
                    max_chars_per_segment=max_chars_per_segment,
                    ellipsis_pause_min_chars=ellipsis_pause_min_chars,
                    force_split_symbols=list(force_split_symbols or []),
                    no_split_around=list(no_split_around or []),
                    merge_short_tail=merge_short_tail,
                    short_tail_threshold=short_tail_threshold,
                    strip_thinking_tags=remove_thinking,
                )
                segments = list(best_aligned_entry.segments)
                segments = self._prepend_aligned_parts(
                    segments,
                    head,
                    pooled_settings,
                )
                segments = self._append_aligned_parts(
                    segments,
                    tail,
                    pooled_settings,
                )
                # 同 _pop 前缀/对齐分支：补切预算「至少保留 1 段」可能
                # 让总段数超出 max_segments，强制合并兜底保证段数达标。
                if max_segments > 0 and len(segments) > max_segments:
                    segments = stabilize_segment_lengths(
                        segments,
                        max_segments=max_segments,
                        max_chars_per_segment=max_chars_per_segment,
                        pause_min_chars=ellipsis_pause_min_chars,
                        remove_thinking=remove_thinking,
                    )
                return segments

        # 3. 终极自愈兜底：本地纯逻辑高精切分
        if len(outbound_text) >= min_length and not is_action_only_text(outbound_text):
            # 直接复用 segmentation.py 中封装的高精度切分函数
            local_segs = local_fallback_split(
                outbound_text,
                max_segments,
                max_chars_per_segment,
                pause_min_chars=ellipsis_pause_min_chars,
                force_split_symbols=list(force_split_symbols or []),
                no_split_around=list(no_split_around or []),
                merge_short_tail=merge_short_tail,
                short_tail_threshold=short_tail_threshold,
                remove_thinking=remove_thinking,
            )
            if local_segs and len(local_segs) > 1:
                logger.info("智能分段精准哈希/拼合未中，已自动降级启动本地高精切分兜底")
                return local_segs

        return None

    def _prune_expired_prepared_segments(self) -> None:
        """清理缓存池中生命周期已结束的预存分段条目，防止内存溢出。"""
        if not self._prepared_segments:
            return
        now = time.monotonic()
        expired_keys = [
            key
            for key, entry in self._prepared_segments.items()
            if entry.expires_at <= now
        ]
        for key in expired_keys:
            self._prepared_segments.pop(key, None)
