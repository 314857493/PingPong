"""Persistent rooms and a single ordered response queue per room."""

import json
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from agents import Invocation, prompt_for
from discussion import Schedule, TURN_SECONDS
from local import DATA, private_dir
from registry import Registry


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def now():
    return time.time_ns() // 1_000_000


def participants(row):
    # Older rows stored the entire outward and return sequence in plan.
    return list(dict.fromkeys(json.loads(row["plan"])))


class Rooms:
    def __init__(self):
        private_dir()
        self.empty_workspace = DATA / "empty-workspace"
        self.empty_workspace.mkdir(exist_ok=True)
        self.db = sqlite3.connect(DATA / "rooms.sqlite3", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.registry = Registry(self.db)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS rooms(
                id TEXT PRIMARY KEY, title TEXT NOT NULL, workspace TEXT NOT NULL,
                created INTEGER NOT NULL, updated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS turns(
                id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, room_id TEXT NOT NULL REFERENCES rooms(id),
                plan TEXT NOT NULL, step INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL,
                workspace TEXT NOT NULL DEFAULT '', schedule TEXT
            );
            CREATE INDEX IF NOT EXISTS room_queue ON turns(room_id, status, id);
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY, turn_id INTEGER NOT NULL REFERENCES turns(id),
                actor TEXT NOT NULL, body TEXT NOT NULL, created INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS turn_messages ON messages(turn_id, id);
        """)
        with self.db:
            # Keep the schema change and its historical backfill in the same transaction.
            self.db.execute("BEGIN IMMEDIATE")
            columns = {col["name"] for col in self.db.execute("PRAGMA table_info(turns)")}
            if "schedule" not in columns:
                self.db.execute("ALTER TABLE turns ADD COLUMN schedule TEXT")
            if "workspace" not in columns:
                self.db.execute("ALTER TABLE turns ADD COLUMN workspace TEXT NOT NULL DEFAULT ''")
                self.db.execute("UPDATE turns SET workspace=(SELECT workspace FROM rooms WHERE id=turns.room_id)")
            self.db.execute("UPDATE turns SET status='failed', error=? WHERE status='running'",
                            ("本地服务在答复途中退出。可以从这一位继续。",))
        self.changed = threading.Condition(threading.RLock())
        self.generation = uuid.uuid4().hex[:12]
        self.serial = 0
        self.workers = set()
        self.active = {}
        self.closing = False
        self.catalog_version = self.data_version()

    def data_version(self):
        return self.db.execute("PRAGMA data_version").fetchone()[0]

    def version(self):
        return f"{self.generation}.{self.serial}.{self.data_version()}"

    def publish(self):
        self.serial += 1
        self.changed.notify_all()

    def resume_queues(self):
        with self.changed:
            for row in self.db.execute("SELECT DISTINCT room_id FROM turns WHERE status='queued'").fetchall():
                self.schedule(row["room_id"])

    def schedule(self, room_id):
        if room_id not in self.workers and not self.closing:
            self.workers.add(room_id)
            threading.Thread(target=self.work, args=(room_id,), daemon=True).start()

    def room_row(self, room_id):
        row = self.db.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
        if row is None:
            raise Problem("找不到这场讨论。", 404)
        return row

    def turn_row(self, turn_id):
        row = self.db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
        if row is None:
            raise Problem("找不到这一轮发言。", 404)
        return row

    def messages(self, turn_id):
        return [dict(row) for row in self.db.execute(
            "SELECT id, actor, body, created FROM messages WHERE turn_id=? ORDER BY id", (turn_id,))]

    def turn_view(self, row):
        schedule = Schedule.load(row)
        step = row["step"] or 0
        speakers = list(self.active.get(row["id"], {})) if row["status"] == "running" else []
        return {"id": row["id"], "room_id": row["room_id"], "status": row["status"],
                "error": row["error"], "actors": schedule.actors, "step": step,
                "participants": participants(row),
                "speakers": speakers or schedule.batch(step),
                "summary": schedule.closing and row["status"] == "done",
                "created": row["created"], "workspace": row["workspace"], "messages": self.messages(row["id"])}

    def list_rooms(self):
        with self.changed:
            return [dict(row) for row in self.db.execute("""
                SELECT r.*, EXISTS(SELECT 1 FROM turns t WHERE t.room_id=r.id
                    AND t.status IN ('running','queued')) AS busy FROM rooms r
                ORDER BY updated DESC, created DESC, rowid DESC
            """)]

    def list_agents(self, include_removed=False):
        with self.changed:
            revision = self.data_version()
            if self.catalog_version != revision:
                self.catalog_version = revision
                self.changed.notify_all()
            return [agent.public() for agent in self.registry.all().values()
                    if include_removed or agent.command is not None]

    def room(self, room_id):
        with self.changed:
            result = dict(self.room_row(room_id))
            turns = self.db.execute("SELECT * FROM turns WHERE room_id=? ORDER BY id", (room_id,)).fetchall()
            result["turns"] = [self.turn_view(row) for row in turns]
            return result

    def snapshot(self, room_id, since, wait):
        with self.changed:
            if since and since == self.version():
                self.changed.wait_for(lambda: self.version() != since or self.closing, timeout=wait)
                if self.version() == since:
                    return {"revision": since, "unchanged": True}
            return {"revision": self.version(), "rooms": self.list_rooms(), "agents": self.list_agents(True),
                    "room": self.room(room_id) if room_id else None}

    def turn(self, turn_id, wait=0, disconnected=None):
        deadline = time.monotonic() + wait
        with self.changed:
            row = self.turn_row(turn_id)
            while row["status"] in ("running", "queued") and not self.closing:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if disconnected and disconnected():
                    raise ConnectionAbortedError("Waiter disconnected")
                self.changed.wait(min(remaining, 1) if disconnected else remaining)
                row = self.turn_row(turn_id)
            return self.turn_view(row)

    def last_discussion(self, room_id, speaker):
        turns = self.db.execute("""
            SELECT t.plan, (SELECT actor FROM messages WHERE turn_id=t.id ORDER BY id LIMIT 1) AS sender
            FROM turns t WHERE t.room_id=? AND t.plan!='[]' ORDER BY t.id DESC
        """, (room_id,))
        recent_group = (None, [])
        for turn in turns:
            plan = participants(turn)
            if speaker == "you" or speaker == turn["sender"] or speaker in plan:
                return turn["sender"], plan
            if not recent_group[1] and len(plan) >= 3:
                recent_group = (turn["sender"], plan)
        return recent_group

    def participants_for(self, payload, actor, room_id, saved):
        if payload.get("note"):
            return []
        members = payload.get("participants")
        if members is not None:
            if payload.get("target") is not None or payload.get("first") is not None:
                raise Problem("participants 按发言顺序列出所有人，请单独使用。")
            if not isinstance(members, list) or not members or not all(isinstance(p, str) and p for p in members):
                raise Problem("请至少选择一位已注册的 Agent。")
            if len(set(members)) != len(members):
                raise Problem("参与者名单中的每个 Agent 只需出现一次。")
            return members
        first = payload.get("first", "agy") if actor == "you" else actor
        target = payload.get("target")
        if target is None:
            if saved and "first" not in payload:
                return saved
            sender, prior = (actor, saved) if saved else self.last_discussion(room_id, payload.get("first", actor))
            continuing_group = len(prior) >= 3 or (len(prior) > 1 and sender != "you")
            if prior and "first" not in payload and (continuing_group or actor == sender == "you"):
                return prior
            target = next((p for p in [sender, *prior] if p and p not in (first, "you")), None)
            if target is None:
                target = "agy" if first == "codex" else "codex"
        if actor == "you" and ("first" in payload or "target" not in payload):
            return [first, target]
        return [target]

    def submit(self, payload):
        actor = payload.get("actor", "you")
        text = payload.get("message")
        room_id = payload.get("room_id") or ""
        token = payload.get("request_id")
        if not isinstance(actor, str) or not isinstance(text, str) or not text.strip():
            raise Problem("请输入要讨论的内容。")
        text = text.strip()
        if len(text) > 32000:
            raise Problem("单条发言最多 32,000 个字符。")
        if not isinstance(token, str) or not token.strip() or len(token) > 100:
            raise Problem("缺少有效的请求编号。")
        if not isinstance(room_id, str):
            raise Problem("讨论编号无效。")
        workspace = payload.get("workspace") or ""
        if not isinstance(workspace, str):
            raise Problem("项目目录应为本机绝对路径。")
        if workspace:
            path = Path(workspace).expanduser()
            if not path.is_absolute():
                raise Problem("找不到该项目目录，请传入本机上已有的绝对路径。")
            workspace = str(path.resolve())
        with self.changed:
            old = self.db.execute("SELECT * FROM turns WHERE token=?", (token,)).fetchone()
            saved = participants(old) if old else None
            plan = self.participants_for(payload, actor, room_id, saved)
            if old:
                first_message = self.messages(old["id"])[0]
                if (first_message["body"] != text or first_message["actor"] != actor
                        or (room_id and old["room_id"] != room_id)
                        or (workspace and old["workspace"] != workspace)
                        or saved != plan):
                    raise Problem("此请求编号已用于另一条发言。", 409)
                return self.turn_view(old)
            agents = self.registry.all()
            for key in (plan if actor == "you" else [actor, *plan]):
                if not isinstance(key, str) or key not in agents or agents[key].command is None:
                    raise Problem(f"未注册的 agent {key}。可用 list_agents 查看可邀请的身份。")
            if (len(plan) == 1 and plan[0] == actor) or (len(plan) > 1 and plan[0] == plan[1]):
                raise Problem("请选择不同的发言者。")
            if workspace and not Path(workspace).is_dir():
                raise Problem("找不到该项目目录，请传入本机上已有的绝对路径。")
            schedule = Schedule.start(plan, text, agents, actor)
            for key in schedule.actors:
                if key not in plan:
                    if key not in agents or agents[key].command is None:
                        raise Problem(f"没有可用的 Agent「{key}」，请检查点名。")
                    raise Problem(f"请先勾选 {agents[key].name} 再点名。")
            created = now()
            interrupted = []
            with self.db:
                if room_id:
                    room = self.room_row(room_id)
                    if workspace and room["workspace"] and workspace != room["workspace"]:
                        raise Problem("本讨论属于其他工作目录。请沿用原目录或发起新讨论。")
                    if workspace and not room["workspace"]:
                        self.db.execute("UPDATE rooms SET workspace=? WHERE id=?", (workspace, room_id))
                    workspace = workspace or room["workspace"]
                    if actor == "you" and not payload.get("note"):
                        interrupted = [r["id"] for r in self.db.execute(
                            "SELECT id FROM turns WHERE room_id=? AND status IN ('running','queued')", (room_id,))]
                        self.db.executemany("UPDATE turns SET status='stopped' WHERE id=?",
                                            [(tid,) for tid in interrupted])
                else:
                    room_id = uuid.uuid4().hex[:16]
                    title = " ".join(text.splitlines()).strip()[:56]
                    self.db.execute("INSERT INTO rooms VALUES(?,?,?,?,?)",
                                    (room_id, title, workspace, created, created))
                turn_id = self.db.execute("""
                    INSERT INTO turns(token,room_id,plan,status,created,workspace,schedule) VALUES(?,?,?,?,?,?,?)
                """, (token, room_id, json.dumps(plan), "queued" if schedule.actors else "done",
                      created, workspace, schedule.dump())).lastrowid
                self.db.execute("INSERT INTO messages(turn_id,actor,body,created) VALUES(?,?,?,?)",
                                (turn_id, actor, text, created))
                self.db.execute("UPDATE rooms SET updated=? WHERE id=?", (created, room_id))
            for tid in interrupted:
                self.cancel_active(tid)
            self.publish()
            if schedule.actors:
                self.schedule(room_id)
            return self.turn_view(self.turn_row(turn_id))

    def cancel_active(self, turn_id):
        for invocation in self.active.get(turn_id, {}).values():
            invocation.cancel()

    def change_turn(self, turn_id, action):
        with self.changed:
            row = self.turn_row(turn_id)
            if action == "stop":
                if row["status"] in ("running", "queued"):
                    with self.db:
                        self.db.execute("UPDATE turns SET status='stopped', error='' WHERE id=?", (turn_id,))
                    self.cancel_active(turn_id)
            elif action == "retry":
                if row["status"] in ("stopped", "failed"):
                    with self.db:
                        self.db.execute("UPDATE turns SET status='queued', error='' WHERE id=?", (turn_id,))
                    self.schedule(row["room_id"])
            self.publish()
            return self.turn_view(self.turn_row(turn_id))

    def history_for(self, room_id, turn_id, independent):
        # Independent speakers see identical context even across batches or retries.
        # In both modes, later questions must never leak into this turn.
        opening = self.db.execute("SELECT id,turn_id,actor,body FROM messages WHERE turn_id=? ORDER BY id LIMIT 1",
                                  (turn_id,)).fetchone()
        latest = turn_id - 1 if independent else turn_id
        history = self.db.execute("""
            SELECT m.id,m.turn_id,m.actor,m.body FROM messages m JOIN turns t ON t.id=m.turn_id
            WHERE t.room_id=? AND t.id<=? ORDER BY t.id DESC,m.id DESC LIMIT 150
        """, (room_id, latest)).fetchall()[::-1]
        if independent:
            history.append(opening)
        elif history[0]["turn_id"] == turn_id and history[0]["id"] != opening["id"]:
            history.insert(0, opening)
        return history

    @staticmethod
    def run_batch(jobs, workspace):
        def invoke(actor):
            invocation, prompt = jobs[actor]
            try:
                return actor, invocation.run(actor, prompt, workspace), ""
            except (OSError, RuntimeError, ValueError) as exc:
                return actor, "", str(exc)

        if len(jobs) == 1:
            yield invoke(next(iter(jobs)))
            return
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            for result in as_completed([pool.submit(invoke, actor) for actor in jobs]):
                yield result.result()

    def work(self, room_id):
        current, deadline = None, 0
        while True:
            with self.changed:
                row = self.db.execute("""
                    SELECT * FROM turns WHERE room_id=? AND status='queued' ORDER BY id LIMIT 1
                """, (room_id,)).fetchone()
                if row is None or self.closing:
                    self.workers.discard(room_id)
                    return
                turn_id, step = row["id"], row["step"] or 0
                if current != turn_id:
                    current, deadline = turn_id, time.monotonic() + TURN_SECONDS
                schedule = Schedule.load(row)
                stage = schedule.stage(step)
                workspace = row["workspace"] or str(self.empty_workspace)
                history = self.history_for(room_id, turn_id, stage == "poll")
                agents = self.registry.all()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    with self.db:
                        self.db.execute("UPDATE turns SET status='failed',error=? WHERE id=?",
                                        ("本轮已达五分钟时限，可以从这里继续。", turn_id))
                    self.publish()
                    current = None
                    continue
                jobs = {actor: (Invocation(agents, remaining),
                                prompt_for(actor, history, stage, agents, schedule.actors, schedule.reply_to))
                        for actor in schedule.batch(step)}
                self.active[turn_id] = {actor: job[0] for actor, job in jobs.items()}
                with self.db:
                    self.db.execute("UPDATE turns SET status='running' WHERE id=?", (turn_id,))
                self.publish()

            errors = []
            for actor, answer, error in self.run_batch(jobs, workspace):
                with self.changed:
                    pending = self.active[turn_id]
                    pending.pop(actor)
                    if not pending:
                        del self.active[turn_id]
                    if self.turn_row(turn_id)["status"] != "running":
                        current = None
                        continue  # Stopped while a process was finishing.
                    with self.db:
                        if error:
                            errors.append(error)
                        else:
                            body = schedule.accept(step, actor, answer)
                            if body:
                                self.db.execute("INSERT INTO messages(turn_id,actor,body,created) VALUES(?,?,?,?)",
                                                (turn_id, actor, body, now()))
                            step += 1
                        status = "running"
                        if not pending:
                            if errors:
                                status = "failed"
                                current = None
                            else:
                                status = "done" if step == len(schedule.actors) else "queued"
                        self.db.execute("UPDATE turns SET step=?,status=?,schedule=?,error=? WHERE id=?",
                                        (step, status, schedule.dump(), " ".join(errors), turn_id))
                        self.db.execute("UPDATE rooms SET updated=? WHERE id=?", (now(), room_id))
                    self.publish()

    def shutdown(self):
        with self.changed:
            self.closing = True
            with self.db:
                self.db.execute("UPDATE turns SET status='failed',error=? WHERE status='running'",
                                ("本地服务已停止，可以从这一位继续。",))
            for turn_id in self.active:
                self.cancel_active(turn_id)
            self.publish()
