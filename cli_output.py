"""Incremental UTF-8 text and JSON-line replies shared by CLI adapters."""

import json


def model_name(value):
    if isinstance(value, dict):
        value = value.get("id") or value.get("name")
    return value.strip() if isinstance(value, str) and value.isprintable() else ""


class ReplyStream:
    """Parse stdout once. A draft is never a substitute for a terminal reply."""

    def __init__(self, stdin, progress):
        self.outgoing = bytearray(stdin.encode())
        self.interactive = False
        self.progress = progress
        self.activity_count = 0
        self.draft = ""
        self.answer = ""
        self.error = ""
        self.initial_model = ""
        self.model = ""

    def feed(self, text, eof=False):
        self.append(text)
        self.answer = self.draft

    def mark_activity(self):
        """A new tool step can advance work without producing a public draft."""
        self.activity_count += 1

    def append(self, text, reset=False):
        if isinstance(text, str) and text:
            if text.strip() and (not reset or text != self.draft):
                self.mark_activity()
            self.draft = text if reset else self.draft + text
            self.progress(self.draft, self.model or self.initial_model)

    def result(self, stderr):
        answer = self.answer if isinstance(self.answer, str) else ""
        return answer, self.model or self.initial_model, str(self.error or stderr)


class JsonReply(ReplyStream):
    partial_line = ""

    def __init__(self, stdin, progress):
        super().__init__(stdin, progress)
        self._tools = {}
        self.permission_denied = ""
        self.succeeded = None

    @property
    def terminal(self):
        # A failed turn can be reaped promptly but cannot publish a file.
        return self.succeeded is not None

    def finish(self, answer="", *, model=None, diagnostic=""):
        self.succeeded = True
        self.interactive = False
        self.answer = answer
        self.error = diagnostic
        self.model = model_name(model) or self.model

    def fail(self, error):
        self.succeeded = False
        self.interactive = False
        self.answer = ""
        self.error = error

    def record_denial(self, scope):
        """Keep the most specific restriction, never the tool arguments or output."""
        if scope == "read_file":
            self.permission_denied = scope
        elif scope == "command" and self.permission_denied != "read_file":
            self.permission_denied = scope
        elif not self.permission_denied:
            self.permission_denied = "tool"

    def tool_active(self, key):
        return isinstance(key, str) and self._tools.get(key) == "running"

    def tool_started(self, key):
        # Keep only IDs and state. Streams may replay both phases of a call.
        if isinstance(key, str) and key.strip() and key not in self._tools:
            self._tools[key] = "running"
            self.mark_activity()

    def tool_finished(self, key, success, *, standalone=False):
        if not isinstance(key, str) or not key.strip():
            return
        # Some protocols emit only DONE for short calls. Others must match
        # a known read-only start before the completion can count.
        state = self._tools.get(key)
        if state == "running" or (standalone and state is None):
            self._tools[key] = "finished"
            if success:
                self.mark_activity()

    def feed(self, text, eof=False):
        lines = (self.partial_line + text).split("\n")
        self.partial_line = "" if eof else lines.pop()
        for line in lines:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue  # Never treat non-protocol diagnostics as assistant text.
            if isinstance(event, dict):
                self.handle(event)


class MessagesReply(JsonReply):
    has_deltas = False
    read_tools = ("Read", "Glob", "Grep")

    def __init__(self, stdin, progress):
        super().__init__(stdin, progress)
        self._complete_blocks = set()

    def _tool_use(self, block):
        if (isinstance(block, dict) and block.get("type") == "tool_use"
                and block.get("name") in self.read_tools):
            self.tool_started(block.get("id"))

    def _denied(self, event):
        if not isinstance(event, dict):
            return
        name = event.get("tool_name")
        if name in self.read_tools:
            self.record_denial("read_file")
        elif name == "Bash":
            self.record_denial("command")
        elif name or event.get("tool_use_id"):
            self.record_denial("tool")

    def handle(self, event):
        if event.get("parent_tool_use_id"):
            return
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.initial_model = model_name(event.get("model"))
        elif kind == "system" and event.get("subtype") == "permission_denied":
            self._denied(event)
        elif kind == "stream_event" and isinstance(event.get("event"), dict):
            part = event["event"]
            if part.get("type") == "message_start":
                self.has_deltas = False
                self.model = model_name((part.get("message") or {}).get("model"))
            elif part.get("type") == "content_block_start":
                self._tool_use(part.get("content_block"))
            elif part.get("type") == "content_block_delta":
                delta = part.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    self.append(delta["text"], reset=not self.has_deltas)
                    self.has_deltas = True
        elif kind in ("assistant", "user") and isinstance(event.get("message"), dict):
            # Both CLIs also emit complete messages. Never append them to their deltas.
            message = event["message"]
            if kind == "assistant":
                self.model = model_name(message.get("model")) or self.model
            if not isinstance(message.get("content"), list):
                return
            for index, block in enumerate(message["content"]):
                if not isinstance(block, dict):
                    continue
                if kind == "user":
                    if block.get("type") == "tool_result":
                        self.tool_finished(block.get("tool_use_id"), not (block.get("is_error") or block.get("error")))
                elif block.get("type") == "text":
                    # A complete message may replay after its stream. Only
                    # de-duplicate identified blocks, never raw text deltas.
                    message_id = message.get("id") or event.get("uuid")
                    text = block.get("text")
                    if isinstance(message_id, str) and message_id and isinstance(text, str):
                        key = (message_id, index, text)
                        if key in self._complete_blocks:
                            continue
                        self._complete_blocks.add(key)
                    if not self.has_deltas:
                        self.append(text)
                else:
                    self._tool_use(block)
        elif kind == "result":
            # The terminal list also includes denials with no separate system
            # event. An ordinary failed tool result alone is not a denial.
            denials = event.get("permission_denials")
            if isinstance(denials, list):
                for denied in denials:
                    self._denied(denied)
            if event.get("is_error") or event.get("subtype", "success") != "success":
                self.fail(event.get("result") or event.get("errors"))
            else:
                self.finish(event.get("result"), model=event.get("model"))
                usage = event.get("modelUsage")
                if not self.model and isinstance(usage, dict) and len(usage) == 1:
                    self.model = model_name(next(iter(usage)))
