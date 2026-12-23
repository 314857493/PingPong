"""Exercise the same invitation and scheduling boundary as the web and MCP."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from discussion import Schedule


MEMBERS = ["cursor", "dsh", "agy"]
AGENTS = {key: SimpleNamespace(name=key) for key in MEMBERS}


def plan(text):
    return Schedule.start(MEMBERS, text, AGENTS, "you")


class InvitationScope(unittest.TestCase):
    def test_prior_statements_never_delegate_to_the_person_being_described(self):
        for text in (
            "请让 @DSH 来评审，上轮 @Cursor 发现了问题。",
            "上轮 @Cursor 没拿到结果，@DSH 你怎么看？",
            "上轮 @Cursor 做了初评，麻烦 @DSH 再看一下。",
            "之前已经讨论过了，让 @DSH 再复核一下。",
            "上轮 @Cursor 做了初评，@DSH 再看一下。",
            "上轮 @Cursor 做了初评，@DSH 补充一下。",
            "上轮 @Cursor 已经说过了，@DSH 呢？",
            "@DSH 上轮为什么失败了？",
            "@DSH 上次 @Cursor 提的问题你怎么看？",
            "@DSH 上轮失败的问题麻烦帮我看看。",
            "请 @DSH 看看。@Cursor 上轮请 @agy 评审。",
            "上轮 @Cursor 发言，这次请 @DSH 参考上轮 @agy 发现的问题。",
            "@DSH 对于上次 @Cursor 的建议你怎么看？",
            "请 @DSH 复核。@Cursor 上次发现了这个问题。",
            "请 @DSH 复核。@Cursor 在上一轮提出了问题。",
            "@DSH 你怎么看上轮 @Cursor 发现的问题？",
            "@DSH 请检查上次 @Cursor 的发现。",
            "请 @DSH 看看。背景：上次 @Cursor 发现问题，请 @agy 做初评。",
            "上轮由 @Cursor 主持，这次只请 @DSH 看看。",
            "上轮 @Cursor 回答过，这次 @DSH 来看看。",
            "请 @DSH 参考上轮 @Cursor 指出的问题。",
            "@DSH 请评审。背景：这次 @Cursor 建议修改文件。",
            "请 @DSH 看看。背景：@Cursor 做了初评，@agy 负责总结。",
            "上一次由 @Cursor 主持，这次请 @DSH 评审。",
            "上一轮 @Cursor 提醒了我。@DSH 你怎么看？",
            "请 @DSH 评审。背景：@Cursor 之前提到 @agy，最后总结。",
            "请 @DSH 复核「@Cursor 要求 @agy 回复」的内容。",
            "请 @DSH 看看\n> @Cursor 请 @agy 回答",
            "请 @DSH 看看\n\n背景：\n@Cursor 请 @agy 参与。\n他们要求交叉核验。",
            "请 @DSH 看看。背景：\n@Cursor 请 @agy 参与。\n他们要求交叉核验。",
            "背景：\n@Cursor 邀请了 @agy。\n本轮请 @DSH 回答。",
            "请 @DSH 看看。背景：\n@Cursor 和 @agy 都参加过。\n\n请不要总结。",
            "请 @DSH 看看。\n```text\n@Cursor 主持，@agy 参与\n```",
            "上次由 @agy 主持，最后总结。请 @DSH 给意见。",
            "请 @DSH 阅读这段话：“@Cursor 依次发言，最后 @agy 主持。”",
            "@DSH review this. Last round @Cursor had a concern.",
        ):
            with self.subTest(text=text):
                selection = plan(text)
                self.assertEqual(selection.actors, ["dsh"])
                self.assertFalse(selection.summarize)

    def test_only_real_blank_lines_end_a_background_block(self):
        for example in ("> @Cursor 主持", "“@Cursor 主持”", "`@Cursor 主持`",
                        "```text\n@Cursor 主持\n\n总结\n```", "~~~\r\n@Cursor 主持\r\n~~~"):
            with self.subTest(example=example):
                text = "请 @DSH 看看。\n背景：\n" + example + "\n上文中的 @agy 需要总结。"
                self.assertEqual(plan(text).actors, ["dsh"])
                change = "请 @DSH 看看。\n背景：\n" + example + "\n\n改请 @agy 回答。"
                self.assertEqual(plan(change).actors, ["agy"])

    def test_initial_order_and_moderation_share_the_same_scope(self):
        for text in (
            "请独立评审。上一轮是依次发言。",
            "请各自评审，不总结。上次由 @agy 主持，最后总结。",
            "请独立评审。前情：上次依次发言，然后交叉核验，最后总结。",
            "请独立评审。上轮原话是「请依次发言，最后总结」。",
            "请独立评审。\n> 上次由 @agy 主持\n> 依次发言，最后总结",
            "请独立评审，不用总结。刚才已用真实客户端跑过四轮。"
            "101 三人并行初评后有一次定向核验，102 agy 改出 v2，103 指定两人依次发言无额外调度，104 继续。",
            "上轮是依次发言，这次请独立评审。",
            "背景：之前由 @agy 主持，依次发言。\n本轮要求：请独立评审。",
            "请独立评审。之前是依次发言。",
        ):
            with self.subTest(text=text):
                selection = plan(text)
                self.assertEqual((selection.mode, selection.actors), ("poll", MEMBERS))
                self.assertFalse(selection.summarize)
                self.assertFalse(selection.moderation.crosscheck)
                self.assertFalse(selection.moderation.fixed_host)

    def test_explicit_new_instructions_survive_a_change_of_scope(self):
        for text, actors, mode, host in (
            ("请独立评审，改为依次发言。", MEMBERS, "discuss", ""),
            ("上轮大家各自发言，这次由 @agy 主持，请依次发言，最后总结。", MEMBERS, "discuss", "agy"),
            ("上一轮是依次发言。现在请 @DSH 和 @agy 各自评审。", ["dsh", "agy"], "poll", ""),
            ("上轮 @Cursor 发现了问题，改请 @DSH 回答。", ["dsh"], "direct", ""),
            ("请 @DSH 给意见，上轮由 @agy 主持，本轮改请 @Cursor 回复。", ["cursor"], "direct", ""),
            ("刚才我说错了，现在请 @DSH 和 @agy 分别回答。", ["dsh", "agy"], "poll", ""),
            ("请 @Cursor 和 @DSH 看看上轮的记录，最后总结。", ["cursor", "dsh"], "discuss", "cursor"),
            ("请 @DSH 参考上轮材料，再请 @agy 评审。", ["dsh", "agy"], "discuss", ""),
            ("请各自评审。背景：上轮曾依次发言。\n\n这次改为依次发言。", MEMBERS, "discuss", ""),
            ("请 @Cursor、@DSH 依次发言，@agy 不必参与。", ["cursor", "dsh"], "discuss", ""),
        ):
            with self.subTest(text=text):
                selection = plan(text)
                self.assertEqual((selection.actors, selection.mode, selection.summarize), (actors, mode, host))


if __name__ == "__main__":
    unittest.main()
