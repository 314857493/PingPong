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
        self.draft = ""
        self.answer = ""
        self.error = ""
        self.initial_model = ""
        self.model = ""

    def feed(self, text, eof=False):
        self.append(text)
        self.answer = self.draft

    def append(self, text, reset=False):
        if isinstance(text, str) and text:
            self.draft = text if reset else self.draft + text
            self.progress(self.draft, self.model or self.initial_model)

    def result(self, stderr):
        answer = self.answer if isinstance(self.answer, str) else ""
        return answer, self.model or self.initial_model, str(self.error or stderr)


class JsonReply(ReplyStream):
    partial_line = ""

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

    def handle(self, event):
        if event.get("parent_tool_use_id"):
            return
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.initial_model = model_name(event.get("model"))
        elif kind == "stream_event" and isinstance(event.get("event"), dict):
            part = event["event"]
            if part.get("type") == "message_start":
                self.has_deltas = False
                self.model = model_name((part.get("message") or {}).get("model"))
            elif part.get("type") == "content_block_delta":
                delta = part.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    self.append(delta["text"], reset=not self.has_deltas)
                    self.has_deltas = True
        elif kind == "assistant" and isinstance(event.get("message"), dict):
            # Both CLIs also emit complete messages. Never append them to their deltas.
            message = event["message"]
            self.model = model_name(message.get("model")) or self.model
            if not self.has_deltas:
                for block in message.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "text":
                        self.append(block.get("text"))
        elif kind == "result":
            if event.get("is_error") or event.get("subtype", "success") != "success":
                self.error = event.get("result") or event.get("errors")
            else:
                self.answer = event.get("result")
                self.model = model_name(event.get("model")) or self.model
                usage = event.get("modelUsage")
                if not self.model and isinstance(usage, dict) and len(usage) == 1:
                    self.model = model_name(next(iter(usage)))
