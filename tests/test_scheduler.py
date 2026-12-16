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
