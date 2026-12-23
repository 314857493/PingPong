"""Adapter contract. The scheduler owns processes, timeouts, cancellation and delivery."""

import os
from dataclasses import dataclass
from pathlib import Path

from cli_output import MessagesReply, ReplyStream
from local import executable


@dataclass(frozen=True)
class Capabilities:
    """Features exposed through this adapter, independent of the upstream product."""

    streaming: bool = True
    model_reporting: bool = False
    images: bool = False
    context_reuse: bool = False
    file_input: bool = False
    file_output: bool = False


class Adapter:
    """Providers return conversational text unless they explicitly deliver an artifact."""

    icon = ""
    order = 100
    selection = None
    file_workspace_only = False
    report_from_stdout = False
    capabilities = Capabilities(file_output=True)

    def discover(self):
        return self.resolve((self.binary,))

    def matches(self, key, command):
        return Path(command[0]).name == self.binary

    def resolve(self, command):
        binary = executable(os.path.expanduser(command[0]))
        if binary:
            return (os.path.abspath(binary), *command[1:])

    def prepare(self, command, prompt, workspace, progress):
        return list(command), ReplyStream(prompt + "\n", progress)

    def handoff_base(self, base):
        """Parent of the generated private directory for a file invocation."""
        return base

    def prepare_files(self, command, prompt, workspace, progress):
        """The caller has staged a non-empty selection in a fresh handoff directory."""
        return self.prepare(command, prompt, workspace, progress)

    def prepare_text(self, command, prompt, workspace, progress):
        """Adapters can omit tool-specific guidance on a text-only retry."""
        return self.prepare(command, prompt, workspace, progress)

    def start_selection(self, binary, query):
        """Existing plugins keep their selection(binary, workspace, env) callback."""
        if self.selection:
            query.start(self.selection, binary, query.workspace, query.env)


class PlainCommand(Adapter):
    """A registered filter may use stdout itself as a new report and stderr for diagnostics."""

    report_from_stdout = True


class MessagesAdapter(Adapter):
    """CLIs with the Messages streaming protocol and a final result event."""

    capabilities = Capabilities(model_reporting=True, file_input=True)

    def prepare(self, command, prompt, workspace, progress):
        args = list(command)
        if len(args) == 1:
            args.extend(self.defaults)
        for i, arg in enumerate(args):
            if arg == "--output-format":
                args[i + 1:i + 2] = [self.output_format]
                break
            if arg.startswith("--output-format="):
                args[i] = "--output-format=" + self.output_format
                break
        else:
            args[1:1] = ["--output-format", self.output_format]
        for flag in self.stream_flags:
            if flag not in args:
                args.insert(1, flag)
        return args, MessagesReply(prompt + "\n", progress)
