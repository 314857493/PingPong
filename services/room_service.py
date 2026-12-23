"""Room membership, invitations and read models shared by both API versions."""

import hashlib
import json
import time
from pathlib import Path

from discussion import Schedule, discussion_members, participants
from errors import Problem, public_turn_error
from handoff import FILE_FIELDS, capture_files, file_path, steps_for


def request_token(payload):
    token = payload.get("request_id")
    if not isinstance(token, str) or not token.strip() or len(token) > 100:
        raise Problem("缺少有效的请求编号。", 400, "invalid_request_id")
    return token


def turn_fingerprint(payload, actor, text, room_id, workspace, background):
    # Hash what was requested, before defaults, membership and workspace binding
    # are resolved. Replays don't depend on today's set of installed agents.
    intent = [room_id, workspace, actor, text, payload.get("note", False),
              payload.get("first"), payload.get("target"), payload.get("participants")]
    extra = {k: payload[k] for k in FILE_FIELDS if k in payload}
    if background:  # Preserve pre-upgrade hashes for invitations without background.
        extra["background"] = background
    if extra:
        intent.append(extra)
    digest = hashlib.sha256()
    for chunk in json.JSONEncoder(separators=(",", ":"), sort_keys=True).iterencode(intent):
        digest.update(chunk.encode())
    return digest.hexdigest()


def project_path(payload):
    workspace = payload.get("workspace")
    if workspace is None or workspace == "":
        return ""
    if not isinstance(workspace, str):
        raise Problem("项目目录应为本机绝对路径。")
    try:
        path = Path(workspace).expanduser()
        if path.is_absolute():
            return str(path.resolve())
    except (RuntimeError, OSError, ValueError):
        pass
    raise Problem("找不到该项目目录，请传入本机上已有的绝对路径。", 400, "invalid_workspace")


def check_directory(workspace):
    if workspace and not Path(workspace).is_dir():
        raise Problem("找不到该项目目录，请传入本机上已有的绝对路径。", 400, "invalid_workspace")


class RoomService:
    def __init__(self, repo, registry, bus, scheduler):
        self.repo, self.registry, self.bus, self.scheduler = repo, registry, bus, scheduler
        self.changed = bus.changed
        self.catalog = registry.all()

    def resume_queues(self):
        with self.changed:
            for room_id in self.repo.queued_rooms():
                self.schedule(room_id)

    def schedule(self, room_id):
        self.scheduler.schedule(room_id)

    def turn_view(self, row, messages=None):
        schedule = Schedule.load(row)
        step = row["step"] or 0
        speakers = self.scheduler.speakers(row, schedule)
        details = {"steps": schedule.steps} if schedule.steps else {}
        if schedule.input_notices:
            details["input_notices"] = schedule.input_notices
        if row["status"] in ("queued", "running"):
            details["stage"] = schedule.stage(step)
        if schedule.output:
            details["output"] = schedule.output
        return {**details, "id": row["id"], "room_id": row["room_id"], "status": row["status"],
                "error": public_turn_error(row["error"]), "actors": schedule.actors, "step": step,
                "participants": participants(row), "speakers": speakers,
                "summary": schedule.closing and row["status"] == "done",
                "created": row["created"], "workspace": row["workspace"],
                "messages": self.repo.messages(row["id"]) if messages is None else messages}

    def list_rooms(self):
        with self.changed:
            return self.repo.list_rooms()

    def list_agents(self, include_removed=False, include_capabilities=False):
        with self.changed:
            agents = self.registry.all()
            if self.catalog != agents:
                self.catalog = agents
                self.bus.publish()
            return [agent.public(include_capabilities) for agent in agents.values()
                    if include_removed or agent.command is not None]

    def room(self, room_id, limit=None, before=None):
        with self.changed:
            result = self.repo.room_row(room_id, include_inputs=True)
            history, cursor = self.repo.room_history(room_id, limit, before)
            turns = [self.turn_view(row, messages) for row, messages in history]
            result["turns"] = turns
            if limit:
                result["next_before"] = cursor
            last = next((t for t in reversed(turns) if t["participants"] and t["messages"]), None)
            if before or (cursor and not last):
                sender, plan = self.repo.last_discussion(room_id, "you")
            elif last:
                sender, plan = last["messages"][0]["actor"], last["participants"]
            else:
                sender, plan = None, []
            result["participants"] = discussion_members(sender, plan)
            return result

    def message_page(self, room_id, limit, before=None, include_latest=False):
        with self.changed:
            room = self.repo.room_row(room_id)
            messages, cursor = self.repo.message_page(room_id, limit, before)
            page = {"room_id": room_id, "title": room["title"], "workspace": room["workspace"],
                    "messages": messages, "next_before": cursor}
            if include_latest:
                latest = self.repo.latest_turn(room_id)
                page["total_messages"] = self.repo.message_count(room_id)
                page["latest_turn"] = self.turn_view(latest) if latest else None
            return page

    def version(self):
        return self.bus.version()

    def list_room_files(self, room_id, limit=30, before=None):
        with self.changed:
            self.repo.room_row(room_id)
            return self.repo.files.page(room_id, limit, before)

    def read_room_file(self, room_id, file_id):
        with self.changed:
            return self.repo.files.read(room_id, file_id)

    def snapshot(self, room_id, since, wait):
        with self.changed:
            if since and since == self.version():
                self.changed.wait_for(lambda: self.version() != since or self.bus.closing, timeout=wait)
            agents = self.list_agents(True)
            if self.version() == since:
                return {"revision": since, "unchanged": True}
            return {"revision": self.version(), "rooms": self.list_rooms(), "agents": agents,
                    "room": self.room(room_id) if room_id else None}

    def events(self, room_id, heartbeat=12, limit=None):
        def snapshot(ids):
            if limit is None:
                return self.snapshot(room_id, "", 0)
            agents = self.list_agents(True, include_capabilities=True)
            if ids is None:
                room = self.room(room_id, limit) if room_id else None
            else:
                room = self.repo.room_row(room_id, include_inputs=True)
                sender, plan = self.repo.last_discussion(room_id, "you")
                room["participants"] = discussion_members(sender, plan)
                room["turns"] = [self.turn_view(row, messages)
                                 for row, messages in self.repo.changed_turns(room_id, ids)]
            running = self.repo.running_turn(room_id) if room_id else None
            data = {"revision": self.version(), "rooms": self.list_rooms(), "agents": agents, "room": room,
                    "running": running}
            if ids is None and running and running < (room["next_before"] or 0):
                data["active_turn"] = self.turn_view(self.repo.turn_row(running))
            return data

        return self.bus.subscribe(room_id, heartbeat, snapshot, self.list_agents, self.list_rooms,
                                  incremental=limit is not None)

    def turn(self, turn_id, wait=0, disconnected=None):
        deadline = time.monotonic() + wait
        with self.changed:
            row = self.repo.turn_row(turn_id)
            prior_error = row["error"]
            while row["status"] in ("running", "queued") and not self.bus.closing:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if disconnected and disconnected():
                    raise ConnectionAbortedError("Waiter disconnected")
                self.changed.wait(min(remaining, 1) if disconnected else remaining)
                row = self.repo.turn_row(turn_id)
                if row["error"] and row["error"] != prior_error:
                    break  # A poll can still be running after one speaker failed.
            return self.turn_view(row)

    def participants_for(self, payload, actor, room_id, saved, available):
        first = payload.get("first")
        target = payload.get("target")
        members = payload.get("participants")
        if payload.get("note"):
            if any(value is not None for value in (first, target, members)):
                raise Problem("仅记录消息时不能指定发言者。")
            return []
        if first is not None and actor != "you":
            raise Problem("客户端邀请请使用 target 或 participants。")
        if members is not None:
            if target is not None or first is not None:
                raise Problem("participants 按发言顺序列出所有人，请单独使用。")
            if not isinstance(members, list) or not members or not all(isinstance(p, str) and p for p in members):
                raise Problem("请至少选择一位已注册的 Agent。")
            if len(set(members)) != len(members):
                raise Problem("参与者名单中的每个 Agent 只需出现一次。")
            return members
        if target is not None:
            return [first, target] if first is not None else [target]
        if saved is not None:
            # Pre-migration replays can only match the saved invitation. An
            # empty plan denotes a note and cannot serve as a default invite.
            return saved if saved and (first is None or first == saved[0]) else None
        if not available:
            raise Problem("没有可用的 Agent。请安装客户端或注册本机命令。")

        sender, prior = self.repo.last_discussion(room_id, first if first is not None else actor)
        if room_id and not prior and actor != "you" and self.repo.latest_turn(room_id):
            raise Problem("本讨论还没有邀请记录，请指定讨论对象。", 400, "recipient_required")
        group = len(prior) >= 3 or (len(prior) > 1 and sender != "you")
        newcomer = actor != sender and actor not in prior
        if prior and first is None and (group or newcomer or actor == "you"):
            roster = discussion_members(sender, prior) if newcomer or actor == "you" else prior
            remaining = [key for key in roster if key in available]
            if any(key != actor for key in remaining):
                return remaining
            raise Problem("原讨论的参与者暂不可用，请指定新的讨论对象。", 400, "participants_unavailable")

        if first is None:
            first = available[0] if actor == "you" else actor
        # A follow-up must not silently go to a stranger when the original peer is missing.
        candidates = [sender, *prior] if prior else available
        target = next((key for key in candidates if key in available and key != first), None)
        if actor == "you":
            return [first, target] if target else [first]
        if target is None:
            raise Problem("没有其他可用的讨论对象，请检查参与者或指定新的邀请对象。")
        return [target]

    def create_room(self, payload):
        token = request_token(payload)
        title = payload.get("title")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 120:
            raise Problem("请提供 1 到 120 个字符的讨论标题。")
        title = title.strip()
        workspace = project_path(payload)
        with self.changed:
            old = self.repo.find_room(token)
            if old:
                if old["title"] != title or old["original_workspace"] != workspace:
                    raise Problem("此请求编号已用于另一场讨论。", 409, "request_conflict")
                return dict(self.repo.room_row(old["id"]))
            if self.repo.find_turn(token):
                raise Problem("此请求编号已用于发言。", 409, "request_conflict")
            check_directory(workspace)
            room = self.repo.create_room(token, title, workspace)
            self.bus.publish(room["id"])
            return dict(room)

    def submit(self, payload, web=False):
        actor = payload.get("actor", "you")
        text = payload.get("message")
        room_id = payload.get("room_id")
        token = request_token(payload)
        if not isinstance(actor, str) or not isinstance(text, str) or not text.strip():
            raise Problem("请输入要讨论的内容。")
        text = text.strip()
        if not isinstance(payload.get("note", False), bool):
            raise Problem("note 应为布尔值。")
        background = payload.get("background", "")
        if not isinstance(background, str):
            raise Problem("background 应为字符串。")
        if not background.strip():
            background = ""
        if background and payload.get("note"):
            raise Problem("仅记录消息时请把背景写在正文中。")
        if len(text) + len(background) > 32000:
            raise Problem("单条发言和背景合计最多 32,000 个字符。")
        if room_id is None:
            room_id = ""
        if not isinstance(room_id, str):
            raise Problem("讨论编号无效。")
        workspace = project_path(payload)
        fingerprint = turn_fingerprint(payload, actor, text, room_id, workspace, background)
        # An identical replay must still work if its original project has moved.
        # Snapshot sources without holding the room lock, then check the key again.
        files = None
        merge = "add_files" in payload
        if merge and "files" in payload:
            raise Problem("请用 files 选择本轮材料，或用 add_files 追加文件。")
        if "files" in payload or merge:
            with self.changed:
                existing = self.repo.find_turn(token)
                if not existing:
                    bound = self.repo.room_row(room_id)["workspace"] if room_id else ""
                    if workspace and bound and workspace != bound:
                        raise Problem("本讨论属于其他工作目录。", 400, "workspace_mismatch")
            if not existing:
                files = capture_files(payload["add_files" if merge else "files"], workspace or bound, web)
        with self.changed:
            old = self.repo.find_turn(token)
            if old:
                if old["request_hash"]:
                    matches = old["request_hash"] == fingerprint
                elif background or any(k in payload for k in FILE_FIELDS):
                    matches = False
                else:
                    # Older databases retained resolved recipients, but not how they were chosen.
                    saved = participants(old)
                    plan = self.participants_for(payload, actor, room_id, saved, [])
                    first = self.repo.messages(old["id"])[0]
                    matches = (first["body"] == text and first["actor"] == actor and saved == plan
                               and self.repo.original_room_id(old) == room_id
                               and (old["workspace"] == workspace or (room_id and not workspace)))
                if not matches:
                    raise Problem("此请求编号已用于另一条发言。", 409, "request_conflict")
                return self.turn_view(old)
            if self.repo.find_room(token):
                raise Problem("此请求编号已用于建房。", 409, "request_conflict")
            room = self.repo.room_row(room_id) if room_id else None
            agents = self.registry.all()
            available = [key for key, agent in agents.items() if agent.command]
            steps = steps_for(payload)
            output = file_path(payload["output"]) if "output" in payload else ""
            plan = (list(dict.fromkeys(s["agent"] for s in steps)) if steps else
                    self.participants_for(payload, actor, room_id, None, available))
            for key in (plan if actor == "you" else [actor, *plan]):
                if not isinstance(key, str) or key not in agents:
                    raise Problem(f"未注册的 agent {key}。可用 list_agents 查看可邀请的身份。", 400, "unknown_agent")
                if key not in available:
                    raise Problem(f"{agents[key].name} 暂不可用，请检查本机安装或注册。", 400, "agent_unavailable")
            if not steps and ((len(plan) == 1 and plan[0] == actor) or (len(plan) > 1 and plan[0] == plan[1])):
                raise Problem("请选择不同的发言者。")
            check_directory(workspace)
            schedule = Schedule.start(plan, text, agents, actor, steps=steps, output=output)
            for key in schedule.actors:
                if key not in plan:
                    if key not in agents or agents[key].command is None:
                        raise Problem(f"没有可用的 Agent「{key}」，请检查点名。")
                    raise Problem(f"请先勾选 {agents[key].name} 再点名。")
            if room:
                if workspace and room["workspace"] and workspace != room["workspace"]:
                    raise Problem("本讨论属于其他工作目录。请沿用原目录或发起新讨论。", 400, "workspace_mismatch")
                workspace = workspace or room["workspace"]
            row, interrupted = self.repo.submit(room_id, workspace, token, actor, text, plan, schedule,
                                                actor == "you" and not payload.get("note"), fingerprint, files, merge,
                                                background=background)
            room_id = row["room_id"]
            for turn_id in interrupted:
                self.scheduler.cancel(room_id, turn_id)
            self.bus.publish(room_id, row["id"], *interrupted)
            if schedule.actors:
                self.schedule(room_id)
            return self.turn_view(row)

    def change_turn(self, turn_id, action):
        with self.changed:
            row = self.repo.turn_row(turn_id)
            room_id = row["room_id"]
            if action == "stop" and row["status"] in ("running", "queued"):
                self.repo.set_status(turn_id, "stopped")
                self.scheduler.cancel(room_id, turn_id)
            elif action == "retry" and row["status"] in ("stopped", "failed"):
                self.repo.set_status(turn_id, "queued")
                self.schedule(room_id)
            else:
                return self.turn_view(row)
            self.bus.publish(room_id, turn_id)
            return self.turn_view(self.repo.turn_row(turn_id))

    def shutdown(self):
        self.scheduler.shutdown()
