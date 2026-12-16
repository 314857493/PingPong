"""DeepSeek Harness headless sessions, including the desktop Node launcher."""

import json
import os
import re
import subprocess
from pathlib import Path

from cli_output import JsonReply, model_name
from ._base import Adapter, Capabilities


def dsh_model(session_id):
    # DSH flushes this invocation's session before emitting "final". Only the
    # committed assistant message has a source model; tool calls may use other models.
    if not isinstance(session_id, str) or not re.fullmatch(r"session-[0-9a-f-]{36}", session_id):
        return ""
    root = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh")) / "sessions"
    try:
        logs = (p for p in root.glob(f"*/{session_id}/session*.jsonl*")
                if re.fullmatch(r"session(?:\.v\d+)?\.jsonl(?:\.zstd)?", p.name))
        path = max(logs, key=lambda p: p.stat().st_mtime_ns, default=None)
        if path is None:
            return ""
        if path.suffix == ".zstd":
            data = subprocess.check_output(["zstd", "-qdc", str(path)], stderr=subprocess.DEVNULL, timeout=3)
        else:
            data = path.read_bytes()
        for line in reversed(data.splitlines()):
            event = json.loads(line)
            if event["type"] == "assistant/message":
                return model_name(event["data"]["message"]["source"]["model"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        pass
    return ""


class DshReply(JsonReply):
    session_id = None
    has_deltas = False
    step = None

    def handle(self, event):
        kind = event.get("type")
        if kind == "session":
            self.session_id = event.get("sessionId")
        elif kind == "status" and event.get("phase") == "step_start":
            self.has_deltas = False
            self.step = None
        elif kind == "pingpong_delta" and self.session_id and event.get("sessionId") == self.session_id:
            attempt = event["attemptId"]
            self.append(event["text"], reset=self.step != attempt)
            self.step = attempt
            self.has_deltas = True
        elif kind == "text" and not self.has_deltas:
            # Older DSH versions may only provide committed blocks.
            self.append(event.get("text"), reset=self.step is None)
            self.step = "committed"
        elif kind == "error":
            self.error = event.get("message")
        elif kind == "final":
            reason = event.get("reason") or {}
            if reason.get("kind", "completed") != "completed":
                self.error = (reason.get("error") or {}).get("message") or reason["kind"]
                return
            self.answer = event.get("text")
            self.model = model_name(event.get("model")) or dsh_model(event.get("sessionId"))


class Dsh(Adapter):
    id = "dsh"
    name = "DSH"
    icon = "dsh.png"
    binary = "dsh"
    capabilities = Capabilities(model_reporting=True, file_input=True)
    order = 50
    desktop = Path("/Applications/DSH Desktop.app/Contents/Resources")

    def discover(self):
        command = super().discover()
        if command:
            return command
        return self.resolve((str(self.desktop / "node/node"), str(self.desktop / "dsh/lib/bin.js")))

    @staticmethod
    def is_desktop(command):
        return (Path(command[0]).name == "node" and len(command) > 1
                and command[1].endswith("/dsh/lib/bin.js"))

    def matches(self, key, command):
        desktop = self.is_desktop(command)
        return (desktop or super().matches(key, command)) and (
            len(command) == (2 if desktop else 1) or "headless" in command)

    def resolve(self, command):
        if self.is_desktop(command) and not Path(command[1]).is_file():
            return None
        return super().resolve(command)

    def prepare(self, command, prompt, workspace, progress):
        args = list(command)
        if "headless" not in args:
            args.extend(["headless", "--patch", str(Path(__file__).with_name("dsh.yml")),
                         "--permission-mode", "read-only", "--approval-policy", "never", "-"])
        # DSH reads launcher patches only before the first runner option.
        index = args.index("headless") + 1
        args[index:index] = ["--patch", str(Path(__file__).with_name("dsh-stream.yml"))]
        if "--json" in args:
            args.remove("--json")
        args.insert(-1 if args[-1] == "-" else len(args), "--json")
        return args, DshReply(prompt + "\n", progress)


adapter = Dsh()
