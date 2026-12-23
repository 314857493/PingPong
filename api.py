"""HTTP resource contract. Legacy routes and v1 share the same service operations."""

import re
from dataclasses import dataclass
from typing import Optional

from errors import Problem
from handoff import FILE_FIELDS
from local import API, SERVICE


PAGE_SIZE = 30
ROOM = re.compile(r"/rooms/([0-9a-f]{16})(?:/(turns|messages|events))?")
FILES = re.compile(r"/rooms/([0-9a-f]{16})/files(?:/([0-9]+))?")
TURN = re.compile(r"/turns/([0-9]+)(?:/(stop|retry))?")
TURN_FIELDS = {"message", "background", "actor", "request_id", "room_id", "first", "target",
               "participants", "note", "workspace"} | FILE_FIELDS


@dataclass(frozen=True)
class Subscription:
    room_id: str
    limit: Optional[int] = None


def number(value, name, minimum=1, maximum=2**63 - 1):
    if not re.fullmatch(r"[0-9]{1,19}", value) or not minimum <= int(value) <= maximum:
        raise Problem(f"{name} 应为 {minimum} 到 {maximum} 之间的整数。", 400, "invalid_parameter")
    return int(value)


def page(query):
    limit = number(query.get("limit", str(PAGE_SIZE)), "limit", maximum=100)
    before = number(query["before"], "before") if "before" in query else None
    return limit, before


def check_fields(payload, allowed):
    unknown = payload.keys() - allowed
    if unknown:
        raise Problem("不支持的字段 " + "、".join(sorted(unknown)), 400, "unknown_field")


def dispatch(rooms, method, path, query, data, web, disconnected):
    """Return a JSON resource or an SSE subscription. v1 adds bounded reads and scoped writes."""
    v1 = path.startswith(API + "/")
    path = path[len(API if v1 else "/api"):]
    room, turn = ROOM.fullmatch(path), TURN.fullmatch(path)
    files = FILES.fullmatch(path) if v1 else None
    if method == "GET":
        if path == "/health":
            health = {"service": SERVICE}
            if v1 or query.get("include_version") == "1":
                health["api_version"] = "v1"
            return 200, health
        if path == "/agents":
            return 200, {"agents": rooms.list_agents(include_capabilities=v1)}
        if path == "/rooms":
            return 200, {"rooms": rooms.list_rooms()}
        if path == "/events":
            return 200, Subscription(query.get("room", ""), PAGE_SIZE if v1 else None)
        if path == "/snapshot" and not v1:
            return 200, rooms.snapshot(query.get("room", ""), query.get("since", ""), 22)
        if files:
            if files[2]:
                return 200, rooms.read_room_file(files[1], number(files[2], "file_id"))
            return 200, rooms.list_room_files(files[1], *page(query))
        if room:
            room_id, resource = room.groups()
            if not resource:
                return 200, rooms.room(room_id, *page(query)) if v1 else rooms.room(room_id)
            if v1 and resource == "messages":
                latest = number(query.get("include_latest", "0"), "include_latest", 0, 1)
                return 200, rooms.message_page(room_id, *page(query), include_latest=latest)
            if v1 and resource == "events":
                return 200, Subscription(room_id, PAGE_SIZE)
        if turn and not turn[2]:
            wait = query.get("wait", "0")
            seconds = number(wait, "wait", 0, 25) if v1 else min(25, max(0, int(wait)))
            return 200, rooms.turn(number(turn[1], "turn_id"), seconds, disconnected)
    elif method == "POST":
        if path == "/rooms" and v1:
            check_fields(data, {"title", "request_id", "workspace"})
            result = rooms.create_room(data)
            return 201, {**result, "request_id": data["request_id"]}
        if path == "/turns" or (v1 and room and room[2] == "turns"):
            if web and data.get("actor", "you") != "you":
                raise Problem("网页发言使用你的身份。", 403)
            if v1:
                check_fields(data, TURN_FIELDS)
                if room:
                    if data.get("room_id", room[1]) != room[1]:
                        raise Problem("讨论编号与接口路径不一致。", 400, "room_mismatch")
                    data = {**data, "room_id": room[1]}
                elif data.get("room_id"):
                    raise Problem("请向指定房间的 turns 接口提交追问。", 400, "room_mismatch")
            elif "background" in data:
                raise Problem("独立背景需要使用 /api/v1。")
            elif FILE_FIELDS.intersection(data):
                raise Problem("文件交接需要使用 /api/v1。")
            result = rooms.submit(data, web=web)
            if v1:
                status = 202 if result["status"] in ("queued", "running") else 200
                return status, {**result, "request_id": data["request_id"]}
            return 200, result
        if turn and turn[2]:
            if v1:
                check_fields(data, set())
            return 200, rooms.change_turn(number(turn[1], "turn_id"), turn[2])
    if v1 and (room or turn or files or path in ("/health", "/agents", "/events", "/turns")):
        raise Problem("该资源不支持此请求方法。", 405)
    raise Problem("找不到该资源。", 404)
