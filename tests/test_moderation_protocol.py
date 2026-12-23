"""Private wire format, grounding checks and per-role guidance. No CLI calls."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from prompts import prompt_for
from discussion import visible_draft
from moderation import split_signal, validate_verification


CHECK = {"target": "cc", "question": "items[rows[0]] 是否越界？", "impact": "空结果可能报错",
         "message_ids": [11, 12], "file_ids": [14]}


class ModerationProtocol(unittest.TestCase):
    def test_legacy_lines_still_work_and_inline_examples_are_plain_text(self):
        plain = "示例为 `[[PP:END]]`"
        self.assertEqual(split_signal(plain), (plain, "", {}))
        self.assertEqual(split_signal("完毕\r\n [[pp:END]] \r\n"), ("完毕", "end", {}))
        self.assertEqual(split_signal("[[PP:PASS]]"), ("", "pass", {}))
        self.assertEqual(split_signal("请解释\n[[PP:ASK Codex]]"), ("请解释", "ask", {"target": "codex"}))

    def test_intent_and_verify_allow_json_arrays_and_brackets_inside_strings(self):
        intent = {"decision": True, "independent": False, "crosscheck": True}
        self.assertEqual(split_signal("意见\n[[PP:INTENT " + json.dumps(intent) + "]]"), ("意见", "intent", intent))
        marker = "[[PP:VERIFY " + json.dumps(CHECK, ensure_ascii=False) + "]]"
        self.assertEqual(split_signal(marker), ("", "verify", CHECK))
        self.assertEqual(split_signal("结论\n" + marker), ("结论", "invalid", {}))

    def test_bad_signals_do_not_expose_their_payload_or_take_effect(self):
        for tail in ("END]]\n[[PP:PASS]]", "ASK cc agy]]", "OTHER]]", "VERIFY {", "VERIFY {\n}]]",
                     'INTENT ["decision"]]]', 'INTENT {"decision":"yes"}]]', 'INTENT {"decision":1}]]',
                     'INTENT {"crosscheck":true}]]', 'INTENT {"decision":true,"who":"cc"}]]',
                     'INTENT {"decision":true,"decision":false}]]'):
            with self.subTest(tail=tail):
                self.assertEqual(split_signal("意见\n  [[PP:" + tail), ("意见", "invalid", {}))

    def test_streaming_never_reveals_partial_or_multiline_control_payloads(self):
        for marker in ('[[PP:INTENT {"decision":true}]]', "[[PP:VERIFY " + json.dumps(CHECK, indent=1) + "]]"):
            for end in range(1, len(marker) + 1):
                self.assertEqual(visible_draft("意见\n  " + marker[:end]), "意见")

    def test_fenced_examples_are_visible_even_when_followed_by_a_real_signal(self):
        for fence in ("~~~", "```", "````"):
            with self.subTest(fence=fence):
                example = f"协议示例\r\n  {fence}text\r\n[[PP:PASS]]\r\n{fence}\r\n重要结论"
                self.assertEqual(split_signal(example), (example, "", {}))
                self.assertEqual(visible_draft(example), example)
                marker = "\n[[PP:ASK codex]]"
                for length in range(len(marker) + 1):
                    self.assertEqual(visible_draft(example + marker[:length]), example)
                self.assertEqual(split_signal(example + marker), (example, "ask", {"target": "codex"}))
        nested = "~~~~\n~~~\n[[PP:ASK cc]]\n~~~~\n正文"
        self.assertEqual(split_signal(nested), (nested, "", {}))
        self.assertEqual(visible_draft(nested), nested)

    def test_verification_requires_one_other_participant_and_real_evidence(self):
        def validate(**changes):
            return validate_verification({**CHECK, **changes}, host="agy", participants=["agy", "cc"],
                                         message_ids=[1, 11, 12], file_ids=[1, 14])

        self.assertEqual(validate(), CHECK)
        self.assertEqual(validate(file_ids=[]), {**CHECK, "file_ids": []})
        for change in ({"target": "agy"}, {"target": "codex"}, {"target": []}, {"message_ids": []},
                       {"message_ids": [10]}, {"message_ids": [True]}, {"message_ids": [11, 11]},
                       {"message_ids": [11, []]}, {"file_ids": [False]}, {"file_ids": [1.0]},
                       {"file_ids": [13]}, {"file_ids": "14"}, {"question": "  "}, {"impact": "\n"},
                       {"question": "问" * 501}, {"impact": "答" * 301}, {"unknown": 0}):
            with self.subTest(change=change):
                self.assertIsNone(validate(**change))


class ModeratorPrompts(unittest.TestCase):
    def setUp(self):
        self.agents = {"agy": SimpleNamespace(name="agy"), "cc": SimpleNamespace(name="Claude Code")}
        self.info = dict(host="agy", members=["agy", "cc"], intent=False, summary=True, can_verify=True,
                         allow_ask=False, crosscheck=True, verification=None, message_ids=[11, 12],
                         files=[{"path": "items.py", "id": 14, "version": 2}])
        self.log = [
            dict(turn_id=1, id=9, actor="cc", body="上轮意见"),
            dict(turn_id=2, id=10, actor="you", body="评审代码"),
            dict(turn_id=2, id=11, actor="cc", body="可以省去检查"),
            dict(turn_id=2, id=12, actor="agy", body="结果可能为空"),
        ]

    def prompt(self, stage, **changes):
        actor = "cc" if stage == "verify" else "agy"
        return prompt_for(actor, self.log, stage, self.agents, moderation={**self.info, **changes})

    def test_optional_intent_and_legacy_routing_are_distinct(self):
        self.assertIn("[[PP:ASK", prompt_for("agy", self.log, "first", self.agents))
        for stage in ("first", "poll"):
            self.assertNotIn("[[PP:INTENT", self.prompt(stage))
            text = self.prompt(stage, intent=True)
            self.assertIn("[[PP:INTENT", text)
            self.assertNotIn("[[PP:ASK", text)
            self.assertNotIn("给出结论", text)

    def test_host_only_sees_reference_ids_for_this_turn_and_current_versions(self):
        text, log = self.prompt("moderate").split("以下为讨论记录，按先后排列。\n")
        self.assertIn("[[PP:VERIFY", text)
        self.assertIn("给出结论", text)
        self.assertIn(json.dumps(self.info["files"]), text)
        records = json.loads(log)
        self.assertEqual([item.get("id") for item in records], [None, None, 11, 12])
        self.assertEqual(records[2]["actor"], "cc")
        self.assertNotIn("[[PP:VERIFY", self.prompt("moderate", can_verify=False))
        only_check = self.prompt("moderate", summary=False)
        self.assertIn("[[PP:PASS]]", only_check)
        self.assertNotIn("给出结论", only_check)

    def test_verify_does_not_attribute_an_excerpt_to_another_revision_of_the_same_path(self):
        notice = {"mode": "text", "denied": "read_file",
                  "partial": [{"path": "items.py", "chars": 12345, "total_chars": 56789}]}
        self.log[-1]["input_notice"] = notice
        for ids, files in (([13], self.info["files"]), (None, self.info["files"]), ([14], [])):
            with self.subTest(inputs=ids, files=files):
                self.log[-1]["input_file_ids"] = ids
                text = self.prompt("verify", files=files)
                self.assertNotIn("56789", text)
                self.assertIn('"其余节选文件数": 1', text)
                self.assertIn("read_file", text)
        self.assertIn("56789", self.prompt("close"))

    def test_verify_and_close_keep_earlier_evidence_even_for_one_prolific_speaker(self):
        for item in self.log[2:]:
            item.update(actor="cc", body="正文" * 16000)
        for stage in ("verify", "close"):
            text, log = self.prompt(stage, verification=CHECK).split("以下为讨论记录，按先后排列。\n")
            self.assertIn(CHECK["question"], text)
            self.assertNotIn("[[PP:", text)
            self.assertEqual("给出结论" in text, stage == "close")
            self.assertEqual([m["id"] for m in json.loads(log) if "id" in m], CHECK["message_ids"])


if __name__ == "__main__":
    unittest.main()
