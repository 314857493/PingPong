"""Claude Code in single-prompt mode."""

from ._base import MessagesAdapter


class ClaudeCode(MessagesAdapter):
    id = "cc"
    name = "Claude Code"
    icon = "claude-code.png"
    binary = "claude"
    order = 30
    defaults = ("--print", "--no-session-persistence", "--permission-mode", "plan", "--tools", "Read,Glob,Grep",
                "--strict-mcp-config", "--disable-slash-commands")
    output_format = "stream-json"
    stream_flags = ("--verbose", "--include-partial-messages")

    def matches(self, key, command):
        return super().matches(key, command) and (len(command) == 1 or "--print" in command or "-p" in command)


adapter = ClaudeCode()
