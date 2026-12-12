"""预处理分段：事件直取、会话单槽兜底与本地兜底。

分段结果由 ``on_llm_response`` 绑定到当前事件，本模块在装饰阶段取回；
事件未携带预处理结果时先按会话取最近一份（宿主换事件实例或清空 extra
时救回 LLM 切点），仍然对不上才降级为本地切分。
"""
from __future__ import annotations

import time
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from . import _PREPARED_EXTRA_KEY, _PREPARED_SLOT_TTL_SECONDS
from .settings import SegmentationSettings
from ..segmentation import (
    align_prepared_in_outbound,
    is_action_only_text,
    local_fallback_split,
    normalize_content_key,
    normalize_response_text_for_key,
    reconstruct_segments_from_model_output,
    stabilize_segment_lengths,
)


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
    """预处理分段的取回与兜底：由 main.SmartSegmentationPlugin 组合使用。"""

    # 每个会话最近一份预分段：(写入时刻, {"text":..., "segments":[...]})。
    # 只在事件 extra 缺失时使用，由 main.__init__ 初始化、terminate 清空。
    _last_prepared: dict[str, tuple[float, dict[str, Any]]]

    def _prune_expired_prepared_slots(self) -> None:
        """清扫过期的会话单槽；reaper 周期调用，避免无新写入时残留。"""
        if not self._last_prepared:
            return
        now = time.monotonic()
        expired = [
            session
            for session, (stamp, _) in self._last_prepared.items()
            if now - stamp > _PREPARED_SLOT_TTL_SECONDS
        ]
        for session in expired:
            del self._last_prepared[session]

    def _store_prepared_segments(
        self,
        event: AstrMessageEvent,
        text: str,
        segments: list[str],
    ) -> None:
        """把预分段同时写进事件 extra 与会话单槽。

        单槽只作为事件 extra 丢失时的第二数据源；装饰阶段取回时仍要过一遍
        对齐校验，对不上就退回本地切分，所以陈旧内容不会进入发送链路。
        """
        payload = {"text": text, "segments": list(segments)}
        event.set_extra(_PREPARED_EXTRA_KEY, payload)
        self._prune_expired_prepared_slots()
        self._last_prepared[event.unified_msg_origin] = (time.monotonic(), payload)

    def _prepared_payload(self, event: AstrMessageEvent) -> dict[str, Any] | None:
        """取预分段原始载荷：事件 extra 优先，缺失时用会话单槽。"""
        extra = event.get_extra(_PREPARED_EXTRA_KEY, None)
        if isinstance(extra, dict):
            return extra
        entry = self._last_prepared.get(event.unified_msg_origin)
        if entry is None:
            return None
        stamp, payload = entry
        if time.monotonic() - stamp > _PREPARED_SLOT_TTL_SECONDS:
            del self._last_prepared[event.unified_msg_origin]
            return None
        logger.info("事件未携带预处理结果，已按会话取回最近一份预分段")
        return payload

    def _take_prepared_segments(
        self,
        event: AstrMessageEvent,
        outbound_text: str,
        *,
        settings: SegmentationSettings,
    ) -> list[str] | None:
        """取回预分段；与 outbound 对不上时返回 None，由调用方本地重切。"""
        extra = self._prepared_payload(event)
        if not isinstance(extra, dict):
            return None

        prepared_text = str(extra.get("text") or "")
        prepared_segments = extra.get("segments")
        if not prepared_text or not isinstance(prepared_segments, list):
            return None
        if not prepared_segments:
            return []

        if normalize_content_key("".join(prepared_segments)) != normalize_content_key(
            prepared_text
        ):
            # 载荷里的分段与预处理文本对不上（模型切点丢字等异常载荷）：
            # 复用这份切点会让用户少收到内容，整条降级本地切分。
            logger.warning("预分段与预处理文本内容不一致，本条改走本地切分")
            return None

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

    def _local_fallback_segments(
        self,
        outbound_text: str,
        settings: SegmentationSettings,
    ) -> list[str] | None:
        """事件未携带预处理结果时的兜底：本地纯逻辑切分。

        分段模型超时、异常或平台不支持补发时 ``on_llm_response`` 不写事件
        extra；此处按当前配置本地重切，只有切出多条才值得改写 chain。
        """
        if len(outbound_text) < settings.min_length:
            return None
        if is_action_only_text(outbound_text):
            return None
        segments = local_fallback_split(
            outbound_text,
            settings.max_segments,
            settings.max_chars_per_segment,
            pause_min_chars=settings.ellipsis_pause_min_chars,
            **self._split_option_kwargs(settings),
        )
        if segments and len(segments) > 1:
            logger.info("智能分段预处理结果未命中，已降级本地切分")
            return segments
        return None
