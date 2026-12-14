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
from concurrent.futures import CancelledError

from local import APP_NAME, LocalError, URL, WaitHandle, ensure_server, request
from registry import BUILTINS, manage_agents


def schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def text_arg(description):
    return {"type": "string", "description": description}


ROOM = text_arg("讨论室编号。追问时沿用上次返回的 room_id。")
MESSAGE = text_arg("问题及对方需要的背景，例如相关文件、已有判断和具体分歧。")
WORKSPACE = text_arg("本次讨论涉及项目时传入绝对路径。通用讨论可在首次项目追问时绑定目录。")
TURN = {"type": "integer", "minimum": 1, "description": "ask_peer 已返回的 turn_id。"}
REQUEST_ID = text_arg("提交回执丢失时复用原 request_id 和原参数。新发言可省略。")
TARGET = text_arg("被邀请的 agent ID，可用 list_agents 查询。点名时传入，追问同一位可省略。")
PARTICIPANTS = {"type": "array", "items": {"type": "string"}, "minItems": 1, "uniqueItems": True,
                "description": "群聊参与者的 ID。你也参加时包含自己的 ID。按需追问，需要首位总结时在问题里说明。与 target 二选一。"}
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, json.JSONDecodeError)
DISCUSS = ("单独邀请一位时，用户若希望一起讨论，收到意见后请给出你自己的判断。若有影响结论的分歧或改动需要复核，"
           "用同一 room_id 调用 ask_peer 继续讨论，通常聚焦一两轮。收敛后用 post_message 写回结论，再回复用户。")


def tool_list(actor):
    if os.environ.get("TONGXI_RESPONDER") == "1":
        return []
    tools = [
        {"name": "ask_peer", "description":
         f"以 {actor} 身份邀请本机 agent 讨论、评审或给第二意见，将真实答复带回当前会话。"
         "点名一位用 target。群聊传 participants，按需追问。可在问题里要求独立给意见或最后总结。"
         "沿用原群聊可只传 room_id 和新问题。"
         "新话题省略 room_id，后续讨论复用它。项目问题请传 workspace。"
         "若仍在进行，请主动调用 wait_for_reply，直到收到答复。" + DISCUSS,
         "inputSchema": schema({"message": MESSAGE, "target": TARGET, "participants": PARTICIPANTS, "room_id": ROOM, "workspace": WORKSPACE,
                                "request_id": REQUEST_ID}, ["message"])},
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
        {"name": "read_room", "description": "读取同一讨论室最近的发言。适合另一端加入现有讨论。",
         "inputSchema": schema({"room_id": ROOM}, ["room_id"])},
        {"name": "list_rooms", "description": "列出本机最近的讨论室及项目目录，以便找到要接着聊的话题。",
         "inputSchema": schema({})},
        {"name": "post_message", "description": "将自己的意见或结论直接写入已有讨论记录，另一端可读取。"
         "需要对方回复时使用 ask_peer。",
         "inputSchema": schema({"room_id": ROOM, "message": MESSAGE, "request_id": REQUEST_ID},
                               ["room_id", "message"])},
    ]
    for tool in tools:
        read_only = tool["name"] in ("read_room", "list_rooms", "list_agents", "wait_for_reply")
        tool["annotations"] = {"readOnlyHint": read_only, "destructiveHint": False,
                               "idempotentHint": read_only, "openWorldHint": tool["name"] in ("ask_peer", "retry_turn")}
    return tools


def result_view(turn):
    room_id = turn["room_id"]
    data = {"room_id": room_id, "turn_id": turn["id"], "status": turn["status"],
            "url": f"{URL}/#room/{room_id}"}
    members = turn.get("participants", turn["actors"])
    if len(members) > 1:
        data["participants"] = list(dict.fromkeys(members))
    if turn["status"] == "done":
        replies = turn["messages"][1:]
        if members and not replies:
            data["replies"] = []
            return data
        last = turn["messages"][-1]
        data.update({"from": last["actor"], "reply": last["body"]})
        if len(members) > 1:
            data["summary"] = turn.get("summary", False)
            if not data["summary"]:
                data["replies"] = [{"from": m["actor"], "reply": m["body"]} for m in replies]
        elif len(turn["actors"]) == 1:
            data["next"] = DISCUSS
    elif turn["status"] in ("running", "queued"):
        step = turn["step"]
        speakers = turn.get("speakers") or [turn["actors"][step]]
        data.update({"status": "pending", "phase": turn["status"], "speaker": speakers[0],
                     "speakers": speakers, "step": step + 1, "steps": len(turn["actors"]),
                     "next": "请用此 turn_id 调用 wait_for_reply 等待答复。"})
        if "created" in turn:
            data["seconds_since_submission"] = max(0, int(time.time() - turn["created"] / 1000))
    else:
        data["detail"] = turn["error"] or "本轮已停止。"
        data["next"] = "需要继续时，用此 turn_id 调用 retry_turn，从原步骤恢复。"
    return data


def observe(turn_id, watch, receipt=None):
    try:
        if receipt is None:
            ensure_server()
        turn = request("GET", f"/api/turns/{turn_id}?wait=22", watch=watch)
        return result_view(turn)
    except (LocalError, *TRANSPORT_ERRORS) as exc:
        if watch is not None and watch.cancelled:
            raise CancelledError() from exc
        # A lost observation never invalidates a successful submission.
        data = dict(receipt or {}, turn_id=turn_id)
        if receipt is None or isinstance(exc, LocalError):
            data["status"] = "unavailable"
        data.update({"phase": "reconnecting", "detail": str(exc),
                     "next": "请用此 turn_id 再次调用 wait_for_reply 查询原邀请。"})
        return data


def submit_message(actor, name, args, watch, first_wait):
    if not isinstance(args.get("message"), str) or not args["message"].strip():
        raise LocalError("请提供 message。")
    if name == "post_message" and not args.get("room_id"):
        raise LocalError("请提供 room_id。")
    supplied = args.get("request_id")
    if supplied is not None and not isinstance(supplied, str):
        raise LocalError("request_id 应为字符串。")
    token = supplied if supplied and supplied.strip() else uuid.uuid4().hex
    payload = {"actor": actor, "message": args["message"], "workspace": args.get("workspace"),
               "room_id": args.get("room_id"), "note": name == "post_message", "request_id": token}
    if name == "ask_peer":
        for key in ("target", "participants"):
            if args.get(key) is not None:
                payload[key] = args[key]
    ensure_server()
    for attempt in range(2):
        if watch is not None and watch.cancelled:
            raise CancelledError()
        if attempt:
            try:
                ensure_server()
            except (LocalError, *TRANSPORT_ERRORS) as exc:
                failure = str(exc)
                break
        try:
            turn = request("POST", "/api/turns", payload)
        except TRANSPORT_ERRORS as exc:
            failure = str(exc)
            continue
        data = result_view(turn)
        if first_wait and name == "ask_peer" and data["status"] == "pending":
            data = observe(turn["id"], watch, data)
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
        ensure_server()
        action = "stop" if name == "stop_turn" else "retry"
        return result_view(request("POST", f"/api/turns/{turn_id}/{action}", {}))
    ensure_server()
    if name == "list_agents":
        return request("GET", "/api/agents")
    if name == "list_rooms":
        rooms = request("GET", "/api/rooms")["rooms"]
        return {"rooms": [{"room_id": r["id"], "title": r["title"], "workspace": r["workspace"]}
                          for r in rooms[:50]]}
    if name == "read_room":
        room_id = args.get("room_id")
        if not isinstance(room_id, str) or len(room_id) != 16 or not all(c in "0123456789abcdef" for c in room_id):
            raise LocalError("请提供有效的 room_id。")
        room = request("GET", f"/api/rooms/{room_id}")
        messages = [{**m, "turn_id": t["id"]} for t in room["turns"] for m in t["messages"]]
        return {"room_id": room_id, "title": room["title"], "workspace": room["workspace"],
                "messages": messages[-30:], "total_messages": len(messages),
                "latest_turn": result_view(room["turns"][-1]) if room["turns"] else None}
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
                  "serverInfo": {"name": "local_discussion", "title": APP_NAME, "version": "1.3.0"},
                  "instructions": f"用户邀请 Agent 讨论时使用 ask_peer。你在 {APP_NAME} 里的身份是 {actor}。"
                  "可用 list_agents 查 ID。邀请一位用 target，多人一起讨论用 participants 列出所有发言者。"
                  "请带上必要背景和项目目录。" + DISCUSS}
    elif method == "tools/list":
        result = {"tools": tool_list(actor)}
    elif method == "tools/call":
        try:
            data = use_tool(actor, params.get("name"), params.get("arguments") or {}, watch)
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                      "isError": data.get("status") in ("failed", "unavailable", "unconfirmed")}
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
               "wait": "wait_for_reply", "stop": "stop_turn", "retry": "retry_turn"}
    parser.add_argument("action", nargs="?", choices=["mcp", *actions])
    parser.add_argument("message", nargs="?")
    parser.add_argument("--workspace")
    parser.add_argument("--room")
    parser.add_argument("--turn", type=int)
    parser.add_argument("--request-id")
    invite = parser.add_mutually_exclusive_group()
    invite.add_argument("--to", dest="target", help="指定要邀请的 agent ID")
    invite.add_argument("--participants", help="群聊参与者的 ID，用逗号分隔。可在问题中指定独立发言或总结")
    options = parser.parse_intermixed_args()
    if options.actor == "start":
        ensure_server()
        print(f"{APP_NAME} 讨论室  {URL}")
        return
    if options.actor not in BUILTINS and os.environ.get("TONGXI_RESPONDER") != "1":
        ensure_server()
        if not any(a["id"] == options.actor for a in request("GET", "/api/agents")["agents"]):
            parser.error(f"未注册的 agent {options.actor}。可用 agents add 注册。")
    if (options.target is not None or options.participants is not None) and options.action != "ask":
        parser.error("邀请名单与 ask 一起使用。")
    if options.action == "mcp":
        stdio(options.actor)
        return
    if options.action not in actions:
        parser.error("请选择一个操作。")
    name = actions[options.action]
    members = [s.strip() for s in options.participants.split(",")] if options.participants is not None else None
    data = use_tool(options.actor, name, {"message": options.message, "room_id": options.room, "target": options.target,
                                          "participants": members,
                                          "workspace": options.workspace, "turn_id": options.turn,
                                          "request_id": options.request_id}, first_wait=False)
    if data.get("status") == "pending":
        print(f"第 {data['turn_id']} 轮 · {data['url']}", file=sys.stderr, flush=True)
    while data.get("status") == "pending":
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
