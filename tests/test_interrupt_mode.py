# tests/test_interrupt_mode.py
"""D-04/D-05/D-06：打断模式、运行表隔离与已发送历史回写。"""
import asyncio
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.conftest import (  # noqa: I001
    FakeContext,
    FakeEvent,
    FakeLLMResponse,
    FakeResult,
)

from astrbot_plugin_smart_segmentation_enhanced.main import (
    PendingFollowUp,
    SmartSegmentationPlugin,
)


class FakeConversation:
    def __init__(self, history: list[dict]):
        self.history = json.dumps(history, ensure_ascii=False)


class FakeConversationManager:
    def __init__(self, history: list[dict]):
        self.conversation = FakeConversation(history)
        self.updates: list[list[dict]] = []

    async def get_curr_conversation_id(self, umo: str) -> str:
        return "c1"

    async def get_conversation(self, umo: str, conversation_id: str):
        return self.conversation

    async def update_conversation(self, umo: str, conversation_id: str, **kwargs):
        history = kwargs["history"]
        self.updates.append(history)
        self.conversation.history = json.dumps(history, ensure_ascii=False)


class ConversationContext(FakeContext):
    def __init__(self, history: list[dict]):
        super().__init__()
        self.conversation_manager = FakeConversationManager(history)


def _history() -> list[dict]:
    return [
        {"role": "user", "content": [{"type": "text", "text": "问题"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "第一段。第二段。第三段。"}]},
    ]


def _pending(**overrides) -> PendingFollowUp:
    values = {
        "session": "s",
        "segments": ["第二段。", "第三段。"],
        "delay_base": 5.0,
        "delay_per_char": 0.0,
        "delay_max": 5.0,
        "expires_at": 999999999.0,
        "pending_id": "p1",
        "original_text": "第一段。第二段。第三段。",
        "sent_segments": ["第一段。"],
        "trim_history_on_interrupt": True,
    }
    values.update(overrides)
    return PendingFollowUp(**values)


class TestSentPrefix(unittest.TestCase):
    def test_prefix_preserves_original_text_between_segments(self):
        self.assertEqual(
            SmartSegmentationPlugin._sent_prefix_from_original(
                "第一段。 第二段。\n第三段。",
                ["第一段。", "第二段。"],
            ),
            "第一段。 第二段。",
        )

    def test_prefix_falls_back_to_join_when_segment_not_found(self):
        self.assertEqual(
            SmartSegmentationPlugin._sent_prefix_from_original(
                "原文",
                ["找不到的段。"],
            ),
            "找不到的段。",
        )


class TestHistoryTrim(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_trim_keeps_only_sent_segments(self):
        context = ConversationContext(_history())
        plugin = SmartSegmentationPlugin(context, {"enabled": True})
        pending = _pending()

        trimmed = await plugin._trim_latest_assistant_history(pending)

        self.assertTrue(trimmed)
        history = json.loads(context.conversation_manager.conversation.history)
        self.assertEqual(history[0]["content"][0]["text"], "问题")
        self.assertEqual(history[1]["content"][0]["text"], "第一段。")
        self.assertEqual(len(context.conversation_manager.updates), 1)

    async def test_no_sent_segments_does_not_touch_history(self):
        context = ConversationContext(_history())
        plugin = SmartSegmentationPlugin(context, {"enabled": True})
        pending = _pending(sent_segments=[])

        trimmed = await plugin._trim_latest_assistant_history(pending)

        self.assertFalse(trimmed)
        self.assertEqual(context.conversation_manager.updates, [])

    async def test_all_segments_sent_is_noop(self):
        context = ConversationContext(_history())
        plugin = SmartSegmentationPlugin(context, {"enabled": True})
        pending = _pending(sent_segments=["第一段。", "第二段。", "第三段。"])

        trimmed = await plugin._trim_latest_assistant_history(pending)

        self.assertTrue(trimmed)
        self.assertEqual(context.conversation_manager.updates, [])


class TestInterruptFlow(unittest.IsolatedAsyncioTestCase):
    async def test_full_pipeline_trims_history_to_sent_prefix(self):
        text = (
            "第一段内容足够长，不能因为目标长度被合并成一条消息。"
            "第二段内容也足够长，用来验证补发流程。"
            "第三段继续补充内容，确保本地切分产生多条消息。"
        )
        context = ConversationContext(
            [
                {"role": "user", "content": [{"type": "text", "text": "问题"}]},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": text}],
                },
            ]
        )
        plugin = SmartSegmentationPlugin(
            context,
            {
                "enabled": True,
                "follow_up_mode": "interrupt",
                "delay_base": 5.0,
                "delay_per_char": 0.0,
                "delay_max": 5.0,
            },
        )
        event = FakeEvent("s", FakeResult(text))
        response = FakeLLMResponse(text)

        await plugin.on_llm_response(event, response)
        await plugin.on_decorating_result(event)
        first_segment = event.result.chain[0].text
        await plugin.after_message_sent(event)
        await asyncio.sleep(0)

        await plugin.on_waiting_llm_request(FakeEvent("s", FakeResult("新消息")))

        history = json.loads(context.conversation_manager.conversation.history)
        self.assertEqual(history[1]["content"][0]["text"], first_segment)
        self.assertLess(len(history[1]["content"][0]["text"]), len(text))

    async def test_interrupt_cancels_running_task_and_trims_history(self):
        context = ConversationContext(_history())
        plugin = SmartSegmentationPlugin(
            context,
            {"enabled": True, "follow_up_mode": "interrupt"},
        )
        pending = _pending()
        plugin._start_follow_up_task(pending)
        await asyncio.sleep(0)

        interrupted = await plugin._interrupt_follow_ups_for_session("s")

        self.assertEqual(interrupted, 1)
        self.assertEqual(plugin.context.sent, [])
        self.assertEqual(plugin._running_follow_ups, {})
        self.assertEqual(plugin._follow_up_tasks, {})
        history = json.loads(context.conversation_manager.conversation.history)
        self.assertEqual(history[1]["content"][0]["text"], "第一段。")

    async def test_interrupt_drops_pending_without_start(self):
        context = ConversationContext(_history())
        plugin = SmartSegmentationPlugin(
            context,
            {"enabled": True, "follow_up_mode": "interrupt"},
        )
        pending = _pending(pending_id="p2", sent_segments=[])
        plugin._pending_follow_ups["p2"] = pending

        interrupted = await plugin._interrupt_follow_ups_for_session("s")

        self.assertEqual(interrupted, 1)
        self.assertEqual(plugin._pending_follow_ups, {})
        self.assertEqual(context.conversation_manager.updates, [])

    async def test_on_waiting_hook_interrupts_only_in_interrupt_mode(self):
        serial_context = ConversationContext(_history())
        serial = SmartSegmentationPlugin(
            serial_context,
            {"enabled": True, "follow_up_mode": "serial"},
        )
        serial_pending = _pending(pending_id="serial")
        serial._pending_follow_ups["serial"] = serial_pending
        await serial.on_waiting_llm_request(FakeEvent("s", FakeResult("新消息")))
        self.assertIn("serial", serial._pending_follow_ups)

        interrupt_context = ConversationContext(_history())
        interrupt = SmartSegmentationPlugin(
            interrupt_context,
            {"enabled": True, "follow_up_mode": "interrupt"},
        )
        interrupt_pending = _pending(pending_id="interrupt")
        interrupt._pending_follow_ups["interrupt"] = interrupt_pending
        await interrupt.on_waiting_llm_request(FakeEvent("s", FakeResult("新消息")))
        self.assertNotIn("interrupt", interrupt._pending_follow_ups)

    async def test_interrupt_mode_does_not_fast_forward(self):
        plugin = SmartSegmentationPlugin(
            FakeContext(),
            {"enabled": True, "follow_up_mode": "interrupt"},
        )
        pending = _pending(pending_id="p3")
        plugin._pending_follow_ups["p3"] = pending

        text = "新一轮回复的内容足够长，用来触发预处理。"
        await plugin.on_llm_response(
            FakeEvent("s", FakeResult(text)),
            FakeLLMResponse(text),
        )

        self.assertFalse(pending.fast_forward)


class TestDiscardUnsentOnInterrupt(unittest.IsolatedAsyncioTestCase):
    """打断时是否把未发送内容从历史里裁掉；发送行为不受该开关影响。"""

    def test_defaults_match_schema(self):
        from pathlib import Path

        from astrbot_plugin_smart_segmentation_enhanced.plugin.settings import (
            SegmentationSettings,
        )

        schema_path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        entry = schema["discard_unsent_on_interrupt"]
        self.assertEqual(entry["default"], SegmentationSettings().discard_unsent_on_interrupt)
        self.assertEqual(entry["condition"], {"follow_up_mode": "interrupt"})

    def test_reads_config_value(self):
        default = SmartSegmentationPlugin(
            FakeContext(), {"enabled": True}
        )._get_settings()
        self.assertTrue(default.discard_unsent_on_interrupt)
        off = SmartSegmentationPlugin(
            FakeContext(),
            {"enabled": True, "discard_unsent_on_interrupt": False},
        )._get_settings()
        self.assertFalse(off.discard_unsent_on_interrupt)

    async def test_disabled_keeps_full_history_but_still_cancels(self):
        text = (
            "第一段内容足够长，不能因为目标长度被合并成一条消息。"
            "第二段内容也足够长，用来验证补发流程。"
            "第三段继续补充内容，确保本地切分产生多条消息。"
        )
        context = ConversationContext(
            [
                {"role": "user", "content": [{"type": "text", "text": "问题"}]},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": text}],
                },
            ]
        )
        plugin = SmartSegmentationPlugin(
            context,
            {
                "enabled": True,
                "follow_up_mode": "interrupt",
                "discard_unsent_on_interrupt": False,
                "delay_base": 5.0,
                "delay_per_char": 0.0,
                "delay_max": 5.0,
            },
        )
        event = FakeEvent("s", FakeResult(text))

        await plugin.on_llm_response(event, FakeLLMResponse(text))
        await plugin.on_decorating_result(event)
        await plugin.after_message_sent(event)
        await asyncio.sleep(0)

        await plugin.on_waiting_llm_request(FakeEvent("s", FakeResult("新消息")))

        # 发送行为不变：旧补发照样被取消
        self.assertEqual(plugin._pending_follow_ups, {})
        self.assertEqual(plugin._running_follow_ups, {})
        self.assertEqual(plugin._follow_up_tasks, {})
        # 只差历史：未发送内容仍留在上下文里
        history = json.loads(context.conversation_manager.conversation.history)
        self.assertEqual(history[1]["content"][0]["text"], text)
        self.assertEqual(context.conversation_manager.updates, [])


class TestRunningTable(unittest.IsolatedAsyncioTestCase):
    async def test_running_table_keyed_by_pending_id(self):
        plugin = SmartSegmentationPlugin(FakeContext(), {"enabled": True})
        observed: list[bool] = []

        async def fake_send(session, segment):
            observed.append(
                "p1" in plugin._running_follow_ups
                and "s" not in plugin._running_follow_ups
            )
            return True

        pending = _pending(segments=["第二段。", "第三段。"], delay_base=0.0, delay_max=0.0)
        plugin._send_follow_up_with_retry = fake_send
        await plugin._run_follow_up_segments(pending)

        self.assertEqual(observed, [True, True])

    async def test_task_registered_before_it_runs(self):
        plugin = SmartSegmentationPlugin(FakeContext(), {"enabled": True})
        seen: list[tuple[bool, bool]] = []

        async def fake_run(pending):
            seen.append(
                (
                    pending.pending_id in plugin._running_follow_ups,
                    pending.pending_id in plugin._follow_up_tasks,
                )
            )

        plugin._run_follow_up_segments = fake_run
        pending = _pending()
        plugin._start_follow_up_task(pending)
        await asyncio.sleep(0)

        self.assertEqual(seen, [(True, True)])


if __name__ == "__main__":
    unittest.main()
