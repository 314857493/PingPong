"""Exercise the real room scheduler, message store and file jobs with scripted replies."""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import peer
import rooms
from adapters import PLAIN, Capabilities


QUESTION = "边界正好等于 20 时还有下一页吗？"
CONCLUSION = "多取一条判断是否还有下一页。"


def verify(turn, **changes):
    request = {"target": "codex", "question": QUESTION, "impact": "影响用户能否继续翻页",
               "message_ids": [m["id"] for m in turn["messages"][1:]], "file_ids": []}
    return "[[PP:VERIFY " + json.dumps({**request, **changes}, ensure_ascii=False) + "]]"


class Moderation(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(rooms, "DATA", root))
        stack.enter_context(patch.object(rooms, "private_dir", return_value=root))
        stack.enter_context(patch.dict(os.environ, HOME=str(root), PATH=str(root)))
        self.open_room_service()
        for name in ("agy", "codex", "cc", "dsh"):
            self.hub.registry.register(name, name, ["/bin/cat"])
        self.calls = []

    def open_room_service(self):
        self.hub = rooms.Rooms()
        self.hub.schedule = lambda room: None
        self.service = ExitStack()
        self.addCleanup(self.service.close)
        self.service.callback(self.hub.db.close)
        self.service.callback(self.hub.shutdown)

    def ask(self, text="讨论分页，最后总结", **options):
        return self.hub.submit({"message": text, "request_id": "q", "participants": ["agy", "codex"], **options})

    def finish(self, turn, answer, status="done"):
        def run(inv, actor, prompt, cwd):
            current = self.hub.turn(turn["id"])
            self.calls.append((current["stage"], actor))
            return answer(current, actor, prompt, Path(cwd))

        with patch.object(rooms.Invocation, "run", run):
            self.hub.work(turn["room_id"])
        done = self.hub.turn(turn["id"])
        self.assertEqual(done["status"], status, done)
        self.assertNotIn("[[PP:", json.dumps(done["messages"]))
        self.assertNotIn("[[PP:", json.dumps(peer.result_view(done)))
        return done

    def test_first_speaker_can_request_a_decision_without_an_extra_planning_call(self):
        def answer(state, actor, prompt, cwd):
            if state["stage"] == "first":
                return '先试多取一条。\n[[PP:INTENT {"decision":true}]]'
            if state["stage"] == "respond":
                return "同意，只需返回前 20 条。"
            return CONCLUSION

        turn = self.ask("哪种分页逻辑更适合？")
        done = self.finish(turn, answer)
        self.assertEqual(self.calls, [("first", "agy"), ("respond", "codex"), ("moderate", "agy")])
        self.assertEqual([m["body"] for m in done["messages"][1:]],
                         ["先试多取一条。", "同意，只需返回前 20 条。", CONCLUSION])
        self.assertTrue(done["summary"])
        self.assertEqual(peer.result_view(done)["reply"], CONCLUSION)
        self.assertEqual(self.ask("哪种分页逻辑更适合？"), done)

    def test_poll_is_independent_then_only_selected_evidence_reaches_verification(self):
        members = ["agy", "codex", "cc", "dsh"]
        prior = self.hub.submit({"request_id": "old", "note": True, "message": "上轮的无关资料"})
        background = "  @dsh 主持，依次发言，不总结。\n旧版页码从 0 开始。\n"
        turn = self.ask("请各自评审分页，互相质询，最后给出结论", participants=members, background=background,
                        room_id=prior["room_id"], files=[
            {"path": "page.py", "content": "rows = fetch(20)"},
            {"path": "notes.txt", "content": "unselected notes"},
        ])
        page_id = turn["messages"][0]["files"][0]["id"]
        opinions = {"agy": "多取可判定", "codex": "满页不充分", "cc": "关注稳定排序", "dsh": "建议统计总数"}
        prompts = {}
        manifests = {}

        def answer(state, actor, prompt, cwd):
            stage = state["stage"]
            prompts[stage, actor] = prompt
            if stage == "poll":
                return opinions[actor]
            if stage == "moderate":
                selected = [m["id"] for m in state["messages"] if m["actor"] in ("agy", "codex")]
                return verify(state, message_ids=selected, file_ids=[page_id])
            if stage == "verify":
                manifests[stage] = json.loads((cwd / "manifest.json").read_text())
                manifests["paths"] = [f.name for f in (cwd / "in").iterdir()]
                return "已核对恰好 20 条的情形。"
            return CONCLUSION

        done = self.finish(turn, answer)
        self.assertCountEqual(self.calls[:4], [("poll", member) for member in members])
        self.assertEqual(self.calls[4:], [("moderate", "agy"), ("verify", "codex"), ("close", "agy")])
        for prompt in prompts.values():
            records = json.loads(prompt.split("以下为讨论记录，按先后排列。\n")[1])
            self.assertEqual([m.get("背景") for m in records if "背景" in m], [background])
        for opinion in opinions.values():
            self.assertIn(opinion, prompts["moderate", "agy"])
            for member in members:
                self.assertNotIn(opinion, prompts["poll", member])
        check = prompts["verify", "codex"]
        for text in (QUESTION, turn["messages"][0]["body"], opinions["agy"], opinions["codex"]):
            self.assertIn(text, check)
        for text in (opinions["cc"], opinions["dsh"], "unselected notes", "上轮的无关资料"):
            self.assertNotIn(text, check)
        self.assertEqual([m["id"] for m in manifests["verify"]["files"]], [page_id])
        self.assertEqual(manifests["paths"], ["page.py"])
        self.assertEqual(done["messages"][-2]["input_file_ids"], [page_id])
        self.assertIn("已核对恰好 20 条的情形。", prompts["close", "agy"])
        self.assertTrue(done["summary"])
        self.assertEqual(peer.result_view(done)["reply"], CONCLUSION)

    def test_restricted_opinion_reaches_moderator_verifier_and_summary_receipt(self):
        turn = self.ask("请各自评审后核验分歧并总结", files=[{"path": "a", "content": "A" * 50000}])
        notice = {"mode": "text", "denied": "read_file",
                  "partial": [{"path": "a", "chars": 48000, "total_chars": 50000}]}
        seen = {}

        def answer(inv, actor, prompt, cwd):
            state = self.hub.turn(turn["id"])
            stage = state["stage"]
            if stage == "poll":
                if actor == "agy":
                    inv.input_notice = notice
                return actor + " 的意见"
            records = json.loads(prompt.split("以下为讨论记录，按先后排列。\n")[-1])
            seen[stage] = [m.get("材料限制") for m in records if m["内容"] == "agy 的意见"]
            if stage == "moderate":
                return verify(state, file_ids=[turn["messages"][0]["files"][0]["id"]])
            return "已核对" if stage == "verify" else CONCLUSION

        with patch.object(PLAIN, "capabilities", Capabilities(file_input=True)), \
                patch.object(rooms.Invocation, "run", answer):
            self.hub.work(turn["room_id"])
        done = self.hub.turn(turn["id"])
        self.assertEqual(done["status"], "done", done["error"])
        self.assertEqual(seen, {stage: [notice] for stage in ("moderate", "verify", "close")})
        limited = next(m for m in done["messages"] if m.get("input_notice"))
        self.assertNotIn("input_notice", done["messages"][-1])
        receipt = peer.result_view(done)
        self.assertEqual(receipt["reply"], CONCLUSION)
        self.assertEqual(receipt["input_notices"], [{"message_id": limited["id"], "from": "agy", **notice}])
        self.service.close()
        self.open_room_service()
        self.assertEqual(peer.result_view(self.hub.turn(turn["id"])), receipt)

    def test_pass_keeps_restrictions_across_poll_batches_and_restart_without_a_message(self):
        members = ["agy", "codex", "cc", "dsh"]
        turn = self.ask("请各自评审，不用总结", participants=members, files=[{"path": "a", "content": "A" * 50001}])
        file_id = turn["messages"][0]["files"][0]["id"]
        prompts = []

        def answer(state, actor, prompt, cwd):
            prompts.append(prompt)
            return "无可用意见\n[[PP:PASS]]"

        done = self.finish(turn, answer)
        self.assertEqual(len(done["messages"]), 1)
        self.assertEqual(len(prompts), 4)
        self.assertTrue(all("未公开发言" not in p for p in prompts))
        expected = [{"from": actor, "step": i, "input_file_ids": [file_id], "mode": "text", "denied": "",
                     "partial": [{"path": "a", "chars": 48000, "total_chars": 50001}]}
                    for i, actor in enumerate(done["actors"], 1)]
        self.assertEqual(done["input_notices"], expected)
        self.assertEqual(peer.result_view(done)["replies"], [])
        self.assertEqual(peer.result_view(done)["input_notices"], expected)
        self.service.close()
        self.open_room_service()
        restored, = self.hub.room(turn["room_id"])["turns"]
        self.assertEqual(restored, done)

    def test_private_check_and_pass_preserve_limits_but_only_selected_metadata_reaches_verifier(self):
        files = [{"path": "a.py", "content": "a" * 30000},
                 {"path": "other/hidden.py", "content": "b" * 50123}]
        turn = self.ask("请依次评审，交叉核验并总结", files=files)
        inputs = [f["id"] for f in turn["messages"][0]["files"]]
        notices = [{"path": item["path"], "chars": 24000, "total_chars": len(item["content"])} for item in files]
        notice = {"mode": "text", "denied": "read_file", "partial": notices}
        prompts = {}

        def answer(inv, actor, prompt, cwd):
            state = self.hub.turn(turn["id"])
            stage = state["stage"]
            prompts[stage] = prompt
            if stage in ("first", "respond", "moderate"):
                inv.input_notice = notice
            if stage == "first":
                return "[[PP:PASS]]"
            if stage == "respond":
                return "需要检查边界"
            if stage == "moderate":
                return verify(state, file_ids=inputs[:1])
            return "已核对" if stage == "verify" else CONCLUSION

        with patch.object(PLAIN, "capabilities", Capabilities(file_input=True)), \
                patch.object(rooms.Invocation, "run", answer):
            self.hub.work(turn["room_id"])
        done = self.hub.turn(turn["id"])
        self.assertEqual(done["status"], "done", done["error"])
        self.assertEqual([m["body"] for m in done["messages"][1:]], ["需要检查边界", "已核对", CONCLUSION])
        self.assertNotIn("[[PP:", json.dumps(done))
        self.assertNotIn("other/hidden.py", prompts["verify"])
        self.assertNotIn("50123", prompts["verify"])
        self.assertIn('"total_chars": 30000', prompts["verify"])
        self.assertIn('"其余节选文件数": 1', prompts["verify"])
        self.assertIn("other/hidden.py", prompts["close"])
        for stage in ("respond", "moderate", "close"):
            self.assertIn("未公开发言", prompts[stage])
        self.assertEqual(done["input_notices"], [
            {"from": "agy", "step": step, "input_file_ids": inputs, **notice} for step in (1, 3)])
        self.assertCountEqual(peer.result_view(done)["input_notices"], [
            *done["input_notices"], {"message_id": done["messages"][1]["id"], "from": "codex", **notice}])

    def test_crosscheck_without_summary_does_not_append_a_conclusion(self):
        def answer(state, actor, prompt, cwd):
            if state["stage"] == "poll":
                if actor == "agy":
                    return '应补充边界测试。\n[[PP:INTENT {"decision":false,"independent":true,"crosscheck":true}]]'
                return "已覆盖所有边界。"
            if state["stage"] == "moderate":
                return verify(state)
            return "确实缺少恰好满页的用例。"

        turn = self.ask("请各自独立评审，互相质询，不要总结")
        done = self.finish(turn, answer)
        self.assertEqual(self.calls[2:], [("moderate", "agy"), ("verify", "codex")])
        self.assertFalse(done["summary"])
        self.assertEqual(peer.result_view(done)["replies"][-1]["reply"], "确实缺少恰好满页的用例。")

    def test_empty_file_selection_never_falls_back_to_the_room_workspace(self):
        project = self.hub.empty_workspace.parent / "original"
        project.mkdir()
        (project / "page.py").write_text("project copy")
        for index, files in enumerate(([], [{"path": "page.py", "content": "room copy"}])):
            with self.subTest(attachments=len(files)):
                turn = self.ask(request_id=str(index), workspace=str(project), files=files)
                evidence = {}

                def answer(state, actor, prompt, cwd):
                    if state["stage"] == "moderate":
                        return verify(state, file_ids=[])
                    if state["stage"] == "verify":
                        evidence["cwd"], evidence["prompt"] = cwd, prompt
                        if (cwd / "manifest.json").exists():
                            evidence["files"] = json.loads((cwd / "manifest.json").read_text())["files"]
                            evidence["inputs"] = list((cwd / "in").iterdir())
                    return actor

                done = self.finish(turn, answer)
                self.assertNotEqual(evidence["cwd"], project)
                self.assertNotIn(str(project), evidence["prompt"])
                self.assertNotIn("room copy", evidence["prompt"])
                self.assertEqual(evidence["files"], [])
                self.assertEqual(evidence["inputs"], [])
                self.assertEqual(done["messages"][-2]["input_file_ids"], [])

    def test_invalid_verification_cannot_expand_membership_or_read_old_inputs(self):
        old = self.hub.submit({"request_id": "old", "note": True, "message": "旧版",
                               "files": [{"path": "page.py", "content": "old"}]})
        prior = old["messages"][0]
        for index, change in enumerate(({"target": "cc"}, {"message_ids": [prior["id"]]},
                                        {"file_ids": [prior["files"][0]["id"]]})):
            with self.subTest(change=change):
                self.calls.clear()
                turn = self.ask(request_id=str(index), room_id=old["room_id"],
                                files=[{"path": "page.py", "content": "new"}])

                def answer(state, actor, prompt, cwd):
                    if state["stage"] == "moderate":
                        return verify(state, **change)
                    return CONCLUSION if state["stage"] == "close" else "意见来自 " + actor

                done = self.finish(turn, answer)
                self.assertEqual(self.calls, [("first", "agy"), ("respond", "codex"),
                                              ("moderate", "agy"), ("close", "agy")])
                self.assertTrue(done["summary"])
                self.assertEqual(peer.result_view(done)["reply"], CONCLUSION)

    def test_verification_retry_after_reopen_keeps_progress_and_pinned_version(self):
        turn = self.ask(files=[{"path": "page.py", "content": "before"}])
        first = turn["messages"][0]["files"][0]
        inputs = []

        def answer(state, actor, prompt, cwd):
            if state["stage"] == "moderate":
                return verify(state, file_ids=[first["id"]])
            if state["stage"] == "verify":
                inputs.append(((cwd / "in" / "page.py").read_text(), prompt))
                if len(inputs) == 1:
                    raise RuntimeError("核验中断")
                return "核验完毕。"
            return CONCLUSION if state["stage"] == "close" else "建议来自 " + actor

        failed = self.finish(turn, answer, "failed")
        self.assertIn("核验中断", failed["error"])
        self.hub.submit({"room_id": turn["room_id"], "request_id": "edit", "note": True, "message": "后来修订",
                         "add_files": [{"path": "page.py", "content": "after", "parent_id": first["id"]}]})
        self.service.close()
        self.open_room_service()
        self.hub.change_turn(turn["id"], "retry")
        done = self.finish(turn, answer)
        self.assertEqual(self.calls, [("first", "agy"), ("respond", "codex"), ("moderate", "agy"),
                                      ("verify", "codex"), ("verify", "codex"), ("close", "agy")])
        for content, prompt in inputs:
            self.assertEqual(content, "before")
            self.assertIn(QUESTION, prompt)
            self.assertNotIn("后来修订", prompt)
        self.assertEqual(done["messages"][:len(failed["messages"])], failed["messages"])
        self.assertTrue(done["summary"])

    def test_missing_verification_and_conclusion_retry_only_the_unfinished_stage(self):
        turn = self.ask()

        def answer(state, actor, prompt, cwd):
            stage = state["stage"]
            if stage == "moderate":
                return verify(state)
            if stage == "verify":
                return "[[PP:PASS]]" if self.calls.count((stage, actor)) == 1 else "已核验。"
            if stage == "close":
                # An attempted second delegation cannot substitute for the requested conclusion.
                return verify(state) if self.calls.count((stage, actor)) == 1 else CONCLUSION
            return actor

        for stage, last in (("verify", "codex"), ("close", "已核验。")):
            failed = self.finish(turn, answer, "failed")
            self.assertFalse(failed["summary"])
            self.assertEqual(failed["messages"][-1]["body"], last)
            resumed = self.hub.change_turn(turn["id"], "retry")
            self.assertEqual(resumed["stage"], stage)
        done = self.finish(turn, answer)
        self.assertEqual([stage for stage, _ in self.calls],
                         ["first", "respond", "moderate", "verify", "verify", "close", "close"])
        self.assertEqual([m["body"] for m in done["messages"][1:]], ["agy", "codex", "已核验。", CONCLUSION])
        self.assertTrue(done["summary"])

    def test_busy_commit_reuses_the_moderators_decision(self):
        turn = self.ask()
        original = self.hub.repo.finish_speaker
        blocked = []

        def save(*args, **kwargs):
            if self.calls[-1][0] == "moderate" and not blocked:
                blocked.append(True)
                raise sqlite3.OperationalError("database is locked")
            return original(*args, **kwargs)

        def answer(state, actor, prompt, cwd):
            if state["stage"] == "moderate":
                return verify(state)
            return actor

        with patch.object(self.hub.repo, "finish_speaker", save):
            done = self.finish(turn, answer)
        self.assertTrue(blocked)
        self.assertEqual(self.calls[2:], [("moderate", "agy"), ("verify", "codex"), ("close", "agy")])
        self.assertTrue(done["summary"])

    def test_invalid_crosscheck_only_decision_is_retryable_and_pass_is_private(self):
        turn = self.ask("有分歧时互相质询，不要总结。")
        def invalid(state, actor, prompt, cwd):
            return verify(state, target="cc") if state["stage"] == "moderate" else "判断一致。"
        failed = self.finish(turn, invalid, "failed")
        self.assertEqual(failed["step"], 2)
        self.hub.change_turn(turn["id"], "retry")
        done = self.finish(turn, lambda *args: "[[PP:PASS]]")
        self.assertEqual(done["messages"], failed["messages"])
        self.assertFalse(done["summary"])
        self.assertEqual(self.calls[-2:], [("moderate", "agy")] * 2)

    def test_private_intent_alone_cannot_replace_an_opinion(self):
        turn = self.ask("有何看法？")
        failed = self.finish(turn, lambda *args: '[[PP:INTENT {"decision":true}]]', "failed")
        self.assertEqual(failed["step"], 0)
        self.hub.change_turn(turn["id"], "retry")
        done = self.finish(turn, lambda *args: "这是意见")
        self.assertEqual(done["actors"], ["agy", "codex"])
        self.assertFalse(done["summary"])

    def test_same_question_is_not_repeated_but_distinct_operators_matter(self):
        for index, operator in enumerate((">", ">=")):
            self.calls.clear()
            turn = self.ask(request_id=str(index))
            def answer(state, actor, prompt, cwd):
                if state["stage"] == "first":
                    return "rows > 20？\n[[PP:ASK codex]]"
                if state["stage"] == "moderate":
                    return verify(state, question=f"rows {operator} 20?")
                return "边界核对结果"
            done = self.finish(turn, answer)
            self.assertEqual(("verify", "codex") in self.calls, operator == ">=")
            self.assertTrue(done["summary"])

    def test_ask_and_verification_share_a_single_followup_budget(self):
        def answer(state, actor, prompt, cwd):
            if state["stage"] == "first":
                return "是否支持分页？\n[[PP:ASK codex]]"
            if state["stage"] == "followup" and actor == "codex":
                return "如何处理尾页？\n[[PP:ASK cc]]"
            if state["stage"] == "moderate":
                self.assertNotIn("[[PP:VERIFY", prompt)
                return verify(state)
            return "我的答复。"
        done = self.finish(self.ask(participants=["agy", "codex", "cc"]), answer)
        self.assertNotIn("verify", [stage for stage, _ in self.calls])
        self.assertTrue(done["summary"])

    def test_stop_discards_a_late_host_decision_and_streamed_control_line(self):
        turn = self.ask()
        room = turn["room_id"]
        ready, release = threading.Event(), threading.Event()

        def answer(inv, actor, prompt, cwd):
            state = self.hub.turn(turn["id"])
            self.calls.append((state["stage"], actor))
            if state["stage"] != "moderate":
                return actor
            decision = verify(state)
            inv.progress(decision[:-5], "")
            ready.set()
            release.wait(4)
            inv.progress(decision, "")
            return decision

        with patch.object(rooms.Invocation, "run", answer):
            self.hub.scheduler.schedule(room)
            try:
                self.assertTrue(ready.wait(3))
                snapshot = next(self.hub.events(room, limit=30))[1]
                active = snapshot["room"]["turns"][-1]
                self.assertEqual(active["stage"], "moderate")
                self.assertEqual(peer.result_view(active)["stage"], "moderate")
                self.assertFalse(snapshot["drafts"])
                self.hub.change_turn(turn["id"], "stop")
            finally:
                release.set()
            self.hub.work(room)
        stopped = self.hub.turn(turn["id"])
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual([m["actor"] for m in stopped["messages"]], ["you", "agy", "codex"])
        self.assertEqual(self.calls[2:], [("moderate", "agy")])
        self.assertFalse(self.hub.drafts)


if __name__ == "__main__":
    unittest.main()
