"""Exercise routing and durability through the same API used by the browser and MCP."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import peer
import rooms
from discussion import MAX_FOLLOWUPS, PARALLELISM, Schedule, visible_draft


class Discussion(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(rooms, "DATA", root))
        stack.enter_context(patch.object(rooms, "private_dir", lambda: root))
        self.hub = rooms.Rooms()
        self.hub.schedule = lambda room: None
        stack.callback(self.hub.db.close)
        stack.callback(self.hub.shutdown)
        for name, title in (("agy", "agy"), ("codex", "Codex"), ("cc", "Claude Code"),
                            ("cursor", "Cursor"), ("dsh", "DSH")):
            self.hub.registry.register(name, title, ["/bin/cat"])
        self.members = ["agy", "codex", "cc", "cursor", "dsh"]

    def ask(self, text, key="q", **opts):
        return self.hub.submit({"participants": self.members, "message": text, "request_id": key, **opts})

    def finish(self, turn, reply):
        with patch.object(rooms.Invocation, "run", reply):
            self.hub.work(turn["room_id"])
        return self.hub.turn(turn["id"])

    def test_chat_address_and_stop_do_not_shrink_the_roster(self):
        initial = self.ask("Hello 大家好！")
        room = initial["room_id"]
        self.assertEqual(initial["actors"], ["agy"])
        for text, key, speakers in (
            ("停一下，只是打个招呼。", "banter", ["agy"]),
            ("@Claude Code 说说你的想法", "full", ["cc"]),
            ("@cc @Cursor 看看", "pair", ["cc", "cursor"]),
            ("请 Codex 和 agy 各自评审", "pair-by-name", ["codex", "agy"]),
            ("Codex，你怎么看？", "name", ["codex"]),
            ("停停停", "stop", []),
            ("Codex CLI 为什么出错？", "product", self.members),
            ("解释 @classmethod 和 @codex/cli 的区别", "code", self.members),
        ):
            turn = self.ask(text, key, room_id=room)
            self.assertEqual(turn["actors"], speakers)
            self.assertEqual(turn["participants"], self.members)
            if key == "stop":
                self.assertEqual(turn["status"], "done")
                result = peer.result_view(turn)
                self.assertEqual(result["replies"], [])
                self.assertNotIn("reply", result)
        self.assertEqual(self.hub.turn(initial["id"])["status"], "stopped")

    def test_missed_address_does_not_broadcast_or_stop_the_current_turn(self):
        first = self.ask("讨论中")
        room = first["room_id"]
        for index, (text, group) in enumerate([
            ("@Cursor 你怎么看", ["agy", "codex"]),
            ("@Cursor 你怎么看", ["agy"]),
            ("@cc @Cursor 各自评审", ["agy", "cc"]),
            ("@codxe 请看看", self.members),
        ]):
            with self.assertRaises(rooms.Problem):
                self.ask(text, str(index), participants=group, room_id=room)
        self.assertEqual(len(self.hub.room(room)["turns"]), 1)
        self.assertEqual(self.hub.turn(first["id"])["status"], "queued")

    def test_last_handoff_to_the_summarizer_is_one_invocation(self):
        calls = []
        def answer(inv, actor, prompt, cwd):
            calls.append(actor)
            if len(calls) == 1:
                return "应该重试"
            if len(calls) == 2:
                return "如何避免重复？\n[[PP:ASK agy]]"
            self.assertIn("回应Codex", prompt)
            self.assertIn("给出结论", prompt)
            return "重试时复用请求编号。"
        done = self.finish(self.ask("讨论重试，最后总结", participants=["agy", "codex"]), answer)
        self.assertEqual(calls, ["agy", "codex", "agy"])
        self.assertTrue(done["summary"])
        self.assertEqual(peer.result_view(done)["reply"], "重试时复用请求编号。")

    def test_decision_phrases_and_negations_do_not_override_other_actions(self):
        for text, expect_summary, crosscheck, allow_ask in [
                ("大家聊到有结论", True, False, True),
                ("帮我拿个主意", True, False, True),
                ("请各自评审，最后给我建议", True, False, True),
                ("请各自评审，最后给我一个明确的合并建议", True, False, True),
                ("请各自评审，再决定能否合并", True, False, True),
                ("请设计会议总结页面", False, False, True),
                ("意见不一致请追问，最后给出结论", True, True, True),
                ("看法不一致时给出结论", True, False, True),
                ("请不要只给建议，最终给出结论", True, False, True),
                ("不要追问最后总结", True, False, False),
                ("不要交叉核验，最后总结", True, False, False),
                ("请各自评审，核实分歧，不用总结", False, True, True),
                ("只核验，不总结", False, True, True),
                ("请大家分别给意见，不需要你们给出结论", False, False, True),
                ("只质询不总结", False, True, True),
                ("各自给意见，不需要额外总结", False, False, True),
                ("只听各自的意见", False, False, False)]:
            with self.subTest(text=text):
                plan = Schedule.start(self.members, text, self.hub.registry.all(), "you")
                self.assertEqual(bool(plan.summarize), expect_summary)
                self.assertEqual(plan.moderation.crosscheck, crosscheck)
                self.assertEqual(not plan.moderation.no_ask, allow_ask)

    def test_explicit_parallel_requests_start_with_independent_opinions(self):
        for text in ("请大家并行评审，最后总结", "先独立，再质询", "请独立评审，之后依次核验分歧"):
            with self.subTest(text=text):
                plan = Schedule.start(self.members, text, self.hub.registry.all(), "you")
                self.assertEqual(plan.stage(0), "poll")
                self.assertEqual(plan.batch(0), self.members[:PARALLELISM])

    def test_no_summary_and_no_followup_override_model_suggestions(self):
        intent = '意见\n[[PP:INTENT {"decision":true,"crosscheck":true}]]'
        for i, text in enumerate(("各自评审，不用总结", "只听各自的意见")):
            turn = self.ask(text, str(i), participants=self.members[:3])
            done = self.finish(turn, lambda inv, actor, prompt, cwd: intent)
            self.assertFalse(done["summary"])
            self.assertCountEqual(done["actors"], self.members[:3])
            self.assertEqual([m["body"] for m in done["messages"][1:]], ["意见"] * 3)

        def reply(inv, actor, prompt, cwd):
            if "本轮主持" in prompt:
                self.assertNotIn("[[PP:VERIFY", prompt)
                return "有条件通过"
            return "建议确认。\n[[PP:ASK agy]]"

        done = self.finish(self.ask("请讨论，不要追问，最后总结", "n", participants=self.members[:2]), reply)
        self.assertEqual(done["actors"], ["agy", "codex", "agy"])
        self.assertTrue(done["summary"])

    def test_suggested_independent_review_uses_original_context_unless_explicitly_serial(self):
        for i, text in enumerate(("你们的想法呢？", "请依次说说你们的想法")):
            def reply(inv, actor, prompt, cwd):
                if actor == "agy":
                    return '我的独特观点\n[[PP:INTENT {"decision":false,"independent":true}]]'
                self.assertEqual("我的独特观点" in prompt, bool(i))
                return "其他看法"
            done = self.finish(self.ask(text, str(i), participants=self.members[:3]), reply)
            self.assertEqual(done["status"], "done", done)
            self.assertCountEqual(done["actors"], self.members[:3])

    def test_only_selected_members_may_host_and_explicit_voices_cannot_be_skipped(self):
        def reply(inv, actor, prompt, cwd):
            return "结论" if "本轮主持" in prompt else "我的判断\n[[PP:END]]"
        result = self.finish(self.ask("@agy @cc 请分别谈谈原因"), reply)
        self.assertCountEqual(result["actors"], ["agy", "cc"])
        result = self.finish(self.ask("@agy @cc 两位聊一下", "two"), reply)
        self.assertEqual(result["actors"], ["agy", "cc"])
        result = self.finish(self.ask("大家讨论，由 Codex 主持", "role", participants=self.members[:3]), reply)
        self.assertEqual(result["actors"], [*self.members[:3], "codex"])
        with self.assertRaises(rooms.Problem):
            self.ask("请由 cc 主持", "uninvited", participants=self.members[:2])

    def test_offline_default_host_falls_back_but_named_host_is_retryable(self):
        for named in (False, True):
            def reply(inv, actor, prompt, cwd):
                if actor == "codex" and "本轮主持" not in prompt:
                    self.hub.registry.remove("agy")
                if "本轮主持" in prompt and actor == "agy":
                    raise RuntimeError("主持离线")
                return "答复"
            self.hub.registry.register("agy", "agy", ["/bin/cat"])
            text = "请讨论，最后总结" + ("，由 agy 主持" if named else "")
            turn = self.ask(text, str(named), participants=self.members[:2])
            result = self.finish(turn, reply)
            if not named:
                self.assertEqual(result["actors"], ["agy", "codex", "codex"])
                self.assertTrue(result["summary"])
                continue
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["step"], 2)
            self.hub.registry.register("agy", "agy", ["/bin/cat"])
            self.hub.change_turn(turn["id"], "retry")
            done = self.finish(turn, lambda *args: "恢复后总结")
            self.assertTrue(done["summary"])
            self.assertEqual(done["messages"][-1]["actor"], "agy")

    def test_old_schedules_still_finish_without_moderation(self):
        old = Schedule.load({"schedule": json.dumps({"actors": ["agy", "codex"],
                                                      "mode": "poll", "summarize": "agy"})})
        old.accept(0, "codex", "我的意见")
        old.accept(1, "agy", "另一种看法")
        self.assertEqual(old.stage(2), "close")
        self.assertIsNone(old.moderation)
        self.assertEqual(old.accept(2, "agy", "汇总"), "汇总")
        self.assertTrue(old.closing)

    def test_end_is_semantic_and_replay_keeps_the_original_invitation(self):
        def answer(inv, actor, prompt, cwd):
            self.assertEqual(actor, "agy")
            return "已经解决。\n[[PP:END]]"
        first = self.ask("这个刚刚已经处理好了。")
        done = self.finish(first, answer)
        self.assertEqual(done["actors"], ["agy"])
        self.assertEqual(done["messages"][-1]["body"], "已经解决。")
        self.assertFalse(done["summary"])
        self.assertEqual(self.ask("这个刚刚已经处理好了。"), done)
        with self.assertRaises(rooms.Problem):
            self.ask("这个刚刚已经处理好了。", participants=["agy"])
        follow = self.hub.submit({"message": "再看看并发问题", "room_id": first["room_id"], "request_id": "next"})
        self.assertEqual(follow["actors"], self.members)

    def test_material_disagreement_and_pass(self):
        calls = []
        def answer(inv, actor, prompt, cwd):
            calls.append(actor)
            if len(calls) == 3:
                self.assertIn("回应Codex", prompt)
                self.assertIn("如何去重", prompt)
            log = prompt.split("以下为讨论记录，按先后排列。\n")[1]
            self.assertNotIn("[[PP:", log)
            return ["可以重试", "如何去重？\n[[PP:ASK agy]]", "沿用请求编号", "[[PP:PASS]]"][len(calls)-1]
        done = self.finish(self.ask("比较方案", participants=self.members[:3]), answer)
        self.assertEqual(calls, ["agy", "codex", "agy", "cc"])
        self.assertFalse(done["summary"])
        self.assertEqual([r["reply"] for r in peer.result_view(done)["replies"]],
                         ["可以重试", "如何去重？", "沿用请求编号"])

    def test_no_infinite_loops_or_inviting_nonparticipants(self):
        def reply(inv, actor, prompt, cwd):
            target = "agy" if actor == "codex" else "codex"
            return "请澄清。\n[[PP:ASK " + target + "]]"
        done = self.finish(self.ask("问题", participants=self.members[:2]), reply)
        self.assertLessEqual(len(done["actors"]), 2 + MAX_FOLLOWUPS)
        def outside(inv, actor, prompt, cwd):
            return "我的意见。\n[[PP:ASK cc]]"
        done = self.finish(self.ask("问题", "more", participants=self.members[:2]), outside)
        self.assertEqual(done["actors"], ["agy", "codex"])
        self.assertEqual(done["messages"][-1]["body"], "我的意见。")

    def test_handoff_survives_reopen_without_scheduling_a_second_pass(self):
        turn = self.ask("请比较这两个方案，不需要总结", participants=self.members[:3])
        def ask_next(inv, actor, prompt, cwd):
            if actor == "agy":
                return "需要确认兼容性。\n[[PP:ASK cc]]"
            self.assertEqual(actor, "cc")
            raise RuntimeError("临时退出")
        failed = self.finish(turn, ask_next)
        self.assertEqual(failed["actors"], ["agy", "cc", "codex"])
        self.assertEqual(failed["step"], 1)
        restored = rooms.Rooms()
        self.addCleanup(restored.db.close)
        self.addCleanup(restored.shutdown)
        restored.schedule = lambda room: None
        restored.change_turn(turn["id"], "retry")
        def reply(inv, actor, prompt, cwd):
            if actor == "cc":
                self.assertIn("回应agy", prompt)
            return "已核对"
        with patch.object(rooms.Invocation, "run", reply):
            restored.work(turn["room_id"])
        done = restored.turn(turn["id"])
        self.assertEqual([m["actor"] for m in done["messages"]], ["you", "agy", "cc", "codex"])
        self.assertFalse(done["summary"])

    def test_independent_views_share_no_peer_replies_and_retry_only_failed_slots(self):
        sync = threading.Barrier(PARALLELISM)
        seen = []
        def answer(inv, actor, prompt, cwd):
            self.assertEqual(inv.timeout, 300)
            inv.model_source = "runtime"
            inv.model = actor + "-reply"
            log = json.loads(prompt.split("以下为讨论记录，按先后排列。\n")[1])
            if "给出结论" in prompt:
                inv.model = "summary-model"
                self.assertEqual(actor, "agy")
                self.assertEqual(set(m["内容"] for m in log[1:]), set(self.members))
                return "汇总结果"
            self.assertEqual(len(log), 1)
            seen.append(actor)
            if actor in self.members[:PARALLELISM] and seen.count(actor) == 1:
                sync.wait(3)
                if actor == "codex":
                    raise RuntimeError("第一次失败")
            return actor
        turn = self.ask("请各自给意见，最后总结")
        self.assertEqual(peer.result_view(turn)["speakers"], self.members[:PARALLELISM])
        failed = self.finish(turn, answer)
        self.assertEqual((failed["status"], failed["step"]), ("failed", PARALLELISM - 1))
        partial = peer.result_view(failed)
        self.assertEqual({reply["from"] for reply in partial["replies"]}, {"agy", "cc"})
        self.assertNotIn("reply", partial)
        self.hub.change_turn(turn["id"], "retry")
        done = self.finish(turn, answer)
        self.assertEqual(done["status"], "done")
        self.assertEqual(sorted(seen), sorted(self.members + ["codex"]))
        self.assertEqual(done["participants"], self.members)
        self.assertTrue(done["summary"])
        self.assertEqual(peer.result_view(done)["reply"], "汇总结果")
        self.assertEqual(peer.result_view(done)["model"], "summary-model")
        stored = self.hub.room(turn["room_id"])["turns"][-1]["messages"]
        self.assertFalse(stored[0]["model"])
        for item in stored[1:-1]:
            self.assertEqual(item["model"], item["actor"] + "-reply")
        self.assertEqual(stored[-1]["model"], "summary-model")

    def test_interruption_ignores_late_parallel_replies_and_invalid_or_duplicate_sends(self):
        busy, release = threading.Barrier(PARALLELISM + 1), threading.Event()
        def reply(inv, actor, prompt, cwd):
            if "新问题" in prompt:
                self.assertNotIn("未完成", prompt)
                return "新答复"
            inv.progress(actor + "未完成", "")
            busy.wait(3)
            release.wait(4)
            self.assertTrue(inv.cancelled)
            inv.progress("迟到的草稿", "")
            return "迟到的回答"
        first = self.ask("请分别给建议")
        room = first["room_id"]
        with patch.object(rooms.Invocation, "run", reply), ThreadPoolExecutor(1) as pool:
            worker = pool.submit(self.hub.work, room)
            try:
                busy.wait(3)
                previews = next(self.hub.events(room))[1]["drafts"]
                self.assertEqual({m["actor"]: m["body"] for m in previews},
                                 {actor: actor + "未完成" for actor in self.members[:PARALLELISM]})
                with self.assertRaises(rooms.Problem):
                    self.ask("错误", "bad", room_id=room, participants=["missing"])
                self.assertEqual(self.ask("请分别给建议")["status"], "running")
                fresh = self.ask("@Codex 新问题", "new", room_id=room)
                self.assertEqual(self.hub.turn(first["id"])["status"], "stopped")
                self.assertFalse(next(self.hub.events(room))[1]["drafts"])
            finally:
                release.set()
            worker.result(6)
        self.assertEqual(len(self.hub.turn(first["id"])["messages"]), 1)
        self.assertEqual(self.hub.turn(fresh["id"])["messages"][-1]["body"], "新答复")
        self.assertFalse(self.hub.drafts)

    def test_split_control_lines_are_never_streamed(self):
        for marker in ("[[PP:ASK codex]]", "[[pp:pass]]", "[[PP:END]]"):
            for i in range(1, len(marker) + 1):
                self.assertEqual(visible_draft("正文\n  " + marker[:i]), "正文")
                self.assertFalse(visible_draft(marker[:i]))
        self.assertEqual(visible_draft("[说明](https://example.com)"), "[说明](https://example.com)")

    def test_unplug_between_speakers_keeps_group_moving_and_preserves_original_roster(self):
        members = ["agy", "codex", "cc"]
        turn = self.ask("先讨论，最后总结", participants=members)
        def answer(inv, actor, prompt, cwd):
            if actor == "agy":
                self.hub.registry.remove("codex")
            return actor
        result = self.finish(turn, answer)
        self.assertEqual(result["status"], "done")
        self.assertTrue(result["summary"])
        self.assertEqual(result["participants"], members)
        self.assertEqual([m["actor"] for m in result["messages"]], ["you", "agy", "cc", "agy"])

    def test_offline_member_is_not_replaced_by_a_nonparticipant_in_a_poll(self):
        turn = self.ask("请各自给建议", participants=["agy", "codex", "cc"])
        self.hub.registry.remove("agy")
        result = self.finish(turn, lambda inv, actor, prompt, cwd: actor)
        self.assertEqual(result["status"], "done")
        self.assertEqual(set(result["actors"]), {"cc", "codex"})
        self.assertEqual(result["participants"], ["agy", "codex", "cc"])

    def test_saved_old_plan_is_not_repeated_on_followup(self):
        old = self.ask("老记录", participants=self.members[:3])
        legacy = ["agy", "codex", "cc", "codex", "agy"]
        with self.hub.db:
            self.hub.db.execute("UPDATE turns SET schedule=NULL,plan=?,step=5,status='done' WHERE id=?",
                                (json.dumps(legacy),old["id"]))
        self.assertTrue(self.hub.turn(old["id"])["summary"])
        follow = self.hub.submit({"room_id": old["room_id"], "message": "继续讨论", "request_id": "next"})
        self.assertEqual(follow["actors"], self.members[:3])

    def test_each_speaker_followup_and_summary_get_a_full_timeout(self):
        members = ["dsh", "agy", "codex", "cc", "cursor"]
        turn = self.ask("请讨论并最后总结", participants=members)
        calls = []
        durations = iter([15, 46, 88, 34, 150, 60, 90])
        with patch.object(time, "monotonic", return_value=0) as clock:
            def reply(inv, actor, prompt, cwd):
                self.assertEqual(inv.timeout, 300)
                calls.append(actor)
                clock.return_value += next(durations)
                return "请澄清。\n[[PP:ASK codex]]" if actor == "cursor" else "已答复"
            done = self.finish(turn, reply)
        self.assertEqual(calls, members + ["codex", "dsh"])
        self.assertEqual(done["status"], "done")
        self.assertTrue(done["summary"])

    def test_timeout_cleans_up_child_processes_and_resumes_only_unfinished_work(self):
        # The launcher exits while its child still holds stdout and stderr.
        self.hub.registry.register("slow", "慢助手", ["/bin/sh", "-c", "sleep 3 &"])
        self.hub.registry.register("fast", "快助手", ["/bin/echo", "第一条"])
        turn = self.ask("请各自给意见", participants=["slow", "fast"])
        with patch.object(self.hub.scheduler, "invocation", partial(rooms.Invocation, timeout=0.3)), \
                patch.object(os, "killpg", wraps=os.killpg) as kill_group:
            self.hub.work(turn["room_id"])
            kill_group.assert_called_once()
        failed = self.hub.turn(turn["id"])
        self.assertEqual((failed["status"], failed["step"]), ("failed", 1))
        self.assertIn("慢助手", failed["error"])
        self.assertIn("0.3 秒", failed["error"])
        self.assertFalse(self.hub.scheduler.batches)
        self.hub.change_turn(turn["id"], "retry")
        def retry(inv, actor, prompt, cwd):
            self.assertEqual((actor, inv.timeout), ("slow", 300))
            return "补充"
        done = self.finish(turn, retry)
        self.assertEqual(done["status"], "done")
        self.assertEqual([m["body"] for m in done["messages"][1:]], ["第一条", "补充"])


if __name__ == "__main__":
    unittest.main()
