"""SQLite operations. The service holds the shared lock across each unit of work."""

import json
import sqlite3
import time
import uuid
from pathlib import Path

from discussion import Schedule, participants
from errors import Problem
from repositories.room_files import RoomFiles, file_view


def now():
    return time.time_ns() // 1_000_000


def message_view(row):
    data = {k: row[k] for k in ("id", "actor", "created", "model", "model_source")}
    data["body"] = row["legacy_reference_body"] or row["body"]
    if row["background"]:
        data["background"] = row["background"]
    if row["input_file_ids"]:
        data["input_file_ids"] = json.loads(row["input_file_ids"])
    if row["input_notice"]:
        data["input_notice"] = json.loads(row["input_notice"])
    return data


def history_item(row):
    item = dict(row)
    if item["input_notice"]:
        item["input_notice"] = json.loads(item["input_notice"])
    if item.get("input_file_ids"):
        item["input_file_ids"] = json.loads(item["input_file_ids"])
    return item


class RoomRepository:
    def __init__(self, path):
        self.runs = Path(path).parent / "runs"
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS rooms(
                id TEXT PRIMARY KEY, title TEXT NOT NULL, workspace TEXT NOT NULL,
                created INTEGER NOT NULL, updated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS room_requests(
                token TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id), workspace TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS turns(
                id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, room_id TEXT NOT NULL REFERENCES rooms(id),
                plan TEXT NOT NULL, step INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL,
                workspace TEXT NOT NULL DEFAULT '', schedule TEXT, request_hash TEXT, context_id INTEGER
            );
            CREATE INDEX IF NOT EXISTS room_queue ON turns(room_id, status, id);
            CREATE INDEX IF NOT EXISTS room_history ON turns(room_id, id);
            CREATE INDEX IF NOT EXISTS invitations ON turns(room_id, id) WHERE plan!='[]';
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY, turn_id INTEGER NOT NULL REFERENCES turns(id),
                actor TEXT NOT NULL, body TEXT NOT NULL, created INTEGER NOT NULL,
                model TEXT NOT NULL DEFAULT '', model_source TEXT NOT NULL DEFAULT '', input_file_ids TEXT,
                input_notice TEXT, background TEXT, legacy_reference_body TEXT
            );
            CREATE INDEX IF NOT EXISTS turn_messages ON messages(turn_id, id);
        """)
        self.files = RoomFiles(self.db)
        with self.db:
            # Keep the schema change and its historical backfill in the same transaction.
            self.db.execute("BEGIN IMMEDIATE")
            columns = {col["name"] for col in self.db.execute("PRAGMA table_info(turns)")}
            for column, kind in (("schedule", "TEXT"), ("request_hash", "TEXT"), ("context_id", "INTEGER")):
                if column not in columns:
                    self.db.execute(f"ALTER TABLE turns ADD COLUMN {column} {kind}")
            if "workspace" not in columns:
                self.db.execute("ALTER TABLE turns ADD COLUMN workspace TEXT NOT NULL DEFAULT ''")
                self.db.execute("UPDATE turns SET workspace=(SELECT workspace FROM rooms WHERE id=turns.room_id)")
            message_columns = {col["name"] for col in self.db.execute("PRAGMA table_info(messages)")}
            for column in ("model", "model_source"):
                if column not in message_columns:
                    self.db.execute(f"ALTER TABLE messages ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            for column in ("input_file_ids", "input_notice", "background"):
                if column not in message_columns:
                    self.db.execute(f"ALTER TABLE messages ADD COLUMN {column} TEXT")
            self.files.migrate()
            if "legacy_reference_body" not in message_columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN legacy_reference_body TEXT")
                self.files.migrate_references(self.runs)
            self.db.execute("UPDATE turns SET status='failed', error=? WHERE status='running'",
                            ("本地服务在答复途中退出。可以从这一位继续。",))

    def data_version(self):
        return self.db.execute("PRAGMA data_version").fetchone()[0]

    def room_row(self, room_id, *, include_inputs=False):
        # Text-only rooms need no second query to resolve their input versions.
        fields = ", EXISTS(SELECT 1 FROM room_files WHERE room_id=rooms.id) AS has_files" if include_inputs else ""
        row = self.db.execute(f"SELECT *{fields} FROM rooms WHERE id=?", (room_id,)).fetchone()
        if row is None:
            raise Problem("找不到这场讨论。", 404, "room_not_found")
        if include_inputs:
            result = dict(row)
            result["input_file_ids"] = self.files.current_ids(room_id) if result.pop("has_files") else []
            return result
        return row

    def turn_row(self, turn_id):
        row = self.db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
        if row is None:
            raise Problem("找不到这一轮发言。", 404, "turn_not_found")
        return row

    def messages(self, turn_id):
        messages = [message_view(row) for row in self.db.execute(
            "SELECT * FROM messages WHERE turn_id=? ORDER BY id", (turn_id,))]
        self.files.annotate(messages)
        return messages

    def list_rooms(self):
        return [dict(row) for row in self.db.execute("""
                SELECT r.*, EXISTS(SELECT 1 FROM turns t WHERE t.room_id=r.id
                    AND t.status IN ('running','queued')) AS busy FROM rooms r
                ORDER BY updated DESC, created DESC, rowid DESC
            """)]

    def last_discussion(self, room_id, speaker):
        turns = self.db.execute("""
            SELECT t.plan, (SELECT actor FROM messages WHERE turn_id=t.id ORDER BY id LIMIT 1) AS sender
            FROM turns t WHERE t.room_id=? AND t.plan!='[]' ORDER BY t.id DESC
        """, (room_id,))
        latest = (None, [])
        for turn in turns:
            plan = participants(turn)
            if speaker == "you" or speaker == turn["sender"] or speaker in plan:
                return turn["sender"], plan
            if not latest[1]:
                latest = (turn["sender"], plan)
        return latest

    def history_for(self, room_id, turn_id, independent, message_ids=None):
        # Independent speakers see identical context even across batches or retries.
        # In both modes, later questions must never leak into this turn.
        opening = self.db.execute("""
            SELECT id,turn_id,actor,body,background,input_notice FROM messages WHERE turn_id=? ORDER BY id LIMIT 1
        """, (turn_id,)).fetchone()
        if message_ids is not None:
            marks = ",".join("?" for _ in message_ids)
            selected = self.db.execute(f"""
                SELECT id,turn_id,actor,COALESCE(legacy_reference_body,body) AS body,
                       background,input_notice,input_file_ids FROM messages
                WHERE turn_id=? AND id>? AND id IN ({marks}) ORDER BY id
            """, (turn_id, opening["id"], *message_ids)).fetchall()
            if len(selected) != len(message_ids):
                raise Problem("本轮核验所引用的发言不可用。")
            return [history_item(row) for row in (opening, *selected)]
        latest = turn_id - 1 if independent else turn_id
        history = self.db.execute("""
            SELECT m.id,m.turn_id,m.actor,COALESCE(m.legacy_reference_body,m.body) AS body,m.background,m.input_notice
            FROM messages m JOIN turns t ON t.id=m.turn_id
            WHERE t.room_id=? AND t.id<=?
              AND (t.id=? OR m.id<=(SELECT context_id FROM turns WHERE id=?))
            ORDER BY t.id DESC,m.id DESC LIMIT 150
        """, (room_id, latest, turn_id, turn_id)).fetchall()[::-1]
        if independent:
            history.append(opening)
        elif history[0]["turn_id"] == turn_id and history[0]["id"] != opening["id"]:
            history.insert(0, opening)
        return [history_item(row) for row in history]

    def room_history(self, room_id, limit=None, before=None):
        """Page by complete turns so a retry and its original question stay together."""
        if before is not None and not self.db.execute(
                "SELECT 1 FROM turns WHERE id=? AND room_id=?", (before, room_id)).fetchone():
            raise Problem("轮次游标不属于本讨论。", 400, "invalid_cursor")
        rows = self.db.execute("""
            SELECT * FROM turns WHERE room_id=? AND id<? ORDER BY id DESC LIMIT ?
        """, (room_id, before or 2**63 - 1, limit + 1 if limit else -1)).fetchall()
        cursor = None
        if limit and len(rows) > limit:
            rows.pop()
            cursor = rows[-1]["id"]
        return self._with_messages(room_id, rows), cursor

    def changed_turns(self, room_id, ids):
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        rows = self.db.execute(f"SELECT * FROM turns WHERE room_id=? AND id IN ({marks}) ORDER BY id DESC",
                               (room_id, *ids)).fetchall()
        return self._with_messages(room_id, rows, ids)

    def _with_messages(self, room_id, rows, ids=None):
        messages = {row["id"]: [] for row in rows}
        if rows:
            if ids is None:
                where, params = "t.id BETWEEN ? AND ?", (rows[-1]["id"], rows[0]["id"])
            else:
                where, params = "t.id IN (" + ",".join("?" for _ in ids) + ")", ids
            for row in self.db.execute(f"""
                SELECT m.turn_id, m.id, m.actor, m.body, m.background, m.created, m.model, m.model_source,
                       m.input_file_ids, m.input_notice, m.legacy_reference_body,
                       f.id AS file_id, f.room_id, f.path, f.version, f.parent_id, f.sha256, f.size,
                       f.message_id, author.actor AS author, author.turn_id AS source_turn, author.created AS published,
                       f.based_on_excerpts
                FROM turns t JOIN messages m ON m.turn_id=t.id
                LEFT JOIN message_files a ON a.message_id=m.id
                LEFT JOIN room_files f ON f.id=a.file_id
                LEFT JOIN messages author ON author.id=f.message_id
                WHERE t.room_id=? AND {where} ORDER BY t.id, m.id, a.file_id
            """, (room_id, *params)):
                group = messages[row["turn_id"]]
                if not group or group[-1]["id"] != row["id"]:
                    group.append(message_view(row))
                if row["file_id"] is not None:
                    item = {k: row[k] for k in ("room_id", "path", "version", "parent_id", "sha256", "size", "message_id")}
                    item.update(id=row["file_id"], actor=row["author"], turn_id=row["source_turn"], created=row["published"])
                    item["based_on_excerpts"] = row["based_on_excerpts"]
                    group[-1].setdefault("files", []).append(file_view(item))
        return [(row, messages[row["id"]]) for row in reversed(rows)]

    def running_turn(self, room_id):
        row = self.db.execute("SELECT id FROM turns WHERE room_id=? AND status='running'", (room_id,)).fetchone()
        return row["id"] if row else None

    def message_page(self, room_id, limit, before):
        # A reply to a retried turn can have a higher message ID than a newer question.
        # Resolve the cursor in this room, then seek by the transcript's composite key.
        end_turn = end_message = 2**63 - 1
        if before is not None:
            anchor = self.db.execute("""
                SELECT t.id FROM messages m JOIN turns t ON m.turn_id=t.id WHERE m.id=? AND t.room_id=?
            """, (before, room_id)).fetchone()
            if anchor is None:
                raise Problem("消息游标不属于本讨论。", 400, "invalid_cursor")
            end_turn, end_message = anchor["id"], before
        rows = self.db.execute("""
            SELECT m.* FROM turns t JOIN messages m ON m.turn_id=t.id
            WHERE t.room_id=? AND t.id<=? AND (t.id<? OR m.id<?)
            ORDER BY t.id DESC, m.id DESC LIMIT ?
        """, (room_id, end_turn, end_turn, end_message, limit + 1)).fetchall()
        cursor = rows[limit - 1]["id"] if len(rows) > limit else None
        messages = [dict(message_view(row), turn_id=row["turn_id"]) for row in reversed(rows[:limit])]
        self.files.annotate(messages)
        return messages, cursor

    def message_count(self, room_id):
        return self.db.execute("""
            SELECT count(*) FROM turns t JOIN messages m ON m.turn_id=t.id WHERE t.room_id=?
        """, (room_id,)).fetchone()[0]

    def latest_turn(self, room_id):
        return self.db.execute("SELECT * FROM turns WHERE room_id=? ORDER BY id DESC LIMIT 1",
                               (room_id,)).fetchone()

    def find_turn(self, token):
        return self.db.execute("SELECT * FROM turns WHERE token=?", (token,)).fetchone()

    def original_room_id(self, turn):
        """Recover pre-fingerprint create-vs-follow-up intent from the opening turn."""
        existing = self.db.execute("""
            SELECT EXISTS(SELECT 1 FROM room_requests WHERE room_id=?)
                OR EXISTS(SELECT 1 FROM turns WHERE room_id=? AND id<?)
        """, (turn["room_id"], turn["room_id"], turn["id"])).fetchone()[0]
        return turn["room_id"] if existing else ""

    def find_room(self, token):
        return self.db.execute("""
            SELECT r.*, q.workspace AS original_workspace FROM rooms r JOIN room_requests q ON r.id=q.room_id
            WHERE q.token=?
        """, (token,)).fetchone()

    def _insert_room(self, title, workspace, created):
        room_id = uuid.uuid4().hex[:16]
        self.db.execute("INSERT INTO rooms(id,title,workspace,created,updated) VALUES(?,?,?,?,?)",
                        (room_id, title, workspace, created, created))
        return room_id

    def create_room(self, token, title, workspace):
        with self.db:
            room_id = self._insert_room(title, workspace, now())
            self.db.execute("INSERT INTO room_requests(token,room_id,workspace) VALUES(?,?,?)",
                            (token, room_id, workspace))
        return self.room_row(room_id)

    def submit(self, room_id, workspace, token, actor, text, plan, schedule, interrupt, request_hash, files=None,
               merge=False, *, background=None):
        interrupted = []
        created = now()
        with self.db:
            if not room_id:
                room_id = self._insert_room(" ".join(text.splitlines()).strip()[:56], workspace, created)
            else:
                if workspace:
                    self.db.execute("UPDATE rooms SET workspace=? WHERE id=? AND workspace=''", (workspace, room_id))
                if interrupt:
                    interrupted = [r["id"] for r in self.db.execute(
                        "SELECT id FROM turns WHERE room_id=? AND status IN ('running','queued')", (room_id,))]
                    self.db.execute("UPDATE turns SET status='stopped' WHERE room_id=? AND status IN ('running','queued')",
                                    (room_id,))
            turn_id = self.db.execute("""
                INSERT INTO turns(token,room_id,plan,status,created,workspace,schedule,request_hash) VALUES(?,?,?,?,?,?,?,?)
            """, (token, room_id, json.dumps(plan), "queued" if schedule.actors else "done",
                  created, workspace, schedule.dump(), request_hash)).lastrowid
            message_id = self.db.execute("INSERT INTO messages(turn_id,actor,body,created,background) VALUES(?,?,?,?,?)",
                                         (turn_id, actor, text, created, background or None)).lastrowid
            if files is not None:
                self.files.select(room_id, turn_id, message_id, files, merge)
            if merge or schedule.steps or schedule.output:
                # A conflicting plan must roll back the whole submission, including
                # any stops. Recheck at launch after queued predecessors finish.
                self.files.check_pending(room_id, turn_id)
            self.db.execute("UPDATE rooms SET updated=? WHERE id=?", (created, room_id))
        return self.turn_row(turn_id), interrupted

    def queued_rooms(self):
        return [row["room_id"] for row in self.db.execute(
            "SELECT room_id FROM turns WHERE status='queued' GROUP BY room_id ORDER BY min(id)")]

    def next_turn(self, room_id):
        return self.db.execute("""
            SELECT * FROM turns WHERE room_id=? AND status='queued' ORDER BY id LIMIT 1
        """, (room_id,)).fetchone()

    def set_status(self, turn_id, status, error=""):
        with self.db:
            self.db.execute("UPDATE turns SET status=?,error=? WHERE id=?", (status, error, turn_id))
            if status == "queued":
                # Stopped and failed jobs release their output names. Reclaim
                # them before launching a retry, while the transition can roll back.
                turn = self.turn_row(turn_id)
                schedule = Schedule.load(turn)
                if schedule.steps or schedule.output:
                    self.files.check_pending(turn["room_id"], turn_id)

    def start(self, turn_id, schedule):
        with self.db:
            policy = schedule.moderation
            if policy and policy.has_opinion is None:
                # An old step count includes silent passes. Only a message after
                # the opening counts. Persist the result with the resumed plan.
                policy.has_opinion = self.db.execute(
                    "SELECT 1 FROM messages WHERE turn_id=? ORDER BY id LIMIT 1 OFFSET 1", (turn_id,)
                ).fetchone() is not None
            # Messages are append-only. Freeze the history boundary on first launch, after
            # preceding queued work has finished. Retries must keep the same boundary.
            self.db.execute("""
                UPDATE turns SET status='running', schedule=?,
                    context_id=COALESCE(context_id, (SELECT MAX(id) FROM messages))
                WHERE id=?
            """, (schedule.dump(), turn_id))

    def finish_speaker(self, room_id, turn_id, actor, body, model, model_source, step, status, schedule, error,
                       delivery=None, input_file_ids=None, input_notice=None):
        with self.db:
            if body:
                message_id = self.db.execute("""
                    INSERT INTO messages(turn_id,actor,body,created,model,model_source,input_file_ids,input_notice)
                    VALUES(?,?,?,?,?,?,?,?)
                """, (turn_id, actor, body, now(), model, model_source,
                      json.dumps(input_file_ids) if input_file_ids is not None else None,
                      json.dumps(input_notice, ensure_ascii=False) if input_notice else None)).lastrowid
                if delivery:
                    self.files.attach(room_id, message_id, [delivery], input_notice=input_notice)
                    # A queued edit or a late retry can change the room's next inputs.
                    # Reject the reply and its file together if they no longer fit.
                    self.files.check_pending(room_id, turn_id)
            self.db.execute("UPDATE turns SET step=?,status=?,schedule=?,error=? WHERE id=?",
                            (step, status, schedule.dump(), error, turn_id))
            self.db.execute("UPDATE rooms SET updated=? WHERE id=?", (now(), room_id))

    def shutdown(self):
        with self.db:
            self.db.execute("UPDATE turns SET status='failed',error=? WHERE status='running'",
                            ("本地服务已停止，可以从这一位继续。",))
