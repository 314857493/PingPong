"""Issue one read-only discussion turn through the participant's real local CLI."""

import json
import os
import re
import signal
import subprocess
import threading
from pathlib import Path

from discussion import TURN_SECONDS
from local import APP_NAME, executable
from registry import BUILTINS


def prompt_for(actor, transcript, stage, agents=BUILTINS, speakers=(), reply_to=""):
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
    if stage in ("first", "respond", "followup"):
        roster = "、".join(f"{names.get(key, key)}({key})" for key in dict.fromkeys(speakers))
        guidance += (
            f"参与者及 ID 为{roster}。默认只写正文，以下可选调度标记放在最后单独一行。"
            "纯闲聊、用户想收尾、需要等用户补充或问题已解决且无需其他人回答时，简短回复后加 [[PP:END]]。"
            "用户明确想听多方意见时不要提前结束。"
            "只有存在影响结论的具体分歧、需要某人澄清时，在正文说清问题，末行加 [[PP:ASK 对方ID]]。"
        )
    if stage in ("respond", "followup", "poll"):
        guidance += "没有新内容时可以只输出 [[PP:PASS]]，不必凑字数。"
    return (
        f"你是 {names.get(actor, actor)}，正在本机的 {APP_NAME} 讨论室发言。{guidance}\n"
        "结合共享记录作答，沿用提问语言与篇幅要求。项目相关时可以只读检查当前工作目录。"
        "本轮任务是讨论，请勿修改文件、执行有副作用的操作或再次调用邀请工具。"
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


class Invocation:
    def __init__(self, agents, timeout=TURN_SECONDS):
        self.agents = agents
        self.timeout = timeout
        self.lock = threading.Lock()
        self.cancelled = False
        self.process = None

    def cancel(self):
        with self.lock:
            self.cancelled = True
            if self.process and self.process.poll() is None:
                # Each CLI owns its own process group, including any child tools.
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def run(self, actor, prompt, workspace):
        agent = self.agents.get(actor)
        if agent is None or agent.command is None:
            raise RuntimeError(f"{actor} 已取消注册，重新注册后可以继续本轮。")
        binary = executable(agent.command[0])
        if not binary:
            raise RuntimeError(f"未找到 {agent.name} 的启动命令，请检查本机安装或更新注册。")
        stdin = prompt
        if actor == "agy":
            args = [binary, "--mode", "plan", "--sandbox", "--disable-slash-commands",
                    "--input-format", "stream-json", "--output-format", "stream-json"]
            stdin = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        elif actor == "codex":
            args = [binary, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
                    "-c", 'approval_policy="never"', "-c", 'mcp_servers.local_discussion={command="false",enabled=false}',
                    "--json", "-"]
        else:
            args = [binary, *agent.command[1:]]
            stdin = prompt + "\n"
        env = {**os.environ, "TONGXI_RESPONDER": "1", "NO_COLOR": "1"}
        env["PATH"] = os.pathsep.join([str(Path(binary).parent), env.get("PATH", os.defpath)])
        with self.lock:
            if self.cancelled:
                raise RuntimeError("本轮已停止。")
            self.process = subprocess.Popen(
                args, cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, encoding="utf-8", errors="replace", start_new_session=True,
            )
        try:
            stdout, stderr = self.process.communicate(stdin, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.cancel()
            self.process.communicate()
            raise RuntimeError(f"本轮已达五分钟时限，可从 {agent.name} 继续。")
        if actor not in BUILTINS:
            if self.process.returncode or not stdout.strip():
                raise RuntimeError(f"{agent.name} 未能答复。{diagnostic(stderr)}")
            return stdout.strip()
        answer, error, complete = "", "", False
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if actor == "agy" and event.get("event") == "result":
                result = event.get("result", {})
                complete = str(result.get("status", "")).upper() == "SUCCESS"
                answer = result.get("response") or ""
                error = result.get("error") or ""
            elif actor == "codex":
                kind = event.get("type")
                item = event.get("item", {})
                if kind == "item.completed" and item.get("type") == "agent_message":
                    answer = item.get("text", "")
                elif kind == "turn.completed":
                    complete = True
                elif kind in ("error", "turn.failed"):
                    reason = event.get("error") or event.get("message") or ""
                    error = reason.get("message", "") if isinstance(reason, dict) else str(reason)
        if self.process.returncode or not complete or not answer.strip():
            reason = diagnostic(str(error) or stderr or stdout)
            raise RuntimeError(f"{agent.name} 未能答复。{reason}")
        return answer.strip()
