"""Exercise attachment citations through temporary handoffs, persistence and follow-up turns."""

import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS.parent), str(TESTS)]
import peer
import rooms
import test_handoff
from file_references import FileReferences


CSV = {"path": "acceptance.csv", "content": "id,ok\n1,yes\n2,no\n3,yes\n"}


class CitationText(unittest.TestCase):
    def test_adjacent_chinese_prose_keeps_the_line_and_never_streams_a_run_directory(self):
        root = Path("/tmp/pingpong/run-12345678")
        refs = FileReferences(root, ["report.md"])
        source = root / "in/report.md"
        for text, expected in ((f"见{source}:4。", "见in/report.md:4。"),
                               (f"据 {source}:4可见问题。", "据 in/report.md:4可见问题。"),
                               (f"请参见{source.as_uri()}#L2-L4所述", "请参见in/report.md:2-4所述")):
            with self.subTest(text=text):
                self.assertEqual(refs.render(text), expected)
                for end in range(len(text) + 1):
                    self.assertNotIn("/tmp", refs.render(text[:end], streaming=True))
        for other in (f"/其他/见{source}:4", f"目录{source}:4", f"https://示例.中国{source}:4",
                      f"https://example.org/见{source}:4", f"https://example.org/?q=({source.as_uri()}#L4)",
                      f"/other/project@{source}", f"{source}副本", f"{source}:4.csv"):
            self.assertEqual(refs.render(other), other)

    def test_uri_escapes_and_fragments_are_not_literal_filename_characters(self):
        root = Path("/tmp/pingpong/run-12345678")
        special = ["a%20b.csv", "a.csv#L2", "a.csv?download"]
        refs = FileReferences(root, ["a.csv", *special])
        for name in special:
            source = root / "in" / name
            self.assertEqual(refs.render(str(source)), "in/" + name)
            self.assertEqual(refs.render(source.as_uri()), "in/" + name)
        self.assertEqual(refs.render(f"file://{root}/in/a.csv#L2"), "in/a.csv:2")
        for link in (f"file://{root}/in/a%20b.csv", f"file://{root}/in/a.csv?download"):
            self.assertEqual(refs.render(link), link)
        other = root / "project%20name"
        scoped = FileReferences(other, ["a.csv"])
        self.assertEqual(scoped.render((other / "in/a.csv").as_uri()), "in/a.csv")
        raw = f"file://{other}/in/a.csv"
        self.assertEqual(scoped.render(raw), raw)

    def test_link_can_split_at_any_point_in_a_url_or_line_range(self):
        root = Path("/tmp/a b/工作区/run-12345678")
        refs = FileReferences(root, ["acceptance.csv"])
        source = root / "in/acceptance.csv"
        link = f"检查 [验收表]({source.as_uri()}#L1-L4)。"
        for i in range(len(link) + 1):
            draft = refs.render(link[:i], streaming=True)
            self.assertNotIn("/tmp", draft)
        self.assertEqual(refs.render(link), "检查 验收表（in/acceptance.csv:1-4）。")
        self.assertEqual(refs.render(f"[{source}]({source.as_uri()})"), "in/acceptance.csv")

    def test_exact_inputs_and_independent_reports_keep_their_distinct_public_names(self):
        root = Path("/tmp/pingpong/run-12345678")
        refs = FileReferences(root, ["report.md", "a b.csv", "a%20b.csv"], "report.md", "results/alpha/report.md")
        self.assertEqual(refs.render(f"{root}/in/report.md:2 和 {root}/out/report.md:3"),
                         "in/report.md:2 和 out/results/alpha/report.md:3")
        self.assertEqual(refs.render(f"{root}/in/a%20b.csv"), "in/a%20b.csv")
        self.assertEqual(refs.render(f"file://{root}/in/a%20b.csv"), "in/a b.csv")
        for text in (f"{root}/in/report.md.bak", f"{root}/in/report.md/child", f"{root}/in/../out/report.md",
                     f"{root}/in/report.md?download", f"https://example.com{root}/in/report.md"):
            self.assertEqual(refs.render(text), text)
            self.assertEqual(refs.render(text, streaming=True), text)


class ReferenceDelivery(unittest.TestCase):
    def setUp(self):
        # Reuse the isolated service without inheriting or rediscovering its tests.
        self.room = test_handoff.RoomHandoffs()
        self.addCleanup(self.room.doCleanups)
        self.room.setUp()
        self.hub = self.room.hub

    def finish(self, turn):
        done = self.room.work(turn)
        self.assertEqual(done["status"], "done", done["error"])
        return done["messages"][-1]

    def test_links_and_bare_paths_are_portable_in_storage_receipts_and_the_next_prompt(self):
        self.room.script("alpha", """
source = Path("in/acceptance.csv").resolve()
other = Path("in/材料/验收 明细.csv").resolve()
assert source.is_file() and other.is_file()
print(f"查 [acceptance.csv]({source.as_uri()}#L1-L4)，复核 {source}:2。")
print(f"另见 [明细]({other.as_uri()}#L3)。")
""")
        turn = self.room.submit(target="alpha", files=[CSV, {**CSV, "path": "材料/验收 明细.csv"}])
        message = self.finish(turn)
        body = message["body"]
        stored, = self.hub.db.execute("SELECT body FROM messages WHERE id=?", (message["id"],)).fetchone()
        self.assertEqual(stored, body)
        self.assertEqual(peer.result_view(self.hub.turn(turn["id"]))["reply"], body)
        follow = self.room.submit(request_id="next", room_id=turn["room_id"], target="beta", message="再核对一下")
        prompts = []

        def review(inv, actor, prompt, cwd):
            prompts.append(prompt)
            return "已核对"

        with patch.object(rooms.Invocation, "run", review):
            self.finish(follow)
        prompt, = prompts
        for text in (body, prompt):
            self.assertIn("in/acceptance.csv:1-4", text)
            self.assertIn("in/acceptance.csv:2", text)
            self.assertIn("in/材料/验收 明细.csv:3", text)
            self.assertNotIn("file://", text)
            self.assertNotIn(str(self.room.root), text)

    def test_only_prose_references_to_the_staged_file_are_rewritten(self):
        preserved = []

        def review(inv, actor, prompt, cwd):
            source = Path(cwd) / "in/acceptance.csv"
            link = f"[acceptance.csv]({source.as_uri()}#L1-L4)"
            preserved.extend((f"```md\n{link}\n{source}:2\n```",
                              "[文档](https://example.org/in/acceptance.csv#L1-L4)",
                              "[其他项目](file:///other/project/in/acceptance.csv#L1-L4)"))
            return "\n".join([link, *preserved])

        with patch.object(rooms.Invocation, "run", review):
            body = self.finish(self.room.submit(target="alpha", files=[CSV]))["body"]
        self.assertIn("in/acceptance.csv:1-4", body.splitlines()[0])
        for example in preserved:
            self.assertIn(example, body)

    def test_replaying_a_previous_run_link_never_rebinds_it_to_a_new_version(self):
        first = self.room.submit(target="alpha", files=[CSV])
        links = []

        def quote(inv, actor, prompt, cwd):
            links.append(f"[acceptance.csv]({(Path(cwd) / 'in/acceptance.csv').as_uri()}#L2)")
            return " ".join(links)

        with patch.object(rooms.Invocation, "run", quote):
            prior = self.finish(first)
            second = self.room.submit(room_id=first["room_id"], target="alpha", request_id="second",
                                      files=[{**CSV, "content": "new\ndata"}])
            current = self.finish(second)
        self.assertNotEqual(prior["input_file_ids"], current["input_file_ids"])
        expected = links[0] + " in/acceptance.csv:2"
        self.assertEqual(current["body"], expected)
        self.room.close(self.hub)
        reopened = self.room.open()
        self.assertEqual(reopened.turn(second["id"])["messages"][-1]["body"], expected)
        history = reopened.repo.history_for(first["room_id"], second["id"], False)
        self.assertEqual(history[-1]["body"], expected)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35), "Simulating the old schema requires DROP COLUMN")
    def test_legacy_references_use_the_reply_inputs_on_every_read_without_rewriting_history(self):
        repo = self.hub.repo
        room = self.room.submit(request_id="prior", note=True, files=[{**CSV, "path": "prior.csv"}])["room_id"]
        other = self.room.submit(request_id="other", note=True, files=[CSV])["room_id"]

        def link(room_id, name):
            path = repo.runs / room_id / "run-abc12xy_" / "in" / name
            return f"[{name}]({path.as_uri()}#L1-L4)"

        cited = link(room, "acceptance.csv")
        unrelated = [link(room, "prior.csv"), link(other, "acceptance.csv")]
        opening = f"请检查这个示例 {cited}"
        turn = self.room.submit(room_id=room, target="alpha", message=opening, files=[CSV])
        reply = self.finish(turn)
        original = "\n".join([cited, *unrelated])
        with self.hub.db:
            self.hub.db.execute("ALTER TABLE messages DROP COLUMN legacy_reference_body")
            self.hub.db.execute("UPDATE messages SET body=? WHERE id=?", (original, reply["id"]))

        self.room.close(self.hub)
        self.hub = self.room.open()
        repo = self.hub.repo
        tid = turn["id"]
        views = {
            "turn": self.hub.turn(tid)["messages"],
            "room_history": self.hub.room(room)["turns"][-1]["messages"],
            "changed_turns": repo.changed_turns(room, [tid])[0][1],
            "message_page": self.hub.message_page(room, 2)["messages"],
            "history": repo.history_for(room, tid, False),
            "evidence": repo.history_for(room, tid, False, [reply["id"]]),
        }
        for view, messages in views.items():
            with self.subTest(view=view):
                self.assertEqual(messages[-2]["body"], opening)
                self.assertNotIn("legacy_reference_body", messages[-1])
                first, *others = messages[-1]["body"].splitlines()
                self.assertEqual(others, unrelated)
                self.assertIn("in/acceptance.csv:1-4", first)
                self.assertNotIn("file://", first)
        stored, = self.hub.db.execute("SELECT body FROM messages WHERE id=?", (reply["id"],)).fetchone()
        self.assertEqual(stored, original)
        self.room.close(self.hub)
        reopened = self.room.open()
        self.assertEqual(reopened.turn(tid)["messages"], views["turn"])

    def test_explicit_delivery_rewrites_the_description_without_touching_file_bytes(self):
        original = []

        def deliver(inv, actor, prompt, cwd):
            source = Path(cwd) / "in/acceptance.csv"
            link = f"[acceptance.csv]({source.as_uri()}#L1-L4)"
            content = f"{link}\r\n{source}:2  \r\n"
            original.append(content.encode("utf-8"))
            return f"核对了 {link}\r\n[[PP:FILE]]\r\n{content}[[PP:END_FILE]]"

        with patch.object(rooms.Invocation, "run", deliver):
            message = self.finish(self.room.submit(target="alpha", output="report.md", files=[CSV]))
        report, = message["files"]
        self.assertEqual(self.room.contents(report).encode("utf-8"), original[0])
        self.assertIn("in/acceptance.csv:1-4", message["body"])
        self.assertNotIn(str(self.room.root), message["body"])

    def test_reconnected_draft_does_not_leak_a_split_file_link(self):
        turn = self.room.submit(target="alpha", files=[CSV])
        drafts = []

        def stream(inv, actor, prompt, cwd):
            prefix = f"正在核对 [acceptance.csv]({(Path(cwd) / 'in').as_uri()}/accept"
            reply = prefix + "ance.csv#L1-L4)。"
            for text in (prefix, reply):
                inv.progress(text, "fixture")
                snapshot = next(self.hub.events(turn["room_id"]))[1]
                drafts.append("".join(d["body"] for d in snapshot["drafts"]))
            return reply

        with patch.object(rooms.Invocation, "run", stream):
            message = self.finish(turn)
        partial, complete = drafts
        for text in (partial, complete):
            self.assertNotIn(str(self.room.root), text)
        self.assertIn("in/acceptance.csv:1-4", complete)
        self.assertEqual(complete, message["body"])
