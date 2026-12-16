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
    """A plain command accepts the prompt on stdin and writes its answer to stdout."""

    icon = ""
    order = 100
    selection = None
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
