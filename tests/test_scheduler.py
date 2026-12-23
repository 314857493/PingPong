"""Exercise real cross-room scheduling with controlled local replies."""

import json
import queue
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rooms
from discussion import PARALLELISM


class GlobalScheduling(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        with patch.object(rooms, "DATA", root), patch.object(rooms, "private_dir", return_value=root):
            self.hub = rooms.Rooms()
        self.addCleanup(self.hub.db.close)
        self.addCleanup(self.hub.shutdown)
        for name in ("a", "b", "c", "d"):
            self.hub.registry.register(name, name, ["/bin/echo", name])

    def submit(self, key, members=("a", "b", "c", "d"), **more):
        return self.hub.submit({"message": f"请各自给意见 {key}", "participants": list(members),
                                "request_id": key, **more})

    def test_partial_failure_wakes_waiter_while_the_other_speaker_continues(self):
        ready, fail, finish = threading.Event(), threading.Event(), threading.Event()
        calls = []

        def reply(inv, actor, prompt, cwd):
            calls.append(actor)
            if actor == "b":
                ready.set()
                finish.wait(5)
            elif calls.count("a") == 1:
                fail.wait(5)
                raise RuntimeError("模拟失败")
            return "来自 " + actor

        def connected():
            # Release the failing CLI only once the long poll has taken its snapshot.
            fail.set()
            return False

        with patch.object(rooms.Invocation, "run", reply):
            turn = self.submit("partial", ["a", "b"])
            try:
                self.assertTrue(ready.wait(2))
                partial = self.hub.turn(turn["id"], 3, disconnected=connected)
                self.assertEqual(partial["status"], "running")
                self.assertEqual(partial["speakers"], ["b"])
                self.assertIn("a · 模拟失败", partial["error"])
            finally:
                fail.set()
                finish.set()
            failed = self.hub.turn(turn["id"], 2)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["messages"][-1]["body"], "来自 b")
            self.hub.change_turn(turn["id"], "retry")
            done = self.hub.turn(turn["id"], 2)
        self.assertEqual(done["status"], "done")
        self.assertFalse(done["error"])
        self.assertCountEqual(calls, ["a", "a", "b"])

    def test_database_lock_preserves_all_completed_answers_and_workers(self):
        hub = self.hub
        hub.db.execute("PRAGMA busy_timeout=25")
        other = sqlite3.connect(hub.db.execute("PRAGMA database_list").fetchone()["file"])
        started = threading.Barrier(PARALLELISM + 1)
        finish, busy = threading.Event(), threading.Event()
        calls = []
        original = hub.repo.finish_speaker

        def persist(*args):
            try:
                return original(*args)
            except sqlite3.OperationalError:
                busy.set()
                raise

        def reply(inv, actor, prompt, cwd):
            calls.append(actor)
            started.wait(3)
            finish.wait(3)
            return "唯一答复"

        with patch.object(rooms.Invocation, "run", reply), patch.object(hub.repo, "finish_speaker", persist):
            try:
                turns = [self.submit(str(i), ["a"]) for i in range(PARALLELISM)]
                started.wait(3)
                other.execute("BEGIN IMMEDIATE")
                finish.set()
                self.assertTrue(busy.wait(2))
            finally:
                finish.set()
                other.close()
            for turn in turns:
                result = hub.turn(turn["id"], 2)
                self.assertEqual(result["status"], "done")
                self.assertEqual([m["body"] for m in result["messages"][1:]], ["唯一答复"])
        self.assertEqual(len(calls), PARALLELISM)
        self.assertEqual(sum(t.is_alive() for t in hub.scheduler.threads), PARALLELISM)
        more = self.submit("more", ["b"], actor="a", room_id=turns[0]["room_id"])
        self.assertEqual(hub.turn(more["id"], 2)["status"], "done")

    def test_start_contention_never_launches_twice_or_loses_a_room(self):
        hub = self.hub
        with patch.object(hub, "schedule"):
            turn = self.submit("start", ["a"])
        original = hub.repo.start
        attempts = []

        def start(*args):
            attempts.append(args[0])
            if len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")
            return original(*args)

        with patch.object(hub.repo, "start", start), patch.object(rooms.Invocation, "run", return_value="完成") as run:
            hub.resume_queues()
            self.assertEqual(hub.turn(turn["id"], 2)["status"], "done")
            run.assert_called_once()
        self.assertEqual(len(attempts), 2)
        self.assertFalse(hub.scheduler.batches)

    def test_preparing_a_file_job_retries_a_locked_read_without_consuming_a_speaker(self):
        hub = self.hub
        hub.scheduler.limit = 1
        for method in ("cleared", "content"):
            original = getattr(hub.repo.files, method)
            attempts = []

            def query(*args):
                attempts.append(args)
                if len(attempts) == 1:
                    raise sqlite3.OperationalError("database is locked")
                return original(*args)

            def reply(inv, actor, prompt, cwd):
                return Path(cwd, "in", "input.md").read_text()

            with self.subTest(method=method), patch.object(hub.repo.files, method, query), \
                    patch.object(rooms.Invocation, "run", autospec=True, side_effect=reply) as run:
                turn = self.submit(method, ["a"], files=[{"path": "input.md", "content": "pinned"}])
                result = hub.turn(turn["id"], 3)
                self.assertEqual(result["status"], "done", result["error"])
                self.assertEqual(result["messages"][-1]["body"], "pinned")
                self.assertEqual(len(attempts), 2)
                run.assert_called_once()

    def test_stopping_during_a_locked_input_read_frees_the_only_slot(self):
        hub = self.hub
        hub.scheduler.limit = 1
        blocked = threading.Event()

        def locked(meta):
            blocked.set()
            raise sqlite3.OperationalError("database is locked")

        with patch.object(hub.repo.files, "content", locked), \
                patch.object(rooms.Invocation, "run", return_value="next") as run:
            first = self.submit("blocked", ["a"], files=[{"path": "in.md", "content": "text"}])
            self.assertTrue(blocked.wait(2))
            hub.change_turn(first["id"], "stop")
            second = self.submit("new", ["c"])
            self.assertEqual(hub.turn(second["id"], 2)["status"], "done")
            self.assertEqual(hub.turn(first["id"])["status"], "stopped")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], "c")

    def test_lock_between_turns_cannot_strand_a_queued_followup_or_repeat_the_answer(self):
        hub = self.hub
        hub.scheduler.limit = 1
        original = hub.repo.next_turn
        locked, calls = threading.Event(), []

        def next_turn(room):
            if calls and not locked.is_set():
                locked.set()
                raise sqlite3.OperationalError("database is locked")
            return original(room)

        def reply(inv, actor, prompt, cwd):
            calls.append(actor)
            return actor

        with patch.object(hub.repo, "next_turn", next_turn), patch.object(rooms.Invocation, "run", reply):
            with hub.changed:
                first = self.submit("first", ["a"], actor="b")
                second = self.submit("second", ["c"], actor="b", room_id=first["room_id"])
            self.assertTrue(locked.wait(2))
            for turn in (first, second):
                self.assertEqual(hub.turn(turn["id"], 2)["status"], "done")
        self.assertEqual(calls, ["a", "c"])

    def test_failed_save_releases_the_room_and_keeps_workers_available(self):
        hub = self.hub
        with self.assertLogs(level="ERROR"), patch.object(
                hub.repo, "finish_speaker", side_effect=sqlite3.OperationalError("disk I/O error")):
            failed = self.submit("write", ["b"])
            result = hub.turn(failed["id"], 3)
            self.assertEqual((result["status"], result["step"]), ("failed", 0))
        self.assertFalse(hub.drafts)
        self.assertFalse(hub.scheduler.batches)
        self.assertEqual(sum(t.is_alive() for t in hub.scheduler.threads), PARALLELISM)
        other = self.submit("next", ["c"])
        hub.change_turn(failed["id"], "retry")
        for turn in (failed, other):
            result = hub.turn(turn["id"], 3)
            self.assertEqual((result["status"], len(result["messages"])), ("done", 2))

    def test_busy_failure_write_keeps_reason_and_runs_the_next_turn(self):
        hub = self.hub
        hub.scheduler.limit = 1
        hub.db.execute("PRAGMA busy_timeout=25")
        other = sqlite3.connect(hub.db.execute("PRAGMA database_list").fetchone()["file"], check_same_thread=False)
        inputs, set_status = hub.repo.files.inputs, hub.repo.set_status
        locked = threading.Event()
        error = "本轮核验所引用的文件版本不可用。"

        def prepare(*args, **options):
            if not locked.is_set():
                other.execute("BEGIN IMMEDIATE")
                raise rooms.Problem(error)
            return inputs(*args, **options)

        def save(*args):
            try:
                return set_status(*args)
            except sqlite3.OperationalError:
                locked.set()
                raise

        with self.assertLogs(level="ERROR"), patch.object(hub.repo.files, "inputs", prepare), \
                patch.object(hub.repo, "set_status", save), patch.object(rooms.Invocation, "run", return_value="完成") as run:
            try:
                with hub.changed:
                    first = self.submit("first", ["b"], actor="a")
                    second = self.submit("second", ["c"], actor="a", room_id=first["room_id"])
                self.assertTrue(locked.wait(2))
            finally:
                other.close()
            failed = hub.turn(first["id"], 2)
            self.assertEqual((failed["status"], failed["step"], failed["error"]), ("failed", 0, error))
            self.assertEqual(hub.turn(second["id"], 2)["status"], "done")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], "c")

    def test_pending_failure_does_not_block_other_rooms_or_override_a_stop_and_retry(self):
        hub = self.hub
        hub.scheduler.limit = 1
        for retry in (False, True):
            blocked = threading.Event()
            finish, set_status = hub.repo.finish_speaker, hub.repo.set_status

            def persist(*args):
                if not blocked.is_set():
                    raise rooms.Problem("模拟发布失败")
                return finish(*args)

            def save(turn, status, *args):
                if status == "failed":
                    blocked.set()
                    raise sqlite3.OperationalError("database is locked")
                return set_status(turn, status, *args)

            with self.subTest(retry=retry), self.assertLogs(level="ERROR"), \
                    patch.object(hub.repo, "set_status", save), patch.object(hub.repo, "finish_speaker", persist):
                failed = self.submit(f"failed-{retry}", ["b"])
                self.assertTrue(blocked.wait(2))
                next_turn = self.submit(f"next-{retry}", ["d"], actor="a", room_id=failed["room_id"])
                other = self.submit(f"other-{retry}", ["c"])
                self.assertEqual(hub.turn(other["id"], 2)["status"], "done")
                self.assertEqual(hub.turn(next_turn["id"])["status"], "queued")
                with hub.changed:
                    hub.change_turn(failed["id"], "stop")
                    if retry:
                        hub.change_turn(failed["id"], "retry")
            result = hub.turn(failed["id"], 2)
            self.assertEqual(result["status"], "done" if retry else "stopped")
            self.assertEqual(len(result["messages"]), 2 if retry else 1)
            self.assertEqual(hub.turn(next_turn["id"], 2)["status"], "done")

    def test_late_poll_reply_cannot_commit_or_displace_pending_failure(self):
        hub = self.hub
        both, blocked, release = threading.Barrier(2), threading.Event(), threading.Event()
        set_status = hub.repo.set_status
        calls = []

        def reply(inv, actor, prompt, cwd):
            both.wait(3)
            if actor == "b":
                blocked.wait(3)
                inv.progress("迟到草稿", "")
            return actor

        def persist(*args):
            calls.append(args[2])
            raise rooms.Problem("发布失败")

        def save(*args):
            if not release.is_set():
                blocked.set()
                raise sqlite3.OperationalError("database is locked")
            return set_status(*args)

        with self.assertLogs(level="ERROR"), patch.object(rooms.Invocation, "run", reply), \
                patch.object(hub.repo, "finish_speaker", persist), patch.object(hub.repo, "set_status", save):
            turn = self.submit("poll", ["a", "b"])
            try:
                self.assertTrue(blocked.wait(2))
                with hub.changed:
                    self.assertTrue(hub.changed.wait_for(lambda: turn["room_id"] not in hub.scheduler.batches, 2))
            finally:
                release.set()
            failed = hub.turn(turn["id"], 2)
            self.assertEqual((failed["status"], failed["error"]), ("failed", "发布失败"))
            self.assertEqual(len(failed["messages"]), 1)
            self.assertEqual(calls, ["a"])
            self.assertFalse(hub.drafts)

    def test_shutdown_with_pending_failure_defers_recovery_to_reopen(self):
        hub = self.hub
        hub.scheduler.limit = 1
        database = hub.db.execute("PRAGMA database_list").fetchone()["file"]
        hub.db.execute("PRAGMA busy_timeout=25")
        other = sqlite3.connect(database, check_same_thread=False)
        blocked = threading.Event()

        def prepare(*args, **options):
            other.execute("BEGIN IMMEDIATE")
            blocked.set()
            raise rooms.Problem("文件版本不可用")

        try:
            with self.assertLogs(level="ERROR"), patch.object(hub.repo.files, "inputs", prepare):
                turn = self.submit("shutdown", ["a"])
                self.assertTrue(blocked.wait(2))
                hub.shutdown()
        finally:
            other.close()
        self.assertFalse(hub.scheduler.ready)
        self.assertFalse(any(t.is_alive() for t in hub.scheduler.threads))
        reopened = type(hub.repo)(database)
        try:
            self.assertEqual(reopened.turn_row(turn["id"])["status"], "failed")
        finally:
            reopened.db.close()

    def test_poll_and_summary_ignore_late_replies_to_previous_turns(self):
        hub = self.hub
        with hub.changed:
            old = self.submit("old", ["d"])
            hub.change_turn(old["id"], "stop")
        inputs = {}
        started = threading.Barrier(PARALLELISM + 1)
        release = threading.Event()

        def reply(inv, actor, prompt, cwd):
            log = json.loads(prompt.split("以下为讨论记录，按先后排列。\n")[1])
            texts = [m["内容"] for m in log]
            if texts[-1].endswith("old"):
                return "迟到的答复"
            summary = "给出结论" in prompt
            inputs["summary" if summary else actor] = texts
            if not summary and actor != "d":
                started.wait(3)
                release.wait(3)
            return "独立意见" + actor

        with patch.object(rooms.Invocation, "run", reply):
            poll = self.submit("poll，最后总结", room_id=old["room_id"])
            try:
                started.wait(3)
                hub.change_turn(old["id"], "retry")
            finally:
                release.set()
            self.assertEqual(hub.turn(poll["id"], 3)["status"], "done")
            self.assertEqual(hub.turn(old["id"], 3)["status"], "done")
        self.assertEqual(inputs["a"], inputs["d"])
        self.assertNotIn("迟到的答复", inputs["summary"])
        self.assertIn("独立意见d", inputs["summary"])

    def test_bounded_round_robin_across_rooms_and_cancellation_before_launch(self):
        started = queue.Queue()
        gate = threading.Event()
        lock = threading.Lock()
        count = peak = 0
        seen = []

        def reply(inv, actor, prompt, cwd):
            nonlocal count, peak
            key = json.loads(prompt.split("以下为讨论记录，按先后排列。\n")[1])[-1]["内容"].split()[-1]
            with lock:
                count += 1
                peak = max(count, peak)
                seen.append((key, actor))
            started.put((key, actor, inv.timeout))
            gate.wait(5)
            with lock:
                count -= 1
            return actor

        with patch.object(rooms.Invocation, "run", reply):
            try:
                # All rooms become eligible at the same instant, as on service restart.
                with self.hub.changed:
                    turns = [self.submit(str(i)) for i in range(10)]
                front = [started.get(timeout=3) for _ in range(PARALLELISM)]
                self.assertEqual(sorted(front), [(str(i), "a", 300) for i in range(PARALLELISM)])
                self.assertEqual(len(self.hub.scheduler.threads), PARALLELISM)
                for i, turn in enumerate(turns):
                    current = self.hub.turn(turn["id"])
                    self.assertEqual(current["status"], "running" if i < PARALLELISM else "queued")
                    if i < PARALLELISM:
                        self.assertEqual(current["speakers"], ["a"])
                self.hub.change_turn(turns[-1]["id"], "stop")
            finally:
                gate.set()
            for turn in turns[:-1]:
                result = self.hub.turn(turn["id"], 4)
                self.assertEqual(result["status"], "done")
                self.assertCountEqual([r["actor"] for r in result["messages"][1:]], list("abcd"))
        self.assertEqual(peak, PARALLELISM)
        self.assertEqual(len(seen), 36)
        self.assertNotIn("9", [key for key, _ in seen])
        self.assertEqual(self.hub.turn(turns[-1]["id"])["status"], "stopped")

    def test_stop_and_retry_while_workers_are_still_exiting(self):
        first = threading.Event()
        release = threading.Event()
        started = []

        def reply(inv, actor, prompt, cwd):
            started.append(inv)
            if len(started) == 1:
                inv.progress("旧稿", "")
                first.set()
                release.wait(4)
                inv.progress("被丢弃的旧稿", "")
                return "旧答复"
            return "重试成功"

        with patch.object(rooms.Invocation, "run", reply):
            turn = self.submit("q", ["a"])
            try:
                self.assertTrue(first.wait(2))
                self.hub.change_turn(turn["id"], "stop")
                self.assertTrue(started[0].cancelled)
                self.assertFalse(self.hub.drafts)
                self.assertEqual(self.hub.change_turn(turn["id"], "retry")["status"], "queued")
            finally:
                release.set()
            result = self.hub.turn(turn["id"], 3)
        self.assertEqual(len(started), 2)
        self.assertEqual([r["body"] for r in result["messages"][1:]], ["重试成功"])
        self.assertFalse(self.hub.drafts)

    def test_a_poll_waiting_for_its_next_slot_can_be_stopped_and_resumed(self):
        self.hub.scheduler.limit = 1
        blocked, release = threading.Event(), threading.Event()
        seen = []

        def reply(inv, actor, prompt, cwd):
            seen.append(actor)
            if actor == "d":
                blocked.set()
                release.wait(4)
            return actor

        with patch.object(rooms.Invocation, "run", reply):
            with self.hub.changed:
                poll = self.submit("poll", ["a", "b", "c"])
                other = self.submit("other", ["d"])
            try:
                self.assertTrue(blocked.wait(2))
                self.assertEqual(seen, ["a", "d"])
                self.assertEqual(self.hub.turn(poll["id"])["status"], "queued")
                self.hub.change_turn(poll["id"], "stop")
                self.hub.change_turn(poll["id"], "retry")
            finally:
                release.set()
            self.assertEqual(self.hub.turn(poll["id"], 3)["status"], "done")
            self.assertEqual(self.hub.turn(other["id"])["status"], "done")
        self.assertEqual(seen, ["a", "d", "b", "c"])

    def test_removal_and_replacement_while_waiting_for_global_slot(self):
        self.hub.scheduler.limit = 1
        first, release = threading.Event(), threading.Event()
        original = rooms.Invocation.run
        started = []

        def reply(inv, actor, prompt, cwd):
            started.append(actor)
            if actor == "a":
                first.set()
                release.wait(4)
            return original(inv, actor, prompt, cwd)

        with patch.object(rooms.Invocation, "run", reply):
            poll = self.submit("poll", ["a", "b", "c"])
            try:
                self.assertTrue(first.wait(2))
                with self.hub.changed:
                    self.hub.registry.remove("a")
                    self.hub.registry.remove("b")
                    self.hub.registry.register("c", "替代", ["/bin/echo", "新命令"])
            finally:
                release.set()
            result = self.hub.turn(poll["id"], 3)
        self.assertEqual((started, result["status"]), (["a", "c"], "done"))
        self.assertEqual(result["participants"], ["a", "b", "c"])
        self.assertEqual([m["body"] for m in result["messages"][1:]], ["a", "新命令"])

    def test_legacy_crosscheck_recovers_public_opinions_but_not_passes(self):
        hub = self.hub
        hub.scheduler.limit = 1
        skip = "[[PP:PASS]]"
        for opinions, expected in ((["可上线", "仍有故障，不能上线"], ["c", "a"]), ([skip, skip], ["c"])):
            with self.subTest(opinions=opinions):
                with patch.object(rooms.Invocation, "run", side_effect=[*opinions, RuntimeError("中断")]):
                    turn = self.submit("legacy-" + opinions[0], ["a", "b", "c"],
                                       message="请各自评审，交叉核验，不要总结")
                    failed = hub.turn(turn["id"], 3)
                self.assertEqual((failed["status"], failed["step"]), ("failed", 2))
                with hub.changed, hub.db:
                    plan = json.loads(hub.repo.turn_row(turn["id"])["schedule"])
                    del plan["moderation"]["has_opinion"]  # Pre-upgrade schedule.
                    hub.db.execute("UPDATE turns SET schedule=? WHERE id=?", (json.dumps(plan), turn["id"]))
                with patch.object(rooms.Invocation, "run", return_value=skip) as run:
                    hub.change_turn(turn["id"], "retry")
                    done = hub.turn(turn["id"], 3)
                self.assertEqual(done["status"], "done")
                self.assertEqual([call.args[0] for call in run.call_args_list], expected)
                self.assertEqual(done["messages"], failed["messages"])
                with hub.changed:
                    saved = json.loads(hub.repo.turn_row(turn["id"])["schedule"])
                self.assertIs(saved["moderation"]["has_opinion"], opinions[0] != skip)

    def test_queued_work_recovers_without_duplicating_a_turn(self):
        with patch.object(self.hub, "schedule"):
            first = self.submit("first", ["b"], actor="a")
            second = self.submit("second", ["c"], actor="a", room_id=first["room_id"])
        self.hub.resume_queues()
        self.hub.resume_queues()
        for turn in [first, second]:
            saved = self.hub.turn(turn["id"], 3)
            self.assertEqual(saved["status"], "done")
            self.assertEqual(len(saved["messages"]), 2)
        self.assertFalse(self.hub.scheduler.batches)


if __name__ == "__main__":
    unittest.main()
