"""File selection and publication across overlapping turns, using a disposable room database."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from discussion import Schedule
from errors import Problem
from handoff import Document
from repositories.room_repository import RoomRepository


class FileConsistency(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "rooms.sqlite3"
        self.repo = RoomRepository(self.path)
        self.addCleanup(self.repo.db.close)
        self.files = self.repo.files
        self.room = self.repo.create_room("init", "review", root.name)["id"]

    def submit(self, token, schedule=None, items=None, merge=False):
        plan = schedule or Schedule([], "note")
        row, _ = self.repo.submit(self.room, "", token, "you", token, plan.actors, plan,
                                  False, token, items, merge)
        return row["id"]

    def finish(self, turn_id, plan, delivery=None):
        self.repo.finish_speaker(self.room, turn_id, "alpha", "done", "", "", 1, "done", plan, "",
                                 delivery=delivery, input_file_ids=[])

    def test_pending_publications_reserve_names_until_an_explicit_reselection(self):
        plan = Schedule(["alpha", "beta"], "poll", summarize="alpha", output="Report.md")
        turn = self.submit("review", plan)
        for phase in ("queued", "running"):
            if phase == "running":
                self.repo.start(turn, plan)
            for name in ("report.md", "REPORT.MD/file", "results/alpha", "results/beta/report.md"):
                with self.subTest(phase=phase, name=name):
                    with self.assertRaises(Problem) as error:
                        self.submit("share", items=[Document(name, b"share")], merge=True)
                    self.assertEqual(error.exception.code, "file_conflict")
            self.assertEqual(self.repo.turn_row(turn)["status"], phase)
            self.assertEqual(self.repo.message_count(self.room), 1)
            self.assertFalse(self.files.page(self.room, 10, None)["files"])
        self.submit("share", items=[Document("report.md", b"fresh")])
        self.submit("more", items=[Document("results/alpha", b"new scope")], merge=True)

    def test_late_conflict_rolls_back_the_reply_and_delivery_together(self):
        plan = Schedule(["alpha"], "direct", output="Report.md")
        turn = self.submit("review", plan)
        self.repo.start(turn, plan)
        # Simulate a conflicting share accepted by an earlier version of the service.
        share = self.submit("share")
        with self.repo.db:
            self.files.attach(self.room, self.repo.messages(share)[0]["id"], [Document("report.md", b"share")])
        with self.assertRaises(Problem) as error:
            self.finish(turn, plan, Document("Report.md", b"new"))
        self.assertEqual(error.exception.code, "file_conflict")
        self.assertEqual(len(self.repo.messages(turn)), 1)
        self.assertEqual(self.repo.turn_row(turn)["step"], 0)
        self.assertEqual(self.repo.db.execute("SELECT COUNT(*) FROM file_contents").fetchone()[0], 1)
        self.submit("reset", items=[Document("report.md", b"selected")])
        selected = self.files.current_ids(self.room)
        self.finish(turn, plan, Document("Report.md", b"new"))
        self.assertEqual(self.files.current_ids(self.room), selected)

    def test_retry_cannot_reserve_a_path_that_is_now_a_directory(self):
        plan = Schedule(["alpha"], "direct", output="report")
        turn = self.submit("review", plan)
        self.repo.start(turn, plan)
        self.repo.set_status(turn, "failed", "timeout")
        self.submit("share", items=[Document("report/result.md", b"new")], merge=True)
        with self.assertRaises(Problem) as error:
            self.repo.set_status(turn, "queued")
        self.assertEqual(error.exception.code, "file_conflict")
        failed = self.repo.turn_row(turn)
        self.assertEqual((failed["status"], failed["error"]), ("failed", "timeout"))
        self.submit("reset", items=[])
        self.repo.set_status(turn, "queued")
        self.assertEqual(self.repo.turn_row(turn)["status"], "queued")

    def test_inheritance_uses_attachment_order_not_publication_order(self):
        plan = Schedule(["alpha"], "direct", output="a.md")
        turn = self.submit("review", plan, [Document("b.md", b"first")])
        self.repo.start(turn, plan)
        edit = self.submit("share", items=[Document("a.md", b"user")], merge=True)
        a = self.repo.messages(edit)[0]["files"][0]["id"]
        b = self.repo.messages(turn)[0]["files"][0]["id"]
        self.finish(turn, plan, Document("a.md", b"assistant"))
        self.assertEqual(self.files.current_ids(self.room), [a, b])
        other = self.repo.messages(turn)[1]["files"][0]["id"]
        self.submit("pin", items=[other])
        self.assertEqual(self.files.current_ids(self.room), [other])
        self.submit("re-pin", items=[a], merge=True)
        self.assertEqual(self.files.current_ids(self.room), [a])

    def test_cleared_scope_survives_followup_and_frozen_retry(self):
        initial = self.submit("initial")
        self.assertFalse(self.files.cleared(self.room, initial))
        plan = Schedule(["alpha"], "direct", output="a.md")
        turn = self.submit("clear", plan, [])
        self.assertTrue(self.files.cleared(self.room, turn))
        self.repo.start(turn, plan)
        self.repo.set_status(turn, "failed")
        follow = Schedule(["alpha"], "direct")
        later = self.submit("follow", follow)
        self.repo.start(later, follow)
        self.assertTrue(self.files.cleared(self.room, later))
        self.repo.set_status(later, "failed")
        self.repo.start(turn, plan)
        self.finish(turn, plan, Document("a.md", b"late"))
        self.repo.start(later, follow)
        self.assertTrue(self.files.cleared(self.room, later))
        self.assertFalse(self.files.cleared(self.room, self.submit("next")))
        self.assertFalse(self.files.cleared(self.room, initial))

    def test_legacy_conflicts_do_not_prevent_loading_or_reselection(self):
        self.submit("first", items=[Document("a.md", b"one")])
        turn = self.submit("late")
        with self.repo.db:
            self.files.attach(self.room, self.repo.messages(turn)[0]["id"], [Document("A.md", b"two")])
        self.assertEqual(len(self.files.current_ids(self.room)), 2)
        self.submit("clean", items=[])
        self.assertEqual(self.files.current_ids(self.room), [])
        self.assertEqual(len(self.files.page(self.room, 10, None)["files"]), 2)

    def test_only_unchanged_explicit_parent_chains_inherit_excerpt_provenance(self):
        plan = Schedule(["alpha"], "direct", output="review.md")
        turn = self.submit("review", plan)
        self.repo.start(turn, plan)
        self.repo.finish_speaker(self.room, turn, "alpha", "done", "", "", 1, "done", plan, "",
                                 delivery=Document("review.md", b"summary"),
                                 input_notice={"mode": "text", "partial": [{"path": "private.md"}], "denied": ""})
        original = self.files.current_ids(self.room)[0]

        def publish(token, parent=None, content=b"summary"):
            self.submit(token, items=[Document("review.md", content, parent)])
            return self.files.current_ids(self.room)[0]

        copy = publish("copy", original)
        publish("changed", copy, b"rechecked")
        publish("upload")
        branch = publish("branch", copy)
        publish("reverted", original)

        def verify(repo):
            files = repo.files.page(self.room, 10, None)["files"]
            self.assertEqual([f.get("based_on_excerpts") for f in reversed(files)],
                             [True, True, None, None, True, True])
            self.assertEqual(repo.files.metadata(self.room, branch)["parent_id"], copy)
            self.assertNotIn("private.md", str(files))
            self.assertFalse(repo.db.execute("PRAGMA foreign_key_check").fetchall())

        verify(self.repo)
        if sqlite3.sqlite_version_info >= (3, 35):
            # Simulate a pre-upgrade file table with existing branches and deduplicated bytes.
            self.repo.db.execute("ALTER TABLE room_files DROP COLUMN based_on_excerpts")
            self.repo.db.close()
            for _ in range(2):
                reopened = RoomRepository(self.path)
                try:
                    verify(reopened)
                finally:
                    reopened.db.close()

    def test_known_empty_inputs_are_distinct_from_missing_history(self):
        plan = Schedule(["alpha"], "direct")
        turn = self.submit("review", plan)
        self.repo.start(turn, plan)
        self.finish(turn, plan)
        for messages in (self.repo.messages(turn), self.repo.room_history(self.room)[0][0][1],
                         self.repo.message_page(self.room, 10, None)[0]):
            self.assertNotIn("input_file_ids", messages[0])
            self.assertEqual(messages[1]["input_file_ids"], [])


if __name__ == "__main__":
    unittest.main()
