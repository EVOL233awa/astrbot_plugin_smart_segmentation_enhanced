"""补发引擎：分段队列登记、后台逐条补发与会话串行锁。

从 main.py 拆出（行为等价）。实例状态 ``_pending_follow_ups``、
``_running_follow_ups``、``_follow_up_tasks``、``_active_follow_up_tasks``、
``_session_locks``、``_lock_reaper_task`` 与 ``context`` 由
main.SmartSegmentationPlugin.__init__ 初始化，本模块仅作类型声明。
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain
from astrbot.api.star import Context

from ..segmentation import calculate_send_delay
from . import (
    _FOLLOW_UP_SEND_TIMEOUT_SECONDS,
    _PENDING_FOLLOW_UP_TTL_SECONDS,
    _PENDING_LOCK_STALE_SECONDS,
    _PENDING_REAPER_INTERVAL_SECONDS,
)
from .settings import SegmentationSettings

# 首段由宿主在 on_decorating_result 全部返回后才发出，耗时不受插件控制；
# 登记时只写「首段永远不发」的兜底硬上限。60s 补发 TTL 在
# after_message_sent 取走队列时即终结，不覆盖首段发送本身。
_PENDING_FOLLOW_UP_HARD_TTL_SECONDS = _PENDING_FOLLOW_UP_TTL_SECONDS * 5


@dataclass(slots=True)
class PendingFollowUp:
    session: str
    segments: list[str]
    delay_base: float
    delay_per_char: float
    delay_max: float
    expires_at: float
    pending_id: str = ""
    min_send_delay: float = 1.0
    registered_at: float = 0.0
    lock: asyncio.Lock | None = None
    # 延迟策略与 smart 参数在注册时快照：补发是后台任务，
    # 不受中途配置变更影响；previous_segment 是已发送的上一段，
    # smart 模式按其结尾符号修正与下一段之间的间隔。
    delay_strategy: str = "linear"
    previous_segment: str | None = None
    jitter_max_seconds: float = 0.1
    smart_increase_symbols: list[str] = field(default_factory=list)
    smart_increase_seconds: float = 0.25
    smart_decrease_symbols: list[str] = field(default_factory=list)
    smart_decrease_seconds: float = 0.25
    # 同会话来了新消息：剩余分段改按 fast_forward_delay_seconds 尽快发完，
    # 释放会话锁给新回复；内容不丢弃，只压缩间隔。
    fast_forward: bool = False
    fast_forward_delay_seconds: float = 0.25
    # interrupt 模式的历史回写：原始清洗文本 + 实际确认发送的分段。
    # 打断时只把已发送部分写回会话历史，未发送的尾巴不进入下一轮上下文。
    original_text: str = ""
    sent_segments: list[str] = field(default_factory=list)
    trim_history_on_interrupt: bool = False


class FollowUpMixin:
    """补发引擎与会话锁管理：由 main.SmartSegmentationPlugin 组合使用。"""

    # 以下实例属性由 main.__init__ 统一初始化，此处仅作类型声明。
    context: Context
    _pending_follow_ups: dict[str, PendingFollowUp]
    _running_follow_ups: dict[str, PendingFollowUp]
    _follow_up_tasks: dict[str, asyncio.Task[Any]]
    _active_follow_up_tasks: set[asyncio.Task[Any]]
    _session_locks: dict[str, asyncio.Lock]
    _session_latest_seq: dict[str, int]
    _last_prepared: dict[str, tuple[float, dict[str, Any]]]
    _lock_reaper_task: asyncio.Task[Any] | None

    def _ensure_lock_reaper(self) -> None:
        """Ensure expired pending locks are released even without after_message_sent."""
        if self._lock_reaper_task is None or self._lock_reaper_task.done():
            self._lock_reaper_task = asyncio.create_task(self._run_lock_reaper())

    async def _run_lock_reaper(self) -> None:
        try:
            while True:
                await asyncio.sleep(_PENDING_REAPER_INTERVAL_SECONDS)
                self._prune_expired_pending_follow_ups()
                self._prune_idle_session_state()
                self._prune_expired_prepared_slots()
        except asyncio.CancelledError:
            raise

    def _session_has_active_follow_up(self, session: str) -> bool:
        """该会话是否仍有排队或在途的补发任务。"""
        return any(
            pending.session == session
            for pending in self._pending_follow_ups.values()
        ) or any(
            pending.session == session
            for pending in self._running_follow_ups.values()
        )

    def _forget_idle_session_state(self, session: str) -> None:
        """清理没有排队/在途补发、且锁空闲的会话记录，避免字典无界增长。"""
        if self._session_has_active_follow_up(session):
            return
        lock = self._session_locks.get(session)
        if lock is not None:
            if lock.locked() or getattr(lock, "_waiters", None):
                return
            self._session_locks.pop(session, None)
        self._session_latest_seq.pop(session, None)

    def _prune_idle_session_state(self) -> None:
        """周期清理空闲会话的锁与入站序号记录。"""
        sessions = set(self._session_locks) | set(self._session_latest_seq)
        for session in sessions:
            self._forget_idle_session_state(session)

    async def _send_follow_up_with_retry(
        self,
        session: str,
        segment: str,
        attempts: int = 2,
    ) -> bool:
        for attempt in range(1, attempts + 1):
            try:
                sent = await asyncio.wait_for(
                    self.context.send_message(
                        session,
                        MessageChain([Plain(segment)]),
                    ),
                    timeout=_FOLLOW_UP_SEND_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                # 超时只代表本地放弃等待，消息可能已经送达；重试会让用户
                # 收到重复气泡，因此超时视为不确定投递，直接结束。
                logger.warning(
                    "智能分段补发超时（> %.0fs），消息可能已送达，不再重试: %s",
                    _FOLLOW_UP_SEND_TIMEOUT_SECONDS,
                    session,
                )
                return False
            except Exception as exc:
                logger.warning("智能分段补发第 %s 次异常: %s", attempt, exc)
                sent = False
            if sent:
                return True
            if attempt < attempts:
                await asyncio.sleep(min(0.5 * attempt, 2.0))
        return False

    def _register_pending_follow_up(
        self,
        *,
        session: str,
        segments: list[str],
        settings: SegmentationSettings,
        first_segment: str | None = None,
        fast_forward: bool = False,
        original_text: str = "",
    ) -> str:
        """登记当前会话中等待后台补发的所有后续分段消息。

        fast_forward 为真表示登记时已有更新消息到达：剩余分段立即
        按快速间隔发完，避免新回复等待旧队列。
        """
        self._prune_expired_pending_follow_ups()
        pending_id = uuid4().hex
        self._pending_follow_ups[pending_id] = PendingFollowUp(
            session=session,
            segments=list(segments),
            delay_base=settings.delay_base,
            delay_per_char=settings.delay_per_char,
            delay_max=settings.delay_max,
            expires_at=time.monotonic() + _PENDING_FOLLOW_UP_HARD_TTL_SECONDS,
            pending_id=pending_id,
            min_send_delay=settings.min_send_delay,
            registered_at=time.monotonic(),
            delay_strategy=settings.delay_strategy,
            # 首条补发的「上一段」就是已经发送出去的首段。
            previous_segment=first_segment,
            smart_increase_symbols=list(settings.smart_increase_symbols),
            smart_increase_seconds=settings.smart_increase_seconds,
            jitter_max_seconds=settings.jitter_max_seconds,
            smart_decrease_symbols=list(settings.smart_decrease_symbols),
            smart_decrease_seconds=settings.smart_decrease_seconds,
            fast_forward=fast_forward,
            fast_forward_delay_seconds=settings.fast_forward_delay,
            original_text=original_text,
            trim_history_on_interrupt=(
                settings.follow_up_mode == "interrupt"
                and settings.discard_unsent_on_interrupt
            ),
        )
        return pending_id

    def _pop_pending_follow_up(self, pending_id: str) -> PendingFollowUp | None:
        """检索并提取处于挂起状态下的延迟补发上下文。"""
        # 先取出目标再清理过期条目：首段发送耗时可能超过 TTL，
        # 已由 after_message_sent 消费的队列不能被当作排队超时丢弃。
        pending = self._pending_follow_ups.pop(pending_id, None)
        self._prune_expired_pending_follow_ups()
        return pending

    def _fast_forward_follow_ups(self, session: str) -> int:
        """同会话新消息到来时，把仍在排队的旧补发改为快速发送。

        只压缩发送间隔，不丢弃、不重排任何分段：用户追问后不必等上一条
        回复的剩余尾巴按原节奏发完才看到新回复。返回受影响的队列数。
        """
        affected = 0
        candidates = list(self._pending_follow_ups.values()) + list(
            self._running_follow_ups.values()
        )
        for pending in candidates:
            if (
                pending.session == session
                and pending.segments
                and not pending.fast_forward
            ):
                pending.fast_forward = True
                affected += 1
        if affected:
            logger.info(
                "同会话收到新消息，%s 条补发队列转为快速发送: %s",
                affected,
                session,
            )
        return affected

    def _start_follow_up_task(self, pending: PendingFollowUp) -> None:
        """登记运行状态与任务句柄后再启动后台补发，避免取消时找不到任务。"""
        running_key = pending.pending_id
        self._running_follow_ups[running_key] = pending
        task = asyncio.create_task(self._run_follow_up_segments(pending))
        self._follow_up_tasks[running_key] = task
        self._track_follow_up_task(task)

        def _forget_task(_task: asyncio.Task[Any]) -> None:
            self._follow_up_tasks.pop(running_key, None)

        task.add_done_callback(_forget_task)

    async def _interrupt_follow_ups_for_session(self, session: str) -> int:
        """interrupt 模式：取消该会话旧补发，并按已发送内容裁剪历史。

        新消息即将进入 LLM 前调用；此时旧回复可能仍在补发，也可能还停在
        pending 表。两种状态都清掉，只保留平台确认发送成功的分段。
        """
        targets: dict[str, PendingFollowUp] = {}
        for key, pending in self._pending_follow_ups.items():
            if pending.session == session:
                targets[key] = pending
        for key, pending in self._running_follow_ups.items():
            if pending.session == session:
                targets[key] = pending
        if not targets:
            return 0

        for key, pending in targets.items():
            self._pending_follow_ups.pop(key, None)
            self._running_follow_ups.pop(key, None)
            task = self._follow_up_tasks.pop(key, None)
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._release_pending_lock(pending)
            if pending.trim_history_on_interrupt:
                await self._trim_latest_assistant_history(pending)

        logger.info(
            "同会话新消息打断旧补发，丢弃 %s 条未完成队列: %s",
            len(targets),
            session,
        )
        return len(targets)

    @staticmethod
    def _history_entry_text(entry: Any) -> str:
        """从会话历史条目里取出纯文本，兼容字符串与分段列表两种格式。"""
        if not isinstance(entry, dict):
            return ""
        content = entry.get("content")
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        texts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    texts.append(text)
        return "".join(texts)

    @staticmethod
    def _sent_prefix_from_original(original_text: str, sent_segments: list[str]) -> str:
        """按实际发送的分段截取原始文本前缀，保留分段间的原有字符。"""
        if not original_text or not sent_segments:
            return ""
        position = 0
        for segment in sent_segments:
            index = original_text.find(segment, position)
            if index < 0:
                return "".join(sent_segments)
            position = index + len(segment)
        return original_text[:position]

    async def _trim_latest_assistant_history(self, pending: PendingFollowUp) -> bool:
        """把本轮 assistant 历史裁剪为实际已发送的文本前缀。

        上一轮完整回复已由宿主在发送后写入会话历史；新消息触发 interrupt
        时，只允许已确认发送的分段进入下一轮上下文。找不到对应历史条目时
        短暂重试，避免与宿主的历史落库时序擦肩而过。
        """
        if not pending.sent_segments:
            return False
        prefix = self._sent_prefix_from_original(
            pending.original_text,
            pending.sent_segments,
        )
        if not prefix:
            return False
        if pending.original_text and prefix == pending.original_text:
            return True

        conversation_manager = getattr(self.context, "conversation_manager", None)
        if conversation_manager is None:
            logger.debug("会话管理器不可用，跳过补发历史裁剪: %s", pending.session)
            return False

        deadline = time.monotonic() + 0.5
        while True:
            try:
                conversation_id = await conversation_manager.get_curr_conversation_id(
                    pending.session
                )
                if not conversation_id:
                    return False
                conversation = await conversation_manager.get_conversation(
                    pending.session,
                    conversation_id,
                )
                if conversation is None:
                    return False
                raw_history = getattr(conversation, "history", "[]")
                history = (
                    json.loads(raw_history or "[]")
                    if isinstance(raw_history, str)
                    else list(raw_history)
                    if isinstance(raw_history, list)
                    else []
                )
                for entry in reversed(history):
                    if not isinstance(entry, dict):
                        continue
                    if str(entry.get("role") or "") != "assistant":
                        continue
                    if entry.get("tool_calls"):
                        continue
                    text = self._history_entry_text(entry)
                    if pending.sent_segments[0] not in text:
                        continue
                    entry["content"] = [{"type": "text", "text": prefix}]
                    await conversation_manager.update_conversation(
                        pending.session,
                        conversation_id,
                        history=history,
                    )
                    logger.info(
                        "智能分段已按已发送内容裁剪会话历史: %s（保留 %s 段）",
                        pending.session,
                        len(pending.sent_segments),
                    )
                    return True
            except Exception as exc:
                logger.warning("智能分段裁剪会话历史失败: %s", exc)
                return False

            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.05)

        logger.warning(
            "智能分段未找到可裁剪的会话历史，保留完整原文: %s",
            pending.session,
        )
        return False

    def _release_pending_lock(self, pending: PendingFollowUp) -> None:
        """释放 pending 持有的会话串行锁，避免补发任务异常后锁泄漏。"""
        if pending.lock is not None and pending.lock.locked():
            pending.lock.release()
        pending.lock = None

    def _prune_expired_pending_follow_ups(self) -> None:
        """扫描并清理所有因超时失效的延迟补发上下文缓存。"""
        if not self._pending_follow_ups:
            return
        now = time.monotonic()
        expired_keys = [
            key for key, entry in self._pending_follow_ups.items() if entry.expires_at <= now
        ]
        for key in expired_keys:
            entry = self._pending_follow_ups.pop(key, None)
            if entry is not None:
                if entry.segments:
                    logger.warning(
                        "智能分段补发队列等待超过 %.0fs，丢弃 %s 条未发送分段: %s",
                        _PENDING_FOLLOW_UP_HARD_TTL_SECONDS,
                        len(entry.segments),
                        entry.session,
                    )
                self._release_pending_lock(entry)
        self._release_stale_pending_locks(now)

    def _release_stale_pending_locks(self, now: float) -> None:
        """首段迟迟没发出时让出会话锁，队列保留到硬 TTL。

        未消费的 pending 从登记起就占着会话锁；宿主跳过 after_message_sent
        或首段发送卡住时，同会话后续回复要等满整个硬 TTL（300s）。锁只保护
        「同一会话的补发不交叉」，首段没发出的队列实际不会发送，先让锁出来；
        队列仍等 after_message_sent 消费，A2-1 的 61–300s 场景不会丢分段。
        """
        for entry in self._pending_follow_ups.values():
            if entry.lock is None or entry.registered_at <= 0:
                continue
            age = now - entry.registered_at
            if age < _PENDING_LOCK_STALE_SECONDS:
                continue
            logger.warning(
                "智能分段首段 %.0fs 未确认发出（发送失败或宿主未触发钩子），"
                "%s 条补发仍挂起并已让出会话锁: %s",
                age,
                len(entry.segments),
                entry.session,
            )
            self._release_pending_lock(entry)

    def _track_follow_up_task(self, task: asyncio.Task[Any]) -> None:
        """追踪正在后台运行的异步补发任务，并在其完成后清理任务句柄。"""
        self._active_follow_up_tasks.add(task)
        task.add_done_callback(self._active_follow_up_tasks.discard)

    async def _drain_tasks(self) -> None:
        """强制等待或取消所有正在进行的后台补发异步任务，防止插件卸载时出现孤儿任务。"""
        tasks = [task for task in list(self._active_follow_up_tasks) if not task.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_follow_up_segments(self, pending: PendingFollowUp) -> None:
        """后台异步主循环，按照时间延迟算法逐条补发余下的消息分段。"""
        running_key = pending.pending_id or f"direct:{id(pending)}"
        self._running_follow_ups[running_key] = pending
        try:
            # smart 延迟的符号修正看「上一段结尾」：首条补发的上一段是
            # 已发送的首段，后续补发的上一段是循环中的前一条。
            previous_segment = pending.previous_segment
            for segment in pending.segments:
                delay = calculate_send_delay(
                    segment,
                    pending.delay_base,
                    pending.delay_per_char,
                    pending.delay_max,
                    strategy=pending.delay_strategy,
                    min_delay_seconds=pending.min_send_delay,
                    previous_segment=previous_segment,
                    smart_increase_symbols=pending.smart_increase_symbols,
                    smart_increase_seconds=pending.smart_increase_seconds,
                    jitter_max_seconds=pending.jitter_max_seconds,
                    smart_decrease_symbols=pending.smart_decrease_symbols,
                    smart_decrease_seconds=pending.smart_decrease_seconds,
                )
                if delay > 0:
                    if pending.fast_forward:
                        delay = min(delay, pending.fast_forward_delay_seconds)
                    await asyncio.sleep(delay)

                sent = await self._send_follow_up_with_retry(
                    pending.session,
                    segment,
                )
                previous_segment = segment
                if sent:
                    pending.sent_segments.append(segment)
                else:
                    logger.error("智能分段补发最终失败，会话: %s", pending.session)
        except asyncio.CancelledError:
            logger.warning("智能分段后台补发任务被取消，会话: %s", pending.session)
            raise
        except Exception as exc:
            logger.error("智能分段后台补发任务异常: %s", exc, exc_info=True)
        finally:
            self._running_follow_ups.pop(running_key, None)
            self._release_pending_lock(pending)
