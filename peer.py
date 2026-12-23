#!/usr/bin/env python3
"""MCP stdio and command-line entry points for registered discussion agents."""

import argparse
import http.client
import json
import os
import sys
import threading
import time
import uuid
from urllib.parse import urlencode
from concurrent.futures import CancelledError

from discussion import discussion_members
from local import APP_NAME, LEGACY_API, LocalError, ServiceError, URL, WaitHandle, ensure_server, request
from registry import manage_agents


def schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def text_arg(description):
    return {"type": "string", "description": description}


ROOM = text_arg("讨论室编号。追问时沿用上次返回的 room_id。")
MESSAGE = text_arg("本轮问题、点名与发言要求。需要独立意见、最终结论或保留分歧时请写明。")
BACKGROUND = text_arg("上轮讨论、历史点名和已有判断等参考材料。背景不参与调度，与 message 合计最多 32,000 个字符。")
WORKSPACE = text_arg("本次讨论涉及项目时传入绝对路径。通用讨论可在首次项目追问时绑定目录。")
TURN = {"type": "integer", "minimum": 1, "description": "ask_peer 已返回的 turn_id。"}
REQUEST_ID = text_arg("提交回执丢失时复用原 request_id 和原参数。新发言可省略。")
TARGET = text_arg("单独征求一次意见时填写对方的 ID，可用 list_agents 查询。")
PARTICIPANTS = {"type": "array", "items": {"type": "string"}, "minItems": 1, "uniqueItems": True,
                "description": "按发言顺序列出参与者的 ID。你和对方一起讨论时包含双方的 ID。与 target 二选一。"}
FILE_ID = {"type": "integer", "minimum": 1, "description": "当前房间里的不可变文件版本 ID。"}
FILES = {"type": "array", "maxItems": 64,
         "description": "要共享的 UTF-8 文件。用 path 指定 workspace 下的相对路径，也可同时传 content，或用 id 引用本房间的版本。"
                        "原项目不会被改写。省略时自动继承房间文件。",
         "items": {"oneOf": [schema({"path": text_arg("文件相对路径"), "content": text_arg("直接提供的文本")}, ["path"]),
                             schema({"id": FILE_ID}, ["id"])]}}
OUTPUT = text_arg("交付文件的相对路径。只用文字交付评审记录可用 review.md，独立评审按 Agent 分开保存。")
STEPS = {"type": "array", "minItems": 1, "maxItems": 64,
         "description": "依次交接文件，每步自动收到前序成果，可重复指定同一 Agent。代替 target、participants 和顶层 output。",
         "items": schema({"agent": text_arg("Agent ID"), "task": text_arg("这一步的任务"), "output": OUTPUT},
                         ["agent", "task", "output"])}
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, json.JSONDecodeError)
STAGE_ACTIONS = {"moderate": "梳理意见", "verify": "核实分歧", "close": "整理结论"}


def invitation_guide(actor):
    return ("只向一位征求意见用 target。多人讨论用 participants 列出所有发言者。"
            f"用户希望你和对方聊到有结论时，在 participants 中同时列出对方的 ID 和你的 ID（{actor}）。"
            "新进程看不到当前会话。请把本轮问题和调度要求写入 message，历史记录、旧 @ 点名和已有判断放入 background。"
            "PingPong 在同一轮中按需安排追问和总结。返回 pending 时用原 turn_id 调用 wait_for_reply 直至结束，"
            "将结果带回当前会话，无需重复邀请或另发总结。")


def tool_list(actor):
    if os.environ.get("TONGXI_RESPONDER") == "1":
        return []
    tools = [
        {"name": "ask_peer", "description":
         f"以 {actor} 身份邀请本机 Agent 讨论、评审或给第二意见。{invitation_guide(actor)}"
         "新话题省略 room_id，沿用原群聊可只传 room_id 和新问题。项目问题请传 workspace。"
         "用 files 共享评审材料，依次评审、改稿、验证时一次传入 steps 自动交接。用 read_room_file 读取交付内容。",
         "inputSchema": schema({"message": MESSAGE, "background": BACKGROUND, "target": TARGET,
                                "participants": PARTICIPANTS, "room_id": ROOM, "workspace": WORKSPACE,
                                "files": FILES, "steps": STEPS, "output": OUTPUT, "request_id": REQUEST_ID}, ["message"])},
        {"name": "list_agents", "description": "列出本机可邀请的 agent 及其 ID。用 ID 指定 ask_peer 的 target。",
         "inputSchema": schema({})},
        {"name": "wait_for_reply", "description":
         "等待已发出的邀请。若返回 pending，请继续调用本工具直至收到答复，避免重复发送问题。",
         "inputSchema": schema({"turn_id": TURN}, ["turn_id"])},
        {"name": "stop_turn", "description": "用户要求停止讨论时，停止指定轮次。保留已有发言。",
         "inputSchema": schema({"turn_id": TURN}, ["turn_id"])},
        {"name": "retry_turn", "description": "在同一轮次重试失败或已停止的步骤，沿用原工作目录和已有发言。"
         "如果仍在进行，调用 wait_for_reply 取回答复。",
         "inputSchema": schema({"turn_id": TURN}, ["turn_id"])},
        {"name": "read_room", "description": "读取讨论室最近的发言。需要更早的记录时，把 next_before 作为 before 传入。",
         "inputSchema": schema({"room_id": ROOM,
                                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                                "before": {"type": "integer", "minimum": 1}}, ["room_id"])},
        {"name": "list_rooms", "description": "列出本机最近的讨论室及项目目录，以便找到要接着聊的话题。",
         "inputSchema": schema({})},
        {"name": "list_room_files", "description": "列出房间文件版本，包含路径、作者和版本 ID，按发布时间倒序分页。",
         "inputSchema": schema({"room_id": ROOM, "before": FILE_ID,
                                "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ["room_id"])},
        {"name": "read_room_file", "description": "按 room_id 与 file_id 读取一个交付版本的 UTF-8 正文。",
         "inputSchema": schema({"room_id": ROOM, "file_id": FILE_ID}, ["room_id", "file_id"])},
        {"name": "post_message", "description": "将自己的意见或结论直接写入已有讨论记录，另一端可读取。"
         "需要对方回复时使用 ask_peer。",
         "inputSchema": schema({"room_id": ROOM, "message": text_arg("写入讨论室的消息。"), "request_id": REQUEST_ID,
                                "workspace": WORKSPACE, "files": FILES},
                               ["room_id", "message"])},
    ]
    for tool in tools:
        read_only = tool["name"] in ("read_room", "list_rooms", "list_agents", "wait_for_reply",
                                     "list_room_files", "read_room_file")
        tool["annotations"] = {"readOnlyHint": read_only, "destructiveHint": False,
                               "idempotentHint": read_only or tool["name"] == "stop_turn",
                               "openWorldHint": tool["name"] in ("ask_peer", "retry_turn")}
    return tools


def reply_view(message):
    data = {"from": message["actor"], "reply": message["body"]}
    if message.get("input_notice"):
        data["input_notice"] = message["input_notice"]
    if message.get("model"):
        data.update(model=message["model"], model_source=message["model_source"])
    return data


def result_view(turn):
    room_id = turn["room_id"]
    data = {"room_id": room_id, "turn_id": turn["id"], "status": turn["status"],
            "url": f"{URL}/#room/{room_id}"}
    members = turn.get("participants", turn["actors"])
    files = [f for msg in turn["messages"] for f in msg.get("files", [])]
    if files:
        data["files"] = files
    # A summary can hide the preceding replies. Keep their limitations visible
    # even when the last speaker had unrestricted access.
    notices = list(turn.get("input_notices", []))
    if len(turn["messages"]) > 2 or notices:
        notices.extend({"message_id": m["id"], "from": m["actor"], **m["input_notice"]}
                       for m in turn["messages"][1:] if m.get("input_notice"))
    if notices:
        data["input_notices"] = notices
    if turn.get("steps"):
        data["handoff"] = {"completed": turn["step"], "total": len(turn["steps"])}
    if len(members) > 1:
        data["participants"] = list(dict.fromkeys(members))
    if turn["status"] == "done":
        replies = turn["messages"][1:]
        if members and not replies:
            data["replies"] = []
            return data
        data.update(reply_view(turn["messages"][-1]))
        if len(members) > 1:
            data["summary"] = turn.get("summary", False)
            if not data["summary"]:
                data["replies"] = [reply_view(m) for m in replies]
    elif turn["status"] in ("running", "queued"):
        step = turn["step"]
        speakers = turn.get("speakers", turn["actors"][step:step + 1])
        data.update({"status": "pending", "phase": turn["status"], "speaker": speakers[0] if speakers else None,
                     "speakers": speakers, "step": step + 1, "steps": len(turn["actors"]),
                     "next": "请用此 turn_id 调用 wait_for_reply 等待答复。"})
        if turn.get("stage"):
            data["stage"] = turn["stage"]
        if turn.get("error"):
            data["detail"] = turn["error"]
        if "created" in turn:
            data["seconds_since_submission"] = max(0, int(time.time() - turn["created"] / 1000))
    else:
        data["detail"] = turn["error"] or "本轮已停止。"
        if len(turn["messages"]) > 1:
            data["replies"] = [reply_view(m) for m in turn["messages"][1:]]
        data["next"] = "需要继续时，用此 turn_id 调用 retry_turn，从原步骤恢复。"
    return data


def observe(turn_id, watch, receipt=None, root=None):
    try:
        if receipt is None:
            root = ensure_server()
        turn = request("GET", f"{root}/turns/{turn_id}?wait=22", watch=watch)
        return result_view(turn)
    except (LocalError, *TRANSPORT_ERRORS) as exc:
        if watch is not None and watch.cancelled:
            raise CancelledError() from exc
        if isinstance(exc, ServiceError) and 400 <= exc.status < 500:
            return {"turn_id": turn_id, "status": "unavailable", "phase": "rejected",
                    "http_status": exc.status, "code": exc.code, "detail": str(exc)}
        # A lost observation never invalidates a successful submission.
        data = dict(receipt or {}, turn_id=turn_id)
        if receipt is None or isinstance(exc, LocalError):
            data["status"] = "unavailable"
        data.update({"phase": "reconnecting", "detail": str(exc),
                     "next": "请用此 turn_id 再次调用 wait_for_reply 查询原邀请。"})
        return data


def valid_room_id(room_id):
    if not isinstance(room_id, str) or len(room_id) != 16 or not all(c in "0123456789abcdef" for c in room_id):
        raise LocalError("请提供有效的 room_id。")
    return room_id


def legacy_page(room_id, limit, before):
    """Older services return a full transcript. Preserve v1 cursor semantics for the caller."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise LocalError("limit 应为 1 到 100 之间的整数。")
    room = request("GET", f"{LEGACY_API}/rooms/{room_id}")
    turns = room["turns"]
    messages = [dict(m, turn_id=t["id"]) for t in turns for m in t["messages"]]
    end = len(messages)
    if before is not None:
        end = next((i for i, m in enumerate(messages) if m["id"] == before), None)
        if end is None or type(before) is not int:
            raise LocalError("消息游标不属于本讨论。")
    start = max(0, end - limit)
    return {"room_id": room_id, "title": room["title"], "workspace": room["workspace"],
            "messages": messages[start:end], "total_messages": len(messages),
            "next_before": messages[start]["id"] if start else None,
            "latest_turn": turns[-1] if turns else None}


def legacy_recipients(room_id, actor):
    # Old servers defaulted to a global peer even in a room with a different roster.
    turns = request("GET", f"{LEGACY_API}/rooms/{room_id}")["turns"]
    recent = []
    for turn in reversed(turns):
        if not turn["participants"]:
            continue
        sender = turn["messages"][0]["actor"]
        members = discussion_members(sender, turn["participants"])
        if sender == actor or actor in members:
            if len(turn["participants"]) == 1 or (sender == "you" and len(members) == 2):
                return [member for member in members if member != actor]
            return members
        if not recent:
            recent = members
    if not recent:
        raise LocalError("本讨论还没有邀请记录，请指定讨论对象。")
    return recent


def submit_message(actor, name, args, watch, first_wait):
    if not isinstance(args.get("message"), str) or not args["message"].strip():
        raise LocalError("请提供 message。")
    if name == "post_message" and not args.get("room_id"):
        raise LocalError("请提供 room_id。")
    room_id = args.get("room_id")
    if room_id is not None:
        valid_room_id(room_id)
    supplied = args.get("request_id")
    if supplied is not None and not isinstance(supplied, str):
        raise LocalError("request_id 应为字符串。")
    token = supplied if supplied and supplied.strip() else uuid.uuid4().hex
    payload = {"actor": actor, "message": args["message"], "workspace": args.get("workspace"),
               "room_id": args.get("room_id"), "note": name == "post_message", "request_id": token}
    background = args.get("background", "")
    if not isinstance(background, str):
        raise LocalError("background 应为字符串。")
    if background.strip():
        if name != "ask_peer":
            raise LocalError("background 仅用于 ask_peer。")
        payload["background"] = background
    if args.get("files") is not None:
        payload["files"] = args["files"]
    if name == "ask_peer":
        for key in ("target", "participants", "steps", "output"):
            if args.get(key) is not None:
                payload[key] = args[key]
    root = ensure_server()
    for attempt in range(2):
        if watch is not None and watch.cancelled:
            raise CancelledError()
        if attempt:
            try:
                root = ensure_server()
            except (LocalError, *TRANSPORT_ERRORS) as exc:
                failure = str(exc)
                break
        try:
            if root == LEGACY_API and {"background", "files", "steps", "output"}.intersection(payload):
                if attempt:
                    break  # The v1 request may already have committed. Keep its request ID.
                feature = "独立背景" if "background" in payload else "文件交接"
                raise LocalError(f"当前服务不支持{feature}，未发送邀请。请启动新版 PingPong 服务。")
            path = f"{root}/turns"
            if room_id and root == LEGACY_API:
                if name == "ask_peer" and "participants" not in payload and "target" not in payload:
                    payload["participants"] = legacy_recipients(room_id, actor)
            elif room_id:
                path = f"{root}/rooms/{room_id}/turns"
            turn = request("POST", path, payload)
        except TRANSPORT_ERRORS as exc:
            failure = str(exc)
            continue
        data = result_view(turn)
        if first_wait and name == "ask_peer" and data["status"] == "pending":
            data = observe(turn["id"], watch, data, root)
        data["request_id"] = token
        return data
    return {"status": "unconfirmed", "request_id": token, "detail": failure,
            "next": f"请使用原参数及此 request_id 重试 {name}，服务会复用同一次提交。"}


def use_tool(actor, name, args, watch=None, first_wait=True):
    if os.environ.get("TONGXI_RESPONDER") == "1":
        raise LocalError("受邀的发言会自动回到原讨论。")
    if name in ("ask_peer", "post_message"):
        return submit_message(actor, name, args, watch, first_wait)
    if name in ("wait_for_reply", "stop_turn", "retry_turn"):
        turn_id = args.get("turn_id")
        if type(turn_id) is not int or turn_id <= 0:
            raise LocalError("请提供有效的 turn_id。")
        if name == "wait_for_reply":
            return observe(turn_id, watch)
        root = ensure_server()
        action = "stop" if name == "stop_turn" else "retry"
        return result_view(request("POST", f"{root}/turns/{turn_id}/{action}", {}))
    root = ensure_server()
    if name in ("list_room_files", "read_room_file"):
        if root == LEGACY_API:
            raise LocalError("当前服务不支持房间文件。")
        room_id = valid_room_id(args.get("room_id"))
        path = f"{root}/rooms/{room_id}/files"
        if name == "read_room_file":
            file_id = args.get("file_id")
            if type(file_id) is not int or file_id <= 0:
                raise LocalError("请提供有效的 file_id。")
            return request("GET", f"{path}/{file_id}")
        query = {k: args[k] for k in ("limit", "before") if args.get(k) is not None}
        return request("GET", path + "?" + urlencode(query))
    if name == "list_agents":
        return request("GET", root + "/agents")
    if name == "list_rooms":
        rooms = request("GET", root + "/rooms")["rooms"]
        return {"rooms": [{"room_id": r["id"], "title": r["title"], "workspace": r["workspace"]}
                          for r in rooms[:50]]}
    if name == "read_room":
        room_id = valid_room_id(args.get("room_id"))
        query = {"limit": args.get("limit", 30), "include_latest": 1}
        if "before" in args:
            query["before"] = args["before"]
        if root == LEGACY_API:
            page = legacy_page(room_id, query["limit"], query.get("before"))
        else:
            page = request("GET", f"{root}/rooms/{room_id}/messages?" + urlencode(query))
        if page["latest_turn"]:
            page["latest_turn"] = result_view(page["latest_turn"])
        return page
    raise LocalError("未知工具。")


def rpc(actor, msg, watch=None):
    method, params = msg.get("method"), msg.get("params") or {}
    if "id" not in msg:
        return None
    response = {"jsonrpc": "2.0", "id": msg["id"]}
    if method == "initialize":
        versions = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if version in versions else versions[0],
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "local_discussion", "title": APP_NAME, "version": "1.6.0"},
                  "instructions": f"用户邀请 Agent 讨论时使用 ask_peer。你在 {APP_NAME} 里的身份是 {actor}。"
                  f"可用 list_agents 查 ID。{invitation_guide(actor)}"
                  "项目问题请传 workspace。文件评审传 files，有前后依赖的交接传 steps，按需读取返回的文件版本。"}
    elif method == "tools/list":
        result = {"tools": tool_list(actor)}
    elif method == "tools/call":
        try:
            data = use_tool(actor, params.get("name"), params.get("arguments") or {}, watch)
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                      "isError": data.get("status") in ("failed", "unavailable", "unconfirmed")}
        except ServiceError as exc:
            error = {"http_status": exc.status, "code": exc.code, "detail": str(exc), "request_id": exc.request_id}
            result = {"content": [{"type": "text", "text": json.dumps(error, ensure_ascii=False)}], "isError": True}
        except (LocalError, OSError, ValueError, http.client.HTTPException) as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {**response, "error": {"code": -32601, "message": "Method not found"}}
    return {**response, "result": result}


def stdio(actor):
    lock = threading.Lock()
    observers = {}

    def emit(frame):
        # The caller holds the lock for the entire JSONL frame.
        print(json.dumps(frame, ensure_ascii=False), flush=True)

    def dispatch(msg, watch=None):
        try:
            response = rpc(actor, msg, watch)
        except CancelledError:
            response = None
        except (ValueError, TypeError, AttributeError):
            response = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32600, "message": "Invalid request"}}
        with lock:
            if watch is not None:
                if observers.get(msg["id"]) is not watch:
                    return  # The host cancelled this observation or closed its transport.
                del observers[msg["id"]]
            if response is not None:
                emit(response)

    try:
        for raw in sys.stdin.buffer:
            try:
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    raise ValueError("Invalid request")
                if "id" in msg and type(msg["id"]) not in (str, int):
                    raise ValueError("Invalid request ID")
            except (ValueError, TypeError):
                with lock:
                    emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}})
                continue
            method, params = msg.get("method"), msg.get("params")
            if params is None:
                params = {}
            elif not isinstance(params, dict):
                if "id" in msg:
                    with lock:
                        emit({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32602, "message": "Invalid params"}})
                continue
            if method == "notifications/cancelled" and "id" not in msg:
                target = params.get("requestId")
                if type(target) in (str, int):
                    with lock:
                        watch = observers.pop(target, None)
                    if watch is not None:
                        watch.cancel()
            elif method == "tools/call" and "id" in msg and params.get("name") in ("ask_peer", "wait_for_reply"):
                watch = WaitHandle()
                with lock:
                    if msg["id"] in observers:
                        continue
                    observers[msg["id"]] = watch
                # Only long observations leave the reader thread. Stop and ping stay responsive.
                threading.Thread(target=dispatch, args=(msg, watch), daemon=True).start()
            else:
                dispatch(msg)
    finally:
        with lock:
            remaining = list(observers.values())
            observers.clear()
        for watch in remaining:
            watch.cancel()


def main():
    if sys.argv[1:2] == ["agents"]:
        manage_agents(sys.argv[2:])
        return
    parser = argparse.ArgumentParser(description="在本机 agent 之间传递讨论。",
                                     epilog="用 peer.py agents list 查看身份，agents add 注册新 agent。")
    parser.add_argument("actor", help="发起方的 agent ID，或用 start 启动讨论室")
    actions = {"ask": "ask_peer", "post": "post_message", "read": "read_room", "list": "list_rooms",
               "files": "list_room_files", "file": "read_room_file",
               "wait": "wait_for_reply", "stop": "stop_turn", "retry": "retry_turn"}
    parser.add_argument("action", nargs="?", choices=["mcp", *actions])
    parser.add_argument("message", nargs="?")
    parser.add_argument("--background", help="供本轮参考的历史记录或已有判断，背景中的点名和顺序不参与调度")
    parser.add_argument("--workspace")
    parser.add_argument("--room")
    parser.add_argument("--turn", type=int)
    parser.add_argument("--request-id")
    parser.add_argument("--file", dest="files", action="append", help="workspace 内的相对路径，可重复")
    parser.add_argument("--file-id", action="append", type=int, help="已有房间文件的版本 ID")
    parser.add_argument("--output", help="指定交付文件名")
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--before", type=int)
    invite = parser.add_mutually_exclusive_group()
    invite.add_argument("--to", dest="target", help="单独征求一次意见时指定对方的 ID")
    invite.add_argument("--participants", help="用逗号分隔参与者 ID。一起讨论时包含自己的 ID，可在问题中要求独立发言或总结")
    invite.add_argument("--step", action="append", nargs=3, metavar=("AGENT", "OUTPUT", "TASK"),
                        help="指定接手的 Agent、交付路径、任务，按步骤重复使用")
    options = parser.parse_intermixed_args()
    if options.background is not None and options.action != "ask":
        parser.error("--background 仅用于 ask。")
    if options.actor == "start":
        ensure_server()
        print(f"{APP_NAME} 讨论室  {URL}")
        return
    if os.environ.get("TONGXI_RESPONDER") != "1":
        root = ensure_server()
        if not any(a["id"] == options.actor for a in request("GET", root + "/agents")["agents"]):
            parser.error(f"Agent {options.actor} 不可用。用 agents list 查看当前可用的 Agent。")
    if (options.target or options.participants or options.step or options.output) and options.action != "ask":
        parser.error("邀请名单与 ask 一起使用。")
    if options.action == "file" and len(options.file_id or []) != 1:
        parser.error("file 需要用 --file-id 指定一个版本。")
    if options.action == "mcp":
        stdio(options.actor)
        return
    if options.action not in actions:
        parser.error("请选择一个操作。")
    name = actions[options.action]
    members = [s.strip() for s in options.participants.split(",")] if options.participants is not None else None
    steps = [{"agent": key, "output": dest, "task": task} for key, dest, task in options.step or []]
    files = [{"path": path} for path in options.files or []] + [{"id": n} for n in options.file_id or []]
    extra = {"steps": steps or None, "output": options.output, "files": files or None,
             "file_id": options.file_id[0] if options.file_id else None, "limit": options.limit}
    if options.background is not None:
        extra["background"] = options.background
    if options.before is not None:
        extra["before"] = options.before
    data = use_tool(options.actor, name, {"message": options.message, "room_id": options.room, "target": options.target,
                                          "participants": members, **extra,
                                          "workspace": options.workspace, "turn_id": options.turn,
                                          "request_id": options.request_id}, first_wait=False)
    if data.get("status") == "pending":
        print(f"第 {data['turn_id']} 轮 · {data['url']}", file=sys.stderr, flush=True)
    previous = None
    last_error = None
    while data.get("status") == "pending":
        if data.get("detail") and data["detail"] != last_error:
            print(data["detail"], file=sys.stderr, flush=True)
        last_error = data.get("detail")
        action = STAGE_ACTIONS.get(data.get("stage"))
        speaker = data.get("speaker")
        if action and (speaker, action) != previous:
            print(f"{speaker} · {action}" if speaker else action, file=sys.stderr, flush=True)
        previous = (speaker, action)
        data = use_tool(options.actor, "wait_for_reply", {"turn_id": data["turn_id"]})
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if data.get("status") in ("failed", "unavailable", "unconfirmed") or (
        data.get("status") == "stopped" and options.action != "stop"
    ):
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (LocalError, OSError, ValueError, http.client.HTTPException) as error:
        sys.exit(str(error))
