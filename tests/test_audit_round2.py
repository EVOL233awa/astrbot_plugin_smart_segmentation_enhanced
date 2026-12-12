"""第二轮审计（D-02、D-03、D-07、D-08、D-10、D-12、D-13、D-15~D-19、D-24）回归用例。"""

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.conftest import (  # noqa: E402
    FakeContext,
    FakeEvent,
    FakeLLMResponse,
    FakeResult,
    Plain,
)

from astrbot_plugin_smart_segmentation_enhanced.main import (  # noqa: E402
    _HOST_SENT_PLAIN_TEXTS_EXTRA_KEY,
    SmartSegmentationPlugin,
)
from astrbot_plugin_smart_segmentation_enhanced.segmentation import (  # noqa: E402
    build_anchor_masking,
    clean_heavy_markdown,
    clean_light_markdown,
    has_protected_block,
    is_markdown_document,
    is_non_natural_language,
    local_fallback_split,
    strip_thinking_content,
)
from astrbot_plugin_smart_segmentation_enhanced.segmentation.boundary import (
    _ends_with_paragraph_break as boundary_ends_with_paragraph_break,
)
from astrbot_plugin_smart_segmentation_enhanced.segmentation.packing import (  # noqa: E402
    _ends_with_paragraph_break,
    _hard_split_overlong,
    merge_short_tail_segment,
)


def _collect_plugin_segments(
    prepared: str,
    outbound: str,
) -> list[str]:
    async def run() -> list[str]:
        plugin = SmartSegmentationPlugin(FakeContext(), {"enabled": True})
        event = FakeEvent("s", FakeResult(prepared))
        await plugin.on_llm_response(event, FakeLLMResponse(prepared))
        event.result.chain = [Plain(outbound)]
        await plugin.on_decorating_result(event)
        first = event.result.chain[0].text
        pending_id = event.extra.get("smart_segmentation_pending_id")
        pending = plugin._pending_follow_ups.get(pending_id)
        follow_ups = list(pending.segments) if pending else []
        await plugin.terminate()
        return [first, *follow_ups]

    return asyncio.run(run())


class TestHostDedupeGuard(unittest.TestCase):
    """D-02：宿主已通过 send_message_to_user 发过全文时不再改写 chain。"""

    TEXT = "第一句话内容比较长。第二句话内容也比较长。第三句话结束。"

    def test_already_sent_text_is_left_untouched(self):
        async def run() -> FakeEvent:
            plugin = SmartSegmentationPlugin(FakeContext(), {"enabled": True})
            event = FakeEvent("s", FakeResult(self.TEXT))
            event.set_extra(_HOST_SENT_PLAIN_TEXTS_EXTRA_KEY, [self.TEXT])
            await plugin.on_llm_response(event, FakeLLMResponse(self.TEXT))
            await plugin.on_decorating_result(event)
            await plugin.terminate()
            return event

        event = asyncio.run(run())
        self.assertEqual(event.result.chain[0].text, self.TEXT)
        self.assertNotIn("smart_segmentation_pending_id", event.extra)


class TestSessionStatePruning(unittest.TestCase):
    """D-03：短回复不再为每个会话留下锁与入站序号。"""

    def test_short_replies_leave_no_session_state(self):
        async def run() -> tuple[int, int]:
            plugin = SmartSegmentationPlugin(FakeContext(), {"enabled": True})
            for index in range(200):
                event = FakeEvent(f"aiocqhttp:FriendMessage:{index}", FakeResult("好的"))
                await plugin.on_llm_response(event, FakeLLMResponse("好的"))
                await plugin.on_decorating_result(event)
            counts = len(plugin._session_locks), len(plugin._session_latest_seq)
            await plugin.terminate()
            return counts

        self.assertEqual(asyncio.run(run()), (0, 0))


class TestPreparedCacheContentFidelity(unittest.TestCase):
    """D-07/D-08：签名相同但正文内部新增字符不得从发送内容中消失。"""

    def test_interior_emoji_preserved(self):
        prepared = "今天天气很好，我们去公园散步吧。路上看到很多花。"
        outbound = "今天天气很好，我们😊去公园散步吧。路上看到很多花。"
        joined = "".join(_collect_plugin_segments(prepared, outbound))
        self.assertIn("😊", joined)

    def test_leading_emoji_with_tail_text_preserved(self):
        prepared = "（点头）好的，我知道了。"
        outbound = "😊（点头）好的，我知道了。！补充说明。"
        joined = "".join(_collect_plugin_segments(prepared, outbound))
        self.assertIn("😊", joined)


class TestAnchorLineSeparator(unittest.TestCase):
    """D-10：受保护块内含 U+2028 时锚点仍能正确定位。"""

    def test_u2028_block_still_anchorable(self):
        text = "说明：\u2028```\u2028x\u2028```\u2028完。"
        masking = build_anchor_masking(text)
        self.assertIsNotNone(masking)
        assert masking is not None
        self.assertIn("ZZSEG", masking.masked_text)


class TestThinkingInsideFence(unittest.TestCase):
    """D-12：thinking 块内含代码围栏时整段删除，不泄漏推理正文。"""

    TEXT = (
        "<thinking>\n先算一下：\n```python\nprint(1 + 1)\n```\n"
        "然后再回答用户。\n</thinking>\n答案是 2。"
    )

    def test_thinking_with_fence_removed(self):
        self.assertEqual(strip_thinking_content(self.TEXT), "答案是 2。")

    def test_local_split_has_no_thinking(self):
        segments = local_fallback_split(self.TEXT, 12, 180)
        self.assertFalse(any("<thinking>" in segment for segment in segments))


class TestEnglishProseGuard(unittest.TestCase):
    """D-13：英文自然语句不因引号/冒号密度被判为非自然语言。"""

    TEXT = '**Note**: use "fast", "slow", "auto" modes.'

    def test_not_non_natural(self):
        self.assertFalse(is_non_natural_language(self.TEXT))

    def test_light_cleaning_applies(self):
        self.assertEqual(
            clean_light_markdown(self.TEXT),
            'Note: use "fast", "slow", "auto" modes.',
        )


class TestDoubleStarGuard(unittest.TestCase):
    """D-15：词内双星号是幂运算/符号，不按加粗删除。"""

    def test_exponent_preserved(self):
        for text in ("2**3**4", "a**2 + b**2 = c**2", "内存 2**10 + 2**20 字节"):
            self.assertEqual(clean_light_markdown(text), text)
            self.assertEqual(clean_heavy_markdown(text), text)

    def test_real_bold_still_cleaned(self):
        self.assertEqual(clean_light_markdown("**Note** 内容"), "Note 内容")


class TestKaomojiQuoteGuard(unittest.TestCase):
    """D-16：>ω<、>3<、>///< 不是 Markdown 引用。"""

    def test_heavy_cleaning_keeps_kaomoji(self):
        for text in (">ω< 好耶", ">3< 亲亲", ">///< 害羞", ">_< 今天"):
            self.assertEqual(clean_heavy_markdown(text), text)

    def test_kaomoji_lines_not_markdown_document(self):
        reply = (
            ">ω< 今天的会议记录已经整理好了，附件里有完整的待办清单。\n"
            ">3< 另外提醒一下，明天上午十点需要提交周报给组长。\n"
            ">///< 还有一件事，服务器迁移的窗口改到了周五晚上。"
        )
        self.assertFalse(is_markdown_document(reply))
        self.assertFalse(has_protected_block(reply))
        self.assertEqual(len(local_fallback_split(reply, 3, 60)), 3)


class TestRepackCapacity(unittest.TestCase):
    """D-17：容量可行时重排结果必须满足单条长度上限。"""

    @staticmethod
    def _sentence(length: int) -> str:
        base = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu"
        words: list[str] = []
        while len(" ".join(words)) < length - 1:
            words.extend(base.split())
        body = " ".join(words)[: length - 1].rstrip()
        if body[-1] in " ,;:":
            body = body[:-1]
        return body + "."

    def test_repack_meets_cap_when_feasible(self):
        text = " ".join(self._sentence(110) for _ in range(4))
        segments = local_fallback_split(text, 3, 180)
        self.assertLessEqual(len(segments), 3)
        self.assertTrue(all(len(segment) <= 180 for segment in segments))


class TestCrlfParagraphBreak(unittest.TestCase):
    """D-18：CRLF 空行与 LF 空行等价，都是段落边界。"""

    def test_crlf_paragraph_break_detected(self):
        self.assertTrue(_ends_with_paragraph_break("第一段。\r\n\r\n"))

    def test_boundary_copy_detects_crlf_paragraph_break(self):
        """boundary 自己那份判定同样要认 CRLF 空行（packing 从这里导入）。"""
        self.assertTrue(boundary_ends_with_paragraph_break("第一段。\r\n\r\n"))
        self.assertTrue(boundary_ends_with_paragraph_break("第一段。\n\r\n"))
        self.assertFalse(boundary_ends_with_paragraph_break("第一段。\r\n"))

    def test_short_tail_not_merged_across_crlf_paragraph(self):
        self.assertEqual(
            merge_short_tail_segment(["第一段。\r\n\r\n", "好。"], 0, 2),
            ["第一段。\r\n\r\n", "好。"],
        )


class TestIndentedCodeBlock(unittest.TestCase):
    """D-19：四空格缩进代码块作为受保护块整体保留。"""

    TEXT = (
        "实现如下：\n\n"
        "    def add(a, b):\n"
        "        return a + b\n\n"
        "调用 add(1, 2) 即可。"
    )

    def test_indented_code_detected(self):
        self.assertTrue(has_protected_block(self.TEXT))

    def test_code_lines_kept_together(self):
        segments = local_fallback_split(self.TEXT, 0, 40)
        code_segments = [seg for seg in segments if "def add" in seg]
        self.assertEqual(len(code_segments), 1)
        self.assertIn("    def add(a, b):", code_segments[0])
        self.assertIn("        return a + b", code_segments[0])


class TestInlineAtomHardSplit(unittest.TestCase):
    """D-24：物理硬切不得拆开链接、行内代码与裸 URL。"""

    def test_long_url_kept_whole(self):
        url = "https://example.com/download?token=" + "a" * 50
        self.assertEqual(local_fallback_split(url, 0, 40), [url])

    def test_long_inline_code_kept_whole(self):
        code = "`" + "x" * 60 + "`"
        self.assertEqual(local_fallback_split(code, 0, 40), [code])

    def test_long_markdown_link_kept_whole(self):
        link = "[文档](https://example.com/" + "b" * 50 + ")"
        self.assertEqual(local_fallback_split(link, 0, 40), [link])

    def test_empty_segment_yields_no_parts(self):
        """空段不产生 [''] 这样的空分段（上限为 0 时仍原样返回）。"""
        self.assertEqual(_hard_split_overlong("", 40), [])
        self.assertEqual(_hard_split_overlong("", 0), [""])


if __name__ == "__main__":
    unittest.main()
