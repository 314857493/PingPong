"""DeepSeek Harness headless sessions, including the desktop Node launcher."""

import json
import os
import re
import stat
import subprocess
from pathlib import Path

from cli_output import JsonReply, model_name
from ._base import Adapter, Capabilities


def dsh_model(session_id, read):
    # DSH flushes this invocation's session before emitting "final". Only the
    # committed assistant message has a source model; tool calls may use other models.
    if not isinstance(session_id, str) or not re.fullmatch(r"session-[0-9a-f-]{36}", session_id):
        return ""
    root = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh")) / "sessions"
    try:
        logs = []
        for candidate in root.glob(f"*/{session_id}/session*.jsonl*"):
            if not re.fullmatch(r"session(?:\.v\d+)?\.jsonl(?:\.zstd)?", candidate.name):
                continue
            info = candidate.lstat()
            if stat.S_ISREG(info.st_mode):
                logs.append((info.st_mtime_ns, candidate))
        if not logs:
            return ""
        _, path = max(logs)

        def open_log(name, flags):
            return os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)

        # Check the descriptor too, in case the log changed during discovery.
        # Pass that same handle to zstd so it never reopens a substituted path.
        with open(path, "rb", opener=open_log) as log:
            if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
                return ""
            data = read(["zstd", "-qdc"], timeout=3, stdin=log) if path.suffix == ".zstd" else log.read()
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
        elif kind in ("tool_call", "tool_result") and self.session_id:
            # The headless projection normally includes sessionId only in its header.
            if event.get("sessionId", self.session_id) != self.session_id:
                return
            if kind == "tool_call" and event.get("tool") in ("read", "glob", "grep"):
                self.tool_started(event.get("callId"))
            elif kind == "tool_result":
                key, error = event.get("callId"), event.get("error")
                # DSH projects typed failures separately from tool result
                # text. Attribute file denials only to matching read calls.
                if (event.get("status") == "error" and isinstance(error, dict)
                        and error.get("code") in ("FS_PERMISSION_DENIED", "FS_SANDBOX_DENIED",
                                                  "AUTO_REVIEW_DENIED", "PERMISSION_DENIED", "PERMISSION_REJECTED")):
                    self.record_denial("read_file" if self.tool_active(key) else "tool")
                self.tool_finished(key, event.get("status") == "completed" and not error)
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
                self.fail((reason.get("error") or {}).get("message") or reason["kind"])
                return
            self.finish(event.get("text"), model=event.get("model"))
            self.session_id = event.get("sessionId") or self.session_id

    def lookup_model(self, read):
        return dsh_model(self.session_id, read)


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
