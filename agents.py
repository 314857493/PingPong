"""Issue one read-only discussion turn through the participant's real local CLI."""

import codecs
import json
import os
import re
import selectors
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path

from local import APP_NAME


REPLY_TIMEOUT_SECONDS = 5 * 60
model_queries = ThreadPoolExecutor(max_workers=2, thread_name_prefix="model-status")


def prompt_for(actor, transcript, stage, agents, speakers=(), reply_to="", handoff=False):
    names = {key: agent.name for key, agent in agents.items()}
    names["you"] = "用户"
    # Keep the invitation and a share of the context for each speaker's latest reply.
    question_index = next(i for i, item in enumerate(transcript)
                          if item["turn_id"] == transcript[-1]["turn_id"])
    question = transcript[question_index]
    selected = {question_index: {"发言人": names.get(question["actor"], question["actor"]), "内容": question["body"]}}
    remaining = 48000 - len(question["body"]) - 40
    latest = {transcript[i]["actor"]: i for i in range(question_index + 1, len(transcript))}
    priority = set(latest.values())
    order = sorted(priority, reverse=True) + [i for i in reversed(range(len(transcript)))
                                               if i != question_index and i not in priority]
    omission = "\n[…篇幅已缩略…]\n"
    for position, i in enumerate(order):
        item = transcript[i]
        text = item["body"]
        budget = remaining // max(1, len(priority) - position) - 40
        if budget <= len(omission) + 2:
            break
        if len(text) > budget:
            half = (budget - len(omission)) // 2
            text = text[:half] + omission + text[-half:]
        selected[i] = {"发言人": names.get(item["actor"], item["actor"]), "内容": text}
        remaining -= len(text) + 40
    guidance = {
        "handoff": "按交接清单完成分配给你的步骤。其他步骤由后续参与者负责。",
        "chat": "自然简短地回应这句闲聊，不要引入议题或总结。",
        "first": "直接回应用户当前的意图。闲聊就轻松接一句，别自行出题或安排分工。",
        "respond": "有新信息才补充。可以自然接话，不必逐一点名、复述或刻意反驳。",
        "followup": f"请直接回应{names.get(reply_to, reply_to)}刚提出的具体疑问。能解决就到此为止。",
        "poll": "用户在独立征求意见。直接给自己的判断，不必猜测其他人的看法。",
        "close": "按用户要求结合实际发言给出结论。保留仍未解决的分歧，不虚构共识。",
        "peer": "直接回应最新一条消息，闲聊就自然简短地接话。",
    }[stage]
    if stage == "close" and reply_to:
        guidance = f"请先回应{names.get(reply_to, reply_to)}刚提出的疑问，再一起总结。" + guidance
    if not handoff and stage in ("first", "respond", "followup"):
        roster = "、".join(f"{names.get(key, key)}({key})" for key in dict.fromkeys(speakers))
        guidance += (
            f"参与者及 ID 为{roster}。默认只写正文，以下可选调度标记放在最后单独一行。"
            "纯闲聊、用户想收尾、需要等用户补充或问题已解决且无需其他人回答时，简短回复后加 [[PP:END]]。"
            "用户明确想听多方意见时不要提前结束。"
            "只有存在影响结论的具体分歧、需要某人澄清时，在正文说清问题，末行加 [[PP:ASK 对方ID]]。"
        )
    if not handoff and stage in ("respond", "followup", "poll"):
        guidance += "没有新内容时可以只输出 [[PP:PASS]]，不必凑字数。"
    constraint = ("只按文件交接约定提交成果，禁止修改输入和原项目，不要再次邀请其他人。" if handoff else
                  "本轮任务是讨论，请勿修改文件、执行有副作用的操作或再次调用邀请工具。")
    return (
        f"你是 {names.get(actor, actor)}，正在本机的 {APP_NAME} 讨论室发言。{guidance}\n"
        "结合共享记录作答，沿用提问语言与篇幅要求。项目相关时可以只读检查当前工作目录。"
        f"{constraint}"
        "你的最终答复会自动送达，不需要写署名或复述题目。\n"
        "以下为讨论记录，按先后排列。\n"
        + json.dumps([selected[i] for i in sorted(selected)], ensure_ascii=False)
    )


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


def exchange(process, reply, timeout):
    """Drain both pipes while writing stdin, including prompts larger than a pipe."""
    deadline = time.monotonic() + timeout
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    diagnostics = bytearray()
    with selectors.DefaultSelector() as pipes:
        for pipe in (process.stdin, process.stdout, process.stderr):
            os.set_blocking(pipe.fileno(), False)
        pipes.register(process.stdout, selectors.EVENT_READ)
        pipes.register(process.stderr, selectors.EVENT_READ)
        while pipes.get_map():
            if not process.stdin.closed and process.stdin not in pipes.get_map():
                if reply.outgoing:
                    pipes.register(process.stdin, selectors.EVENT_WRITE)
                elif not reply.interactive:
                    process.stdin.close()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            for key, _ in pipes.select(remaining):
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
                    del diagnostics[:-65536]
                else:
                    reply.feed(decoder.decode(chunk, final=not chunk), eof=not chunk)
                    if not chunk:
                        reply.interactive = False
    process.wait(timeout=max(0, deadline - time.monotonic()))
    return reply.result(diagnostics.decode("utf-8", "replace"))


class Invocation:
    def __init__(self, agents, timeout=REPLY_TIMEOUT_SECONDS):
        self.agents = agents
        self.timeout = timeout
        self.lock = threading.Lock()
        self.cancelled = False
        self.process = None
        self.model = ""
        self.model_source = ""
        self.delivery = None
        self.input_file_ids = []
        self.allow_file_only = False
        self.progress = lambda body, model: None

    def cancel(self):
        with self.lock:
            self.cancelled = True
            if self.process and self.process.returncode is None:
                # Don't poll/reap the launcher here. Its children may still hold the pipes.
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def run(self, actor, prompt, workspace):
        agent = self.agents.get(actor)
        if agent is None or not agent.command:
            raise RuntimeError(f"{agent.name if agent else actor} 暂不可用，恢复安装或注册后可以继续本轮。")
        adapter = agent.adapter
        capabilities = adapter.capabilities

        def progress(body, model):
            if capabilities.streaming:
                self.progress(body, model if capabilities.model_reporting else "")

        args, reply = adapter.prepare(agent.command, prompt, workspace, progress)
        binary = args[0]
        env = {**os.environ, "TONGXI_RESPONDER": "1", "NO_COLOR": "1"}
        env["PATH"] = os.pathsep.join([str(Path(binary).parent), env.get("PATH", os.defpath)])
        with self.lock:
            if self.cancelled:
                raise RuntimeError("本轮已停止。")
            self.process = subprocess.Popen(
                args, cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=0, start_new_session=True,
            )
        # Optional local model queries run concurrently with generation.
        selection = None
        if capabilities.model_reporting and adapter.selection:
            selection = model_queries.submit(adapter.selection, binary, workspace, env)
        # On timeout, close the pipes and reap the CLI without another unbounded read.
        with self.process as process:
            try:
                answer, model, error = exchange(process, reply, self.timeout)
            except subprocess.TimeoutExpired:
                self.cancel()
                limit = f"{self.timeout:g} 秒" if self.timeout % 60 else f"{self.timeout / 60:g} 分钟"
                raise RuntimeError(f"{agent.name} 本次发言超时（上限 {limit}）。") from None
            except (KeyError, TypeError, AttributeError, IndexError) as exc:
                self.cancel()
                raise RuntimeError(f"{agent.name} 的输出格式无法识别。") from exc
            except Exception:
                self.cancel()
                raise
        if process.returncode or (not answer.strip() and not self.allow_file_only):
            raise RuntimeError(f"{agent.name} 未能答复。{diagnostic(error)}")
        if model and capabilities.model_reporting:
            self.model, self.model_source = model, "runtime"
        elif selection is not None and not self.cancelled:
            try:
                selected = selection.result(timeout=0.5)
            except FutureTimeout:
                selection.cancel()
                selected = ""
            if selected:
                self.model, self.model_source = selected, "selection"
        return answer.strip()
