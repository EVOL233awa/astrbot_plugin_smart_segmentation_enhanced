# tests/test_boundary.py
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from segmentation import (
    local_fallback_split,
    parse_segments_from_model_output,
    stabilize_segment_lengths,
)
from segmentation.boundary import _force_split_by_symbols, _split_plain_text
from segmentation.markdown_clean import clean_markdown_by_mode


class TestSegmentationGuardAndFallback(unittest.TestCase):
    def test_split_function_and_code_comment_not_broken(self):
        """验证 split() 和代码围栏内注释不会被误切。"""
        segments = local_fallback_split("调用 split() 完成。", 0, 180)
        self.assertEqual(segments, ["调用 split() 完成。"])

        code = "代码：\n```python\n# (注释)\nprint(split())\n```\n结尾"
        code_segments = local_fallback_split(code, 0, 180)
        self.assertTrue(
            any(
                "# (注释)" in seg
                and "split()" in seg
                for seg in code_segments
            )
        )

    def test_inline_link_code_not_split(self):
        """验证行内链接与行内代码不会被括号或句号切开。"""
        segments = local_fallback_split(
            "看这个 [链接](https://example.com) 很酷。",
            0,
            180,
        )
        self.assertTrue(any("[链接](https://example.com)" in seg for seg in segments))
        self.assertEqual(
            local_fallback_split("代码：`split()` 会分割。", 0, 180),
            ["代码：`split()` 会分割。"],
        )


if __name__ == "__main__":
    unittest.main()


class TestStageFourCutGuards(unittest.TestCase):
    """阶段 4：no_split_around 候选抑制与 force_split_symbols 预切。"""

    def test_pick_priority_cut_suppresses_guarded_cut(self):
        """切点后紧跟保护词时不选该切点；无其他候选返回 None。"""
        from segmentation.boundary import _pick_priority_cut

        text = "啊。Provider 后续还有一段没有标点的内容若干"
        self.assertEqual(_pick_priority_cut(text, 5, 0, 0), 2)
        self.assertIsNone(
            _pick_priority_cut(text, 5, 0, 0, no_split_around=["Provider"])
        )

    def test_no_split_guard_allows_whitespace_and_nfkc(self):
        """切点与保护词之间允许空白；全半角归一化等价。"""
        from segmentation.boundary import _no_split_guard

        self.assertTrue(_no_split_guard("啊。 Provider 在线", 2, ["Provider"], 8))
        self.assertTrue(_no_split_guard("啊。Ｐｒｏｖｉｄｅｒ在线", 2, ["Provider"], 8))
        self.assertFalse(_no_split_guard("啊。提供方在线", 2, ["Provider"], 8))

    def test_force_split_by_symbols_keeps_symbol_in_front(self):
        """强制切分把符号留在前段末尾。"""
        self.assertEqual(
            _force_split_by_symbols("前半句|后半句", ["|"]),
            ["前半句|", "后半句"],
        )

    def test_force_split_by_symbols_nfkc_equivalence(self):
        """文本里的全角符号与配置的半角符号等价；省略号膨胀后位置正确。"""
        self.assertEqual(
            _force_split_by_symbols("前半句｜后半句", ["|"]),
            ["前半句｜", "后半句"],
        )
        self.assertEqual(
            _force_split_by_symbols("前半句……后半句", ["……"]),
            ["前半句……", "后半句"],
        )

    def test_force_split_by_symbols_overlap_and_no_hit(self):
        """重叠命中保留先收集的区间；无命中返回原文本。"""
        self.assertEqual(_force_split_by_symbols("没有符号的句子", ["|"]), ["没有符号的句子"])
        # "|" 与 "||" 同时配置：先收集的 "|" 命中逐个生效
        self.assertEqual(
            _force_split_by_symbols("a||b", ["|"]),
            ["a|", "|", "b"],
        )

    def test_local_force_split_survives_packing(self):
        """强制预切的片段各自独立打包，不被目标长度合并回去。"""
        default = local_fallback_split("前半句|后半句还有内容，继续说下去。", 8, 180)
        forced = local_fallback_split(
            "前半句|后半句还有内容，继续说下去。",
            8,
            180,
            force_split_symbols=["|"],
        )
        self.assertEqual(default, ["前半句|后半句还有内容，继续说下去。"])
        self.assertEqual(forced[0], "前半句|")
        self.assertEqual(forced[1], "后半句还有内容，继续说下去。")

    def test_local_force_split_skips_protected_block(self):
        """受保护块（代码围栏）内部的强制符号不切分。"""
        text = "代码如下：\n```\na|b\n```\n后续说明。"
        segments = local_fallback_split(text, 8, 180, force_split_symbols=["|"])
        self.assertTrue(any("a|b" in seg for seg in segments))
        self.assertFalse(any(seg.strip() == "a|" for seg in segments))


class TestWhitespaceQuotesAndActionBoundaries(unittest.TestCase):
    """P1 回归：空白/换行保留、标点簇、引号深度与动作段收尾标点。"""

    def test_ascii_sentences_keep_separator_space(self):
        segments = local_fallback_split("Hello. World. This is fine.", 12, 180)
        joined = "".join(segments)
        self.assertIn("Hello. World.", joined)
        self.assertNotIn("Hello.World", joined)

        self.assertEqual(
            local_fallback_split("A. B. C.", 12, 180),
            ["A. B. C."],
        )

    def test_newlines_between_lines_preserved(self):
        self.assertEqual(
            local_fallback_split("第一行内容\n第二行内容", 12, 180),
            ["第一行内容\n第二行内容"],
        )

    def test_paragraph_break_not_glued(self):
        segments = local_fallback_split(
            "老师，晚上好。\n\n您看起来有些疲倦。需要休息吗？", 12, 180
        )
        self.assertEqual(
            segments,
            ["老师，晚上好。", "您看起来有些疲倦。需要休息吗？"],
        )

    def test_short_sentence_after_paragraph_break_not_glued(self):
        """动作段后的短句与空行后的正文必须分成两条消息。"""
        self.assertEqual(
            local_fallback_split(
                "（把茶杯放回桌面，停了一拍）嗯。\n\n那件事，换谁来说，都说不清楚。",
                12,
                180,
            ),
            ["（把茶杯放回桌面，停了一拍）", "嗯。", "那件事，换谁来说，都说不清楚。"],
        )

    def test_force_split_absorbs_punctuation_cluster(self):
        self.assertEqual(
            local_fallback_split(
                "真的吗！！！然后呢。", 12, 180, force_split_symbols=["！"]
            ),
            ["真的吗！！！", "然后呢。"],
        )
        self.assertEqual(
            local_fallback_split(
                "等等……算了。", 12, 180, force_split_symbols=["..."]
            ),
            ["等等……", "算了。"],
        )

    def test_leading_punctuation_not_split_into_own_segment(self):
        self.assertEqual(
            local_fallback_split(
                "！！！然后呢。", 12, 180, force_split_symbols=["！"]
            ),
            ["！！！然后呢。"],
        )

    def test_quote_interior_is_not_a_cut_position(self):
        from segmentation.boundary import _tier_cut_positions

        text = "「今天天气很好。我们出发吧。」然后回家。"
        # 引号内的「。」不产生切点，只有句末「。」之后的位置可切。
        self.assertEqual(_tier_cut_positions(text, 1), [len(text)])

    def test_action_bracket_with_trailing_punctuation_stays_atomic(self):
        self.assertEqual(
            local_fallback_split("（点头）。好的，我明白了。", 12, 180),
            ["（点头）。", "好的，我明白了。"],
        )


class TestEllipsisAfterSentenceEnd(unittest.TestCase):
    """2026-09-13 用户裁定：句末标点/括号后的省略号归下一段开头，不连排。"""

    def test_sentence_end_ellipsis_moves_to_next_segment(self):
        """句号后的省略号归下一段：句号段干净结尾，省略号开下一段。"""
        segments = local_fallback_split(
            "就这样吧。……下次再说。", 12, 180
        )
        self.assertEqual(
            segments,
            ["就这样吧。", "……下次再说。"],
        )

    def test_bracket_ellipsis_moves_to_next_segment(self):
        """括号后的省略号归下一段：括号段独立，省略号开下一段。"""
        segments = local_fallback_split(
            "门锁好了。（压低声音）……我们换个地方说，这里不安全。",
            12,
            180,
        )
        self.assertEqual(
            segments,
            [
                "门锁好了。",
                "（压低声音）",
                "……我们换个地方说，这里不安全。",
            ],
        )

    def test_content_ellipsis_pause_still_standalone(self):
        """文字后的省略号停顿段语义不变（「让我再想想……」独立）。"""
        segments = local_fallback_split("让我再想想……好的。", 12, 180)
        self.assertIn("让我再想想……", segments)


class TestInlineAtomProtection(unittest.TestCase):
    """链接、数字区间、列表编号与缩写点号不产生错误切点。"""

    def test_bare_url_kept_whole(self):
        """裸链接里的 ? 与 ~ 不再被当成句末标点。"""
        self.assertEqual(
            local_fallback_split("看这里 https://example.com/a?b=1 就明白了。", 0, 180),
            ["看这里 https://example.com/a?b=1 就明白了。"],
        )
        self.assertEqual(
            local_fallback_split("主页是 https://example.com/~alice/ 可以看看。", 0, 180),
            ["主页是 https://example.com/~alice/ 可以看看。"],
        )

    def test_numeric_range_tilde_not_sentence_end(self):
        """数字区间的波浪号是范围符，不切句。"""
        self.assertEqual(
            local_fallback_split("温度 10~~20 度都算正常。", 0, 180),
            ["温度 10~~20 度都算正常。"],
        )

    def test_list_number_stays_with_its_item(self):
        """编号与它后面的条目绑定，不挂到上一条末尾。"""
        segments = local_fallback_split(
            "操作很简单：1. 先备份 2. 再升级 3. 重启。", 12, 180
        )
        self.assertFalse(any(seg.rstrip().endswith("2.") for seg in segments))
        joined = "".join(segments)
        self.assertIn("2. 再升级", joined)

    def test_english_abbreviation_period_not_split(self):
        """e.g. / p.m. 这类缩写点号不是句末。"""
        text = "Some fruits, e.g. apples, are cheap and tasty."
        self.assertEqual(local_fallback_split(text, 0, 180), [text])

    def test_unclosed_bracket_does_not_disable_splitting(self):
        """漏写一个右括号时，后续句子仍正常切分。"""
        segments = local_fallback_split(
            "会议太长(^_^ 想休息。明天再聊吧。真的。", 12, 180
        )
        self.assertGreater(len(segments), 1)

    def test_leading_pure_punct_not_standalone(self):
        """首段是纯标点时挂到下一段，不单独发一条符号。"""
        segments = local_fallback_split("！？（她笑了）我也是。", 12, 180)
        self.assertFalse(segments[0].strip() in {"！？", "！", "？"})


class TestKaomojiBeforeActionBracket(unittest.TestCase):
    """颜文字/语气符号紧贴动作括号时，动作段独立成条且顺序不变。"""

    @staticmethod
    def _assert_order_preserved(text: str, segments: list[str]) -> None:
        """分段只能切开原文，不许重排：拼接结果必须等于原文。"""
        assert_eq = "".join(segments).replace(" ", "")
        assert_eq = assert_eq.replace("\u3000", "")
        original = text.replace(" ", "").replace("\u3000", "")
        if assert_eq != original:
            raise AssertionError(
                f"分段结果与原文顺序不一致: {segments!r} vs {text!r}"
            )

    def test_emoji_kaomoji_before_action_bracket(self):
        text = "✨>_<（点头）收到啦。"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["✨>_<", "（点头）", "收到啦。"])
        self._assert_order_preserved(text, segments)

    def test_fullwidth_tilde_before_action_bracket(self):
        text = "～（叹气）算了。"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["～", "（叹气）", "算了。"])
        self._assert_order_preserved(text, segments)

    def test_ascii_kaomoji_before_fullwidth_bracket(self):
        """全角括号前接字母不是函数调用，动作段照常独立。"""
        text = "orz（沮丧）怎么办。"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["orz", "（沮丧）", "怎么办。"])
        self._assert_order_preserved(text, segments)

    def test_action_bracket_at_head_absorbs_trailing_kaomoji(self):
        text = "（点头）✨>_<"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["（点头）✨>_<"])
        self._assert_order_preserved(text, segments)

    def test_leading_punct_before_action_keeps_order(self):
        """开头纯标点后紧跟动作段时，顺序保持原文顺序（不重排）。"""
        text = "！？（她笑了）我也是。"
        segments = local_fallback_split(text, 12, 180)
        self._assert_order_preserved(text, segments)
        self.assertFalse(any(seg.strip() in {"！？", "！", "？"} for seg in segments))

    def test_leading_punct_merges_into_following_prose(self):
        """开头纯标点后是正文时仍并成一条，不单独发符号气泡。"""
        text = "！？我也是。"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["！？我也是。"])
        self._assert_order_preserved(text, segments)

    def test_kaomoji_at_sentence_tail_before_action(self):
        """句尾挂着颜文字时，后面的括号是动作而非句中插入语。"""
        text = (
            "闹钟响了三遍，我还是没等到回复，越想越急啊>_<"
            "（把手机扣在桌面上，盯着屏幕上的时间，又补了一句）"
        )
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(
            segments,
            [
                "闹钟响了三遍，我还是没等到回复，越想越急啊>_<",
                "（把手机扣在桌面上，盯着屏幕上的时间，又补了一句）",
            ],
        )
        self._assert_order_preserved(text, segments)

    def test_tone_symbol_at_sentence_tail_before_action(self):
        """语气符号结尾同样按动作段独立。"""
        text = "好～（想了想）就这样。"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["好～", "（想了想）", "就这样。"])
        self._assert_order_preserved(text, segments)

    def test_pause_at_sentence_tail_still_merges_action(self):
        """停顿符结尾仍按句中插入语回并，不改既有行为。"""
        text = "……（停顿）随后继续。"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["……（停顿）随后继续。"])
        self._assert_order_preserved(text, segments)

    def test_digits_before_bracket_still_merge(self):
        """数字结尾不是颜文字，括号仍按插入语回并。"""
        text = "1<2（例子）这样。"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["1<2（例子）这样。"])
        self._assert_order_preserved(text, segments)


class TestSentenceBoundaryBeforeActionBracket(unittest.TestCase):
    """句末标点后挂着闭合引号时，括号仍是独立动作段。"""

    def test_curly_quote_after_sentence_end(self):
        text = "她说“先这样。”（点头）然后挂断。"
        self.assertEqual(
            local_fallback_split(text, 12, 180),
            ["她说“先这样。”", "（点头）", "然后挂断。"],
        )

    def test_japanese_quote_after_sentence_end(self):
        text = "她说「先这样。」（抬手）随后离开。"
        self.assertEqual(
            local_fallback_split(text, 12, 180),
            ["她说「先这样。」", "（抬手）", "随后离开。"],
        )

    def test_bracket_still_merges_inside_sentence(self):
        """引号不改变句中插入语的既有回并行为。"""
        text = "他说的（补充）内容很重要。"
        self.assertEqual(local_fallback_split(text, 12, 180), [text])

    def test_ascii_period_before_action_bracket(self):
        """英文单句点与中文句号同权：其后的括号独立成段。"""
        self.assertEqual(
            local_fallback_split("Hello.（笑）World.", 12, 180),
            ["Hello.", "（笑）", "World."],
        )

    def test_ascii_ellipsis_before_action_bracket_merges(self):
        """连续点号是省略号停顿，仍按句中插入语回并。"""
        text = "清单...（想了一会儿）可以。"
        self.assertEqual(local_fallback_split(text, 12, 180), [text])

    def test_ascii_square_bracket_note_before_action(self):
        """``[注。]`` 的收尾 ``]`` 也要跳过，动作段照常独立。"""
        self.assertEqual(
            local_fallback_split("备注[见注。]（动作）其余照旧。", 12, 180),
            ["备注[见注。]", "（动作）", "其余照旧。"],
        )


class TestForceSplitAtomsAndCuts(unittest.TestCase):
    """强制切分不破坏行内原子；漏写括号不吞掉标点切点。"""

    def test_force_split_skips_inline_atoms(self):
        from segmentation.packing import apply_force_split_to_segments

        for text in (
            "代码 `a|b` 结束。",
            "看 [x](http://e.com/a|b) 结束。",
            "主页 https://e.com/a|b 可以看。",
        ):
            self.assertEqual(
                apply_force_split_to_segments([text], ["|"]),
                [text],
            )
        self.assertEqual(
            apply_force_split_to_segments(["a|b `c|d`"], ["|"]),
            ["a|", "b `c|d`"],
        )

    def test_unclosed_bracket_does_not_hide_priority_cuts(self):
        from segmentation.boundary import _tier_cut_positions
        from segmentation.packing import pack_segments_to_target

        text = "会议太长(，我想休息，明天再聊吧。"
        # 漏写的「(」不应让逗号切点全部消失。
        self.assertEqual(_tier_cut_positions(text, 3), [6, 11])
        self.assertEqual(
            pack_segments_to_target([text], 8, max_chars_per_segment=8),
            ["会议太长(，", "我想休息，", "明天再聊吧。"],
        )


class TestListNumberAndSymbolPreservation(unittest.TestCase):
    """编号与纯符号段：只切不改，不重复、不丢弃。"""

    @staticmethod
    def _norm(text: str) -> str:
        return "".join(text.split())

    def test_list_number_at_clause_start_not_duplicated(self):
        """句子切分时行首编号留在自己的条目里，不能被复制成「11.」。"""
        from segmentation.boundary import _sentence_split_line

        self.assertEqual(
            _sentence_split_line("1. 先备份。2. 再升级。"),
            ["1. 先备份。", "2. 再升级。"],
        )

    def test_list_number_after_sentence_end_not_duplicated(self):
        """同一行内句号后紧跟的编号同样不得重复。"""
        text = "结论。1. 先备份 2. 再升级。"
        segments = local_fallback_split(text, 12, 180)
        joined = self._norm("".join(segments))
        self.assertEqual(joined, self._norm(text))
        self.assertNotIn("11.", joined)

    def test_symbol_only_part_not_dropped(self):
        """``***``/``___`` 这类纯符号片段不能消失，也不能破坏动作段原子性。"""
        cases = (
            ("***（点头）你好。", ["***（点头）", "你好。"]),
            ("___（点头）你好。", ["___（点头）", "你好。"]),
        )
        for text, expected in cases:
            segments = local_fallback_split(text, 12, 180)
            self.assertEqual(self._norm("".join(segments)), self._norm(text))
            self.assertEqual(segments, expected)

    def test_korean_laughter_before_action_bracket(self):
        """谚文字母颜文字（ㅋㅋ）同样让动作段独立。"""
        text = "ㅋㅋ（笑）收到。"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, ["ㅋㅋ", "（笑）", "收到。"])


class TestLinebreakBeforeActionBracket(unittest.TestCase):
    """括号动作另起一行时，换行是段边界，动作段不得粘到上一行末尾。

    线上问题形态：动作括号写在换行之后，前一行以破折号或全角颜文字收尾，
    回并判定只认句末标点，结果把括号并回了前一句。用例文本均为合成句。
    """

    @staticmethod
    def _norm(text: str) -> str:
        return "".join(text.split())

    def _assert_split(self, text: str, expected: list[str]) -> None:
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments, expected)
        self.assertEqual(self._norm("".join(segments)), self._norm(text))

    def test_paragraph_break_before_action_after_dash(self):
        """上一行以破折号收尾，双换行后的括号仍独立成条。"""
        self._assert_split(
            "他把话说了一半——\n\n（低头看了看手里的杯子）",
            ["他把话说了一半——", "（低头看了看手里的杯子）"],
        )

    def test_single_linebreak_before_action_after_dash(self):
        """单换行同样构成边界。"""
        self._assert_split(
            "他把话说了一半——\n（低头看了看手里的杯子）",
            ["他把话说了一半——", "（低头看了看手里的杯子）"],
        )

    def test_no_linebreak_still_merges_dash_action(self):
        """无换行时破折号后的括号仍是句中插入语，既有行为不变。"""
        text = "他把话说了一半——（低头看了看手里的杯子）"
        self.assertEqual(local_fallback_split(text, 12, 180), [text])

    def test_paragraph_break_before_action_after_fullwidth_kaomoji(self):
        """全角 `＞＜` 是颜文字尾部，动作段独立。"""
        self._assert_split(
            "窗外的雪还在下 ＞＜\n\n（缩了缩脖子）",
            ["窗外的雪还在下 ＞＜", "（缩了缩脖子）"],
        )

    def test_fullwidth_kaomoji_equivalent_to_ascii(self):
        """全半角等价的颜文字尾部：两种写法切分结果一致。"""
        full = local_fallback_split("窗外的雪还在下 ＞＜（缩了缩脖子）", 12, 180)
        ascii_ = local_fallback_split("窗外的雪还在下 ><（缩了缩脖子）", 12, 180)
        self.assertEqual(full, ["窗外的雪还在下 ＞＜", "（缩了缩脖子）"])
        self.assertEqual(ascii_, ["窗外的雪还在下 ><", "（缩了缩脖子）"])

    def test_fullwidth_underscore_kaomoji(self):
        """`＞＿＜` 里的全角下划线同样归一化成颜文字特征。"""
        self._assert_split(
            "窗外的雪还在下 ＞＿＜（缩了缩脖子）",
            ["窗外的雪还在下 ＞＿＜", "（缩了缩脖子）"],
        )

    def test_crlf_linebreak_before_action(self):
        """CRLF 换行与 LF 等价。"""
        self._assert_split(
            "窗外的雪还在下 ＞＜\r\n\r\n（缩了缩脖子）",
            ["窗外的雪还在下 ＞＜", "（缩了缩脖子）"],
        )

    def test_trailing_space_before_linebreak_still_detected(self):
        """行尾空格不影响换行边界判定。"""
        self._assert_split(
            "窗外的雪还在下 ＞＜  \n\n（缩了缩脖子）",
            ["窗外的雪还在下 ＞＜", "（缩了缩脖子）"],
        )

    def test_trailing_fullwidth_space_before_linebreak(self):
        """全角空格行尾同样不吞掉换行边界。"""
        self._assert_split(
            "窗外的雪还在下 ＞＜\u3000\n\n（缩了缩脖子）",
            ["窗外的雪还在下 ＞＜", "（缩了缩脖子）"],
        )

    def test_unicode_line_separator_is_not_a_linebreak(self):
        """U+2028 在括号层不算换行：与句切层的换行定义保持一致。

        `split_protected_blocks` 会用 `splitlines()` 把 U+2028 归一成 `\n`，
        所以公开入口最终仍会切分；但括号层自身不能比句切层更宽，否则同一段
        文本在两条路径上分法不同。
        """
        text = "窗外的雪还在下\u2028（缩了缩脖子）"
        self.assertEqual(_split_plain_text(text), [text])

    def test_two_samples_end_to_end(self):
        """两条动作括号换行的完整消息端到端回归。"""
        text = (
            "他把伞收起来靠在门边 ＞＜\n\n"
            "（抖了抖肩上的雪）     屋子里暖气开得很足，他说等雪停了再走。"
            "可话音刚落下——\n\n"
            "（往窗外看了一眼）"
        )
        segments = local_fallback_split(
            text, 12, 180, merge_short_tail=True, short_tail_threshold=2
        )
        self.assertEqual(
            segments,
            [
                "他把伞收起来靠在门边 ＞＜",
                "（抖了抖肩上的雪）",
                "屋子里暖气开得很足，他说等雪停了再走。",
                "可话音刚落下——",
                "（往窗外看了一眼）",
            ],
        )
        self.assertEqual(self._norm("".join(segments)), self._norm(text))

    def test_ascii_ellipsis_before_action(self):
        """ASCII 三点省略号收尾同样是换行边界。"""
        self._assert_split(
            "他把话说了一半...\n\n（低头看了看杯子）",
            ["他把话说了一半...", "（低头看了看杯子）"],
        )

    def test_fullwidth_ellipsis_before_action(self):
        """全角省略号收尾同样不阻止括号独立。"""
        self._assert_split(
            "他把话说了一半……\n\n（低头看了看杯子）",
            ["他把话说了一半……", "（低头看了看杯子）"],
        )

    def test_single_em_dash_before_action(self):
        """单个破折号（非 `——`）收尾同样以换行为界。"""
        self._assert_split(
            "他把话说了一半—\n\n（低头看了看杯子）",
            ["他把话说了一半—", "（低头看了看杯子）"],
        )

    def test_indented_action_bracket(self):
        """括号行首的缩进（空格/制表符/全角空格）不影响边界判定。"""
        for indent, label in (("  ", "双空格"), ("\t", "制表符"), ("\u3000", "全角空格")):
            with self.subTest(indent=label):
                self._assert_split(
                    f"他把话说了一半——\n{indent}（低头看了看杯子）",
                    ["他把话说了一半——", "（低头看了看杯子）"],
                )

    def test_fullwidth_symbol_equivalents_before_action(self):
        """全角符号收尾按 NFKC 与半角等价，括号不回并。"""
        for text, expected in (
            ("温度＝（待定）", ["温度＝", "（待定）"]),
            ("姓名＿（正楷）", ["姓名＿", "（正楷）"]),
            ("项目｜（备注）", ["项目｜", "（备注）"]),
            ("重点＊（注意）", ["重点＊", "（注意）"]),
            ("路径／（根目录）", ["路径／", "（根目录）"]),
            ("转义＼（反斜杠）", ["转义＼", "（反斜杠）"]),
            ("帽子＾（尖角）", ["帽子＾", "（尖角）"]),
        ):
            with self.subTest(text=text):
                self._assert_split(text, expected)

    def test_consecutive_action_brackets_on_own_lines(self):
        """连续多条动作括号各自独立成条，后文单独成条。"""
        self._assert_split(
            "他把话说了一半——\n（放下杯子）\n（看了看窗外）\n然后继续",
            ["他把话说了一半——", "（放下杯子）", "（看了看窗外）", "然后继续"],
        )

    def test_square_bracket_action_after_linebreak(self):
        """方括号注释同样适用换行边界。"""
        self._assert_split(
            "他把话说了一半——\n【备注】然后继续",
            ["他把话说了一半——", "【备注】", "然后继续"],
        )

    def test_ascii_bracket_action_after_linebreak(self):
        """英文括号同样适用换行边界。"""
        self._assert_split(
            "他把话说了一半——\n(看了看窗外)然后继续",
            ["他把话说了一半——", "(看了看窗外)", "然后继续"],
        )

    def test_overlong_action_bracket_stays_atomic(self):
        """超过单段字数上限的括号动作不被切开。"""
        body = "把手机放下，叹了口气，然后走到窗边看了看外面的天气，" * 9
        text = f"他说——\n（{body}）我们继续"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(len(segments), 3)
        self.assertTrue(segments[1].startswith("（") and segments[1].endswith("）"))
        self.assertGreater(len(segments[1]), 180)
        self.assertEqual(segments[1].count("（"), 1)
        self.assertEqual(self._norm("".join(segments)), self._norm(text))

    def test_max_segments_saturation_keeps_action_atomic(self):
        """段数达到上限触发强制合并时，动作段仍不并回前文。"""
        sentences = "".join(f"这是第{i}句用来凑段数的内容。" for i in range(1, 16))
        text = f"{sentences}他把话说了一半——\n\n（低头看了看杯子）"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(len(segments), 12)
        self.assertEqual(segments[-1], "（低头看了看杯子）")
        self.assertNotIn("（", segments[-2])
        self.assertEqual(self._norm("".join(segments)), self._norm(text))

    def test_tight_budget_bracket_after_linebreak(self):
        """6 段/60 字紧预算下，换行后的动作括号同样独立且不被切开。"""
        prefix = "他站在窗边看着外面的雨，沉默了很久，像是在等一个自己也不知道会不会来的答案。窗外的风把树影吹得来回晃动，桌上的茶已经凉透了。"
        text = f"{prefix}——\n\n（转过身，声音很轻）"
        segments = local_fallback_split(text, 6, 60)
        self.assertEqual(segments[-1], "（转过身，声音很轻）")
        self.assertNotIn("（", segments[-2])
        self.assertEqual(self._norm("".join(segments)), self._norm(text))

    def test_action_bracket_after_protected_block(self):
        """受保护块（代码围栏/表格）之后的换行括号同样独立。"""
        for text, bracket, tail, label in (
            (
                "先看这段代码。\n\n```python\nprint(1)\n```\n结尾\n\n"
                "（点头）然后继续说明一些足够长的内容。",
                "（点头）", "结尾", "代码围栏",
            ),
            (
                "数据如下。\n\n| 项目 | 状态 |\n| --- | --- |\n| A | 完成 |\n"
                "表格到此\n\n（把表格合上）然后继续。",
                "（把表格合上）", "表格到此", "表格",
            ),
        ):
            with self.subTest(kind=label):
                segments = local_fallback_split(text, 12, 180)
                self.assertIn(bracket, segments)
                self.assertEqual(segments[segments.index(bracket) - 1], tail)
                self.assertEqual(self._norm("".join(segments)), self._norm(text))

    def test_pause_punctuation_before_action(self):
        """逗号/分号/冒号收尾的行同样以换行为界。"""
        for tail in ("，", "；", "："):
            with self.subTest(tail=tail):
                self._assert_split(
                    f"他顿了一下{tail}\n（转过身）",
                    [f"他顿了一下{tail}", "（转过身）"],
                )

    def test_punctuation_after_action_bracket(self):
        """括号后的逗号跟随括号段，后面的正文独立成条。"""
        self._assert_split(
            "他把话说了一半——\n（点头），然后继续",
            ["他把话说了一半——", "（点头），", "然后继续"],
        )

    def test_multiline_and_nested_action_bracket_atomic(self):
        """跨行与嵌套的括号动作保持完整，不被换行规则从内部切开。"""
        text = "他把话说了一半——\n（先放下杯子，\n又看了看窗外，\n最后叹了口气）然后继续"
        segments = local_fallback_split(text, 12, 180)
        self.assertEqual(segments[0], "他把话说了一半——")
        self.assertEqual(segments[1], "（先放下杯子，\n又看了看窗外，\n最后叹了口气）")
        self.assertEqual(segments[2], "然后继续")
        self.assertEqual(self._norm("".join(segments)), self._norm(text))

        nested = "他把话说了一半——\n（把杯子（那只旧杯子）放下）然后继续"
        self._assert_split(
            nested,
            ["他把话说了一半——", "（把杯子（那只旧杯子）放下）", "然后继续"],
        )

    def test_production_pipeline_end_to_end(self):
        """生产链路（清洗→本地切分→长度稳定）下换行括号仍独立成条。"""
        text = (
            "他把伞收起来靠在门边 ＞＜\n\n（抖了抖肩上的雪）"
            "屋子里暖气开得很足，可话音刚落下——\n\n（往窗外看了一眼）"
        )
        cleaned = clean_markdown_by_mode(text, "light")
        segments = local_fallback_split(
            cleaned, 12, 180, merge_short_tail=True, short_tail_threshold=2
        )
        segments = stabilize_segment_lengths(
            segments,
            max_segments=12,
            max_chars_per_segment=180,
            pause_min_chars=4,
        )
        self.assertEqual(
            segments,
            [
                "他把伞收起来靠在门边 ＞＜",
                "（抖了抖肩上的雪）",
                "屋子里暖气开得很足，可话音刚落下——",
                "（往窗外看了一眼）",
            ],
        )
        self.assertEqual(self._norm("".join(segments)), self._norm(text))

    def test_linebreak_variants_and_no_limits(self):
        """无上限配置、bare CR、多换行夹空格同样以换行为界。"""
        for text, max_segs, max_chars, label in (
            ("他把话说了一半——\n\n（低头看了看杯子）", 0, 0, "0/0 无上限"),
            ("他把话说了一半——\r（低头看了看杯子）", 12, 180, "bare CR"),
            ("他把话说了一半——\n  \n  （低头看了看杯子）", 12, 180, "多换行夹空格"),
        ):
            with self.subTest(case=label):
                segments = local_fallback_split(text, max_segs, max_chars)
                self.assertEqual(segments, ["他把话说了一半——", "（低头看了看杯子）"])
                self.assertEqual(self._norm("".join(segments)), self._norm(text))


class TestModelOutputBracketIntegrity(unittest.TestCase):
    """模型输出路径：全角括号的原子性与强制符号片段归属。"""

    def test_model_split_inside_fullwidth_bracket_is_repaired(self):
        """模型把 orz（沮丧）从括号中间切开时，重建仍保持括号完整。"""
        text = "orz（沮丧）怎么办。"
        segments = parse_segments_from_model_output(
            "orz（沮 | 丧）怎么办。",
            fallback_text=text,
            max_segments=12,
            max_chars_per_segment=180,
        )
        self.assertEqual(segments, ["orz", "（沮丧）", "怎么办。"])

    def test_model_split_inside_fullwidth_square_bracket_is_repaired(self):
        """句中插入语仍回并前文，但括号本身不得被切开。"""
        text = "ab【重点】说明。"
        segments = parse_segments_from_model_output(
            "ab【重 | 点】说明。",
            fallback_text=text,
            max_segments=12,
            max_chars_per_segment=180,
        )
        norm = TestListNumberAndSymbolPreservation._norm
        self.assertEqual(norm("".join(segments)), norm(text))
        self.assertTrue(any("【重点】" in seg for seg in segments))

    def test_leading_pure_punct_merges_in_model_path(self):
        """模型路径的段首纯标点同样并入下一段，不单独成条。"""
        text = "？！（她笑了）我也是。"
        segments = parse_segments_from_model_output(
            "？！ | （她笑了） | 我也是。",
            fallback_text=text,
            max_segments=12,
            max_chars_per_segment=180,
        )
        self.assertEqual(segments, ["？！（她笑了）", "我也是。"])

    def test_force_symbol_only_piece_attaches_in_model_path(self):
        """模型路径的纯强制符号片段挂回前一段末尾，不单独成条。"""
        text = "（动作）|后半。"
        segments = parse_segments_from_model_output(
            text,
            fallback_text=text,
            max_segments=12,
            max_chars_per_segment=180,
            force_split_symbols=["|"],
        )
        self.assertEqual(segments, ["（动作）|", "后半。"])


class TestCqCodeAtoms(unittest.TestCase):
    """LLM 输出里的 CQ 码/提及记号不被当作动作括号。"""

    def test_cq_code_stays_with_body(self):
        segments = local_fallback_split(
            "这是一句完整的话。[At:123456]这是第二句内容。", 0, 180
        )
        # CQ 码不单独成条，也不从中间切开，始终跟着它后面的正文。
        self.assertFalse(any(seg.strip() == "[At:123456]" for seg in segments))
        self.assertTrue(any("[At:123456]这是第二句内容。" in seg for seg in segments))

    def test_face_code_not_standalone(self):
        segments = local_fallback_split("[Face:1]早上好，今天也要加油。", 12, 180)
        self.assertEqual(len(segments), 1)
