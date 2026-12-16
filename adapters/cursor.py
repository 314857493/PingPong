"""Cursor Unified CLI in single-turn mode."""

from pathlib import Path

from ._base import MessagesAdapter


class Cursor(MessagesAdapter):
    id = "cursor"
    name = "Cursor"
    icon = "cursor.png"
    binary = "cursor-agent"
    order = 40
    defaults = ("--no-subagents", "--no-memory", "--tools", "Read,Grep,Glob", "--deny", "MCPTool",
                "--disable-web-search", "-p")
    output_format = "streaming-messages-json"
    stream_flags = ("--include-partial-messages",)

    def matches(self, key, command):
        alias = key == self.id and Path(command[0]).name == "agent"
        return (alias or super().matches(key, command)) and (
            len(command) == 1 or "-p" in command or "--single" in command)


adapter = Cursor()
