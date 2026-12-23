"""Issue one read-only discussion turn through the participant's real local CLI."""

import codecs
import os
import re
import selectors
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from errors import HeadlessPermissionDenied, UnsupportedSessionSettings
from prompts import prompt_for as prompt_for  # Preserve the existing Python import for clients.


REPLY_TIMEOUT_SECONDS = 5 * 60
REPLY_ACTIVITY_WINDOW = 60
REPLY_EXTENSION_SECONDS = 2 * 60
model_queries = ThreadPoolExecutor(max_workers=2, thread_name_prefix="model-status")


def diagnostic(raw):
    lines = [re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
             for line in raw.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{") or line.startswith("Usage:"):
            continue
        # Provider diagnostics sometimes include bearer credentials or key values.
        line = re.sub(r"(?i)(bearer\s+|api[_-]?key[=: ]+|token[=: ]+)\S+", r"\1[已隐藏]", line)
        line = re.sub(r"\b(?:sk-|AIza)[A-Za-z0-9_-]{16,}", "[已隐藏]", line)
        return line[:600]
    return "客户端未返回有效答复。"


# A detached helper can inherit output pipes and outlive the CLI's process
# group. Cancellation must not depend on that helper eventually closing them.
_CANCEL_POLL_SECONDS = .2
_DIAGNOSTIC_LIMIT = 65536


def exchange(process, reply, timeout, *, allow_extension=False, cancelled=None, strict_utf8=False):
    """Drain both pipes while writing stdin, including prompts larger than a pipe."""
    deadline = time.monotonic() + timeout
    # A replacement character would turn different stdout bytes into an
    # apparently identical file. Chat can still display imperfect diagnostics.
    decoder = codecs.getincrementaldecoder("utf-8")("strict" if strict_utf8 else "replace")
    diagnostics = bytearray()
    with selectors.DefaultSelector() as pipes:
        for pipe in (process.stdin, process.stdout, process.stderr):
            os.set_blocking(pipe.fileno(), False)
        pipes.register(process.stdout, selectors.EVENT_READ)
        pipes.register(process.stderr, selectors.EVENT_READ)
        while pipes.get_map():
            # Inherited descriptors may never signal EOF. A structured CLI
            # has finished only after both its final event and its exit.
            # Plain commands and partial drafts still need all stdout.
            terminal = getattr(reply, "terminal", False) is True
            if terminal and process.poll() is not None:
                # A permission diagnostic can arrive on stderr after the
                # result. Pick up pending bytes without waiting on helpers.
                if process.stderr in pipes.get_map():
                    try:
                        diagnostics.extend(os.read(process.stderr.fileno(), _DIAGNOSTIC_LIMIT))
                    except BlockingIOError:
                        pass
                break
            if not process.stdin.closed and process.stdin not in pipes.get_map():
                if reply.outgoing:
                    pipes.register(process.stdin, selectors.EVENT_WRITE)
                elif not reply.interactive:
                    process.stdin.close()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            wait = min(remaining, _CANCEL_POLL_SECONDS) if cancelled or terminal else remaining
            events = pipes.select(wait)
            if cancelled and cancelled():
                raise RuntimeError("本轮已停止。")
            for key, _ in events:
                pipe = key.fileobj
                try:
                    if pipe is process.stdin:
                        written = os.write(key.fd, reply.outgoing)
                        del reply.outgoing[:written]
                        if not reply.outgoing:
                            pipes.unregister(pipe)
                        continue
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    pipes.unregister(pipe)
                    pipe.close()
                    continue
                if not chunk:
                    pipes.unregister(pipe)
                if pipe is process.stderr:
                    diagnostics.extend(chunk)
                    del diagnostics[:-_DIAGNOSTIC_LIMIT]
                else:
                    # Check arrival time before a draft callback can block on the room lock.
                    near_limit = allow_extension and 0 < deadline - time.monotonic() <= REPLY_ACTIVITY_WINDOW
                    before = getattr(reply, "activity_count", 0)
                    reply.feed(decoder.decode(chunk, final=not chunk), eof=not chunk)
                    # Only parsed progress near the deadline counts. Repeated
                    # diagnostics, protocol heartbeats and stdin never buy time.
                    if near_limit and getattr(reply, "activity_count", 0) != before:
                        timeout += REPLY_EXTENSION_SECONDS
                        deadline += REPLY_EXTENSION_SECONDS
                        allow_extension = False
                    if not chunk:
                        reply.interactive = False
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        # wait() only knows the time left after the pipes closed.
        raise subprocess.TimeoutExpired(process.args, timeout) from None
    return reply.result(diagnostics[-_DIAGNOSTIC_LIMIT:].decode("utf-8", "replace"))


def _kill_group(process):
    # Do not poll/reap the launcher here. Its children may still hold the pipes.
    if process and process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            # On macOS killpg can report EPERM as the last member exits,
            # a few milliseconds before the kernel makes it waitable.
            try:
                process.wait(timeout=.05)
            except subprocess.TimeoutExpired:
                raise exc


class ModelQuery:
    """One optional metadata job, including its queued work and subprocess tree."""

    def __init__(self, workspace, env):
        self.workspace, self.env = workspace, env
        self.lock = threading.Lock()
        self.cancelled = False
        self.process = self.future = None

    def start(self, lookup, *args):
        with self.lock:
            if not self.cancelled:
                try:
                    self.future = model_queries.submit(lookup, *args)
                except RuntimeError:
                    pass  # The metadata pool is shutting down.

    def read(self, command, timeout, *, stdin=subprocess.DEVNULL):
        with self.lock:
            if self.cancelled:
                raise RuntimeError("已停止查询型号。")
            self.process = subprocess.Popen(command, cwd=self.workspace, env=self.env,
                                            stdin=stdin, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, start_new_session=True)
        with self.process as process:
            try:
                deadline = time.monotonic() + timeout
                while not self.cancelled:
                    remaining = deadline - time.monotonic()
                    try:
                        data, _ = process.communicate(timeout=min(remaining, _CANCEL_POLL_SECONDS))
                        return data if process.returncode == 0 else b""
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            raise
                raise RuntimeError("已停止查询型号。")
            except Exception:
                self.cancel()
                raise

    def result(self):
        try:
            return self.future.result(timeout=.5) if self.future else ""
        except Exception:
            # An optional lookup must never discard a completed reply.
            return ""

    def cancel(self):
        with self.lock:
            if self.cancelled:
                return
            self.cancelled = True
            if self.future:
                self.future.cancel()
            _kill_group(self.process)


class Invocation:
    def __init__(self, agents, timeout=REPLY_TIMEOUT_SECONDS):
        self.agents = agents
        self.timeout = timeout
        self.lock = threading.Lock()
        self.cancelled = False
        self.process = None
        self.query = None
        self.model = ""
        self.model_source = ""
        self.delivery = None
        self.references = None
        self.input_file_ids = []
        self.input_notice = None
        self.output_file = ""
        self.allow_file_only = False
        self.progress = lambda body, model: None

    def cancel(self):
        with self.lock:
            if self.cancelled:
                return
            self.cancelled = True
            if self.query:
                self.query.cancel()
            _kill_group(self.process)

    def run(self, actor, prompt, workspace, *, text_only=False):
        agent = self.agents.get(actor)
        if agent is None or not agent.command:
            raise RuntimeError(f"{agent.name if agent else actor} 暂不可用，恢复安装或注册后可以继续本轮。")
        adapter = agent.adapter
        capabilities = adapter.capabilities

        def progress(body, model):
            if capabilities.streaming:
                self.progress(body, model if capabilities.model_reporting else "")

        prepare = adapter.prepare
        if text_only:
            prepare = adapter.prepare_text
        elif self.input_file_ids:
            prepare = adapter.prepare_files
        args, reply = prepare(agent.command, prompt, workspace, progress)
        # Reduced budgets and both kinds of fallback keep their original limit.
        self._allow_extension = not text_only and self.timeout == REPLY_TIMEOUT_SECONDS
        start = time.monotonic()
        try:
            return self._launch(agent, args, reply, workspace)
        except UnsupportedSessionSettings:
            # Only an argument parser rejection, never a failed model call.
            self._allow_extension = False
            self.timeout -= time.monotonic() - start
            if self.timeout <= 0:
                raise RuntimeError(f"{agent.name} 本次发言已超时。") from None
            args, reply = adapter.prepare_legacy(agent.command, prompt, workspace, progress)
            return self._launch(agent, args, reply, workspace)

    def _launch(self, agent, args, reply, workspace):
        binary = args[0]
        env = {**os.environ, "TONGXI_RESPONDER": "1", "NO_COLOR": "1"}
        env["PATH"] = os.pathsep.join([str(Path(binary).parent), env.get("PATH", os.defpath)])
        with self.lock:
            if self.cancelled:
                raise RuntimeError("本轮已停止。")
            self.query = ModelQuery(workspace, env)
            self.process = subprocess.Popen(
                args, cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=0, start_new_session=True,
            )
        try:
            return self._complete(agent, reply, binary)
        finally:
            self.query.cancel()

    def _complete(self, agent, reply, binary):
        reporting = agent.adapter.capabilities.model_reporting
        # On timeout, close the pipes and reap the CLI without another unbounded read.
        with self.process as process:
            try:
                if reporting:
                    agent.adapter.start_selection(binary, self.query)
                answer, model, error = exchange(process, reply, self.timeout, allow_extension=self._allow_extension,
                                                cancelled=lambda: self.cancelled, strict_utf8=bool(self.output_file))
            except (HeadlessPermissionDenied, UnsupportedSessionSettings):
                # The process already exited. Its caller may retry with adjusted input.
                raise
            except subprocess.TimeoutExpired as exc:
                self.cancel()
                limit = f"{exc.timeout:g} 秒" if exc.timeout % 60 else f"{exc.timeout / 60:g} 分钟"
                reason = f"上限 {limit}"
                if exc.timeout > self.timeout:
                    reason = f"已延长至 {limit}"
                elif self._allow_extension:
                    reason += f"，最后 {REPLY_ACTIVITY_WINDOW} 秒未检测到新正文或工具进展"
                raise RuntimeError(f"{agent.name} 本次发言超时（{reason}）。") from None
            except UnicodeDecodeError as exc:
                self.cancel()
                raise RuntimeError(f"{agent.name} 交付的 {self.output_file} 需要是 UTF-8 文本。") from exc
            except (KeyError, TypeError, AttributeError, IndexError) as exc:
                self.cancel()
                raise RuntimeError(f"{agent.name} 的输出格式无法识别。") from exc
            except Exception:
                self.cancel()
                raise
        if self.cancelled:
            raise RuntimeError("本轮已停止。")
        # Plain commands signal success by exit code. Structured adapters
        # must also confirm completion before accepting even a file-only job.
        if (process.returncode or getattr(reply, "succeeded", True) is not True
                or (not answer.strip() and not self.allow_file_only)):
            raise RuntimeError(f"{agent.name} 未能答复。{diagnostic(error)}")
        denied = getattr(reply, "permission_denied", "")
        if denied:
            self.input_notice = {"mode": "files", "denied": denied, "partial": []}
        if model and reporting:
            self.model, self.model_source = model, "runtime"
        elif reporting:
            # Session logs can require disk I/O and decompression. Read them
            # only after accepting the terminal reply, outside its timeout.
            lookup = getattr(reply, "lookup_model", None)
            if lookup:
                self.query.start(lookup, self.query.read)
            found = self.query.result()
            if self.cancelled:
                raise RuntimeError("本轮已停止。")
            if found:
                self.model, self.model_source = found, "runtime" if lookup else "selection"
        # FileJob separates the display text from the artifact after parsing.
        return answer if self.output_file else answer.strip()
