"""Immutable room-scoped revisions. Publishing participates in the caller's SQLite transaction."""

from errors import Problem
from handoff import Document, MAX_INPUT_BYTES, check_names, planned_outputs


META = """SELECT f.id, f.room_id, f.path, f.version, f.parent_id, f.sha256, f.size,
                 f.message_id, m.actor, m.turn_id, m.created
          FROM room_files f JOIN messages m ON m.id=f.message_id"""


class RoomFiles:
    def __init__(self, db):
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS file_contents(
                sha256 TEXT PRIMARY KEY, data BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS room_files(
                id INTEGER PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id),
                path TEXT NOT NULL, version INTEGER NOT NULL,
                parent_id INTEGER REFERENCES room_files(id), sha256 TEXT NOT NULL REFERENCES file_contents(sha256),
                size INTEGER NOT NULL, message_id INTEGER NOT NULL REFERENCES messages(id),
                UNIQUE(room_id,path,version), UNIQUE(message_id,path)
            );
            CREATE INDEX IF NOT EXISTS file_history ON room_files(room_id,id);
            CREATE TABLE IF NOT EXISTS message_files(
                message_id INTEGER NOT NULL REFERENCES messages(id), file_id INTEGER NOT NULL REFERENCES room_files(id),
                PRIMARY KEY(message_id,file_id)
            );
            CREATE TABLE IF NOT EXISTS file_selections(
                room_id TEXT NOT NULL REFERENCES rooms(id), turn_id INTEGER NOT NULL REFERENCES turns(id),
                PRIMARY KEY(room_id,turn_id)
            );
        """)

    def metadata(self, room_id, file_id):
        row = self.db.execute(META + " WHERE f.room_id=? AND f.id=?", (room_id, file_id)).fetchone()
        if row is None:
            raise Problem("本讨论中找不到该文件版本。", 404, "file_not_found")
        return dict(row)

    def content(self, meta):
        return self.db.execute("SELECT data FROM file_contents WHERE sha256=?", (meta["sha256"],)).fetchone()[0]

    def read(self, room_id, file_id):
        meta = self.metadata(room_id, file_id)
        return {**meta, "content": self.content(meta).decode("utf-8")}

    def page(self, room_id, limit, before):
        if before:
            self.metadata(room_id, before)
        rows = self.db.execute(META + " WHERE f.room_id=? AND f.id<? ORDER BY f.id DESC LIMIT ?",
                               (room_id, before or 2**63 - 1, limit + 1)).fetchall()
        return {"room_id": room_id, "files": [dict(f) for f in rows[:limit]],
                "next_before": rows[limit - 1]["id"] if len(rows) > limit else None}

    def annotate(self, messages):
        by_id = {m["id"]: m for m in messages}
        if not by_id:
            return
        # Room pages and change sets can include many turns. Stay within SQLite's bind limit.
        ids = list(by_id)
        for i in range(0, len(ids), 500):
            batch = ids[i:i + 500]
            marks = ",".join("?" for _ in batch)
            for row in self.db.execute(f"""
                    SELECT a.message_id AS attachment, v.* FROM message_files a
                    JOIN ({META}) v ON v.id=a.file_id WHERE a.message_id IN ({marks}) ORDER BY a.file_id
            """, batch):
                item = dict(row)
                by_id[item.pop("attachment")].setdefault("files", []).append(item)

    def select(self, room_id, turn_id, message_id, items, merge=False):
        """A selection, including [], resets the scope. Editing a copy keeps the other documents."""
        for item in items:
            if isinstance(item, Document) and item.parent_id is not None:
                if self.metadata(room_id, item.parent_id)["path"] != item.path:
                    raise Problem("原文件版本与当前路径不一致。", 400, "invalid_parent")
        if not merge:
            self.db.execute("INSERT INTO file_selections VALUES(?,?)", (room_id, turn_id))
        self.attach(room_id, message_id, items)

    def attach(self, room_id, message_id, items):
        names, total = [], 0
        for item in items:
            if isinstance(item, Document):
                names.append(item.path)
                total += len(item.data)
            else:
                meta = self.metadata(room_id, item)
                names.append(meta["path"])
                total += meta["size"]
        check_names(names)
        if total > MAX_INPUT_BYTES:
            raise Problem("本次提供的文件合计超过 8 MiB。", 413, "file_too_large")
        for item in items:
            if isinstance(item, Document):
                version = self.db.execute("""
                    SELECT COALESCE(MAX(version),0)+1 FROM room_files WHERE room_id=? AND path=?
                """, (room_id, item.path)).fetchone()[0]
                self.db.execute("INSERT OR IGNORE INTO file_contents VALUES(?,?)", (item.digest, item.data))
                file_id = self.db.execute("""
                    INSERT INTO room_files(room_id,path,version,parent_id,sha256,size,message_id)
                    VALUES(?,?,?,?,?,?,?)
                """, (room_id, item.path, version, item.parent_id, item.digest, len(item.data), message_id)).lastrowid
            else:
                file_id = item
            self.db.execute("INSERT INTO message_files VALUES(?,?)", (message_id, file_id))

    def inputs(self, room_id, turn_id, schedule, independent=False):
        # The persisted first-launch boundary also pins file inputs after a restart.
        # Transcript order, not file creation time, determines the current revision.
        rows = self.db.execute(f"""
            SELECT f.* FROM message_files a
            JOIN ({META}) f ON f.id=a.file_id
            JOIN messages m ON m.id=a.message_id
            JOIN turns t ON t.id=m.turn_id
            JOIN turns current ON current.id=?
            WHERE f.room_id=? AND t.room_id=f.room_id
            AND t.id >= COALESCE((SELECT MAX(turn_id) FROM file_selections
                                   WHERE room_id=f.room_id AND turn_id<=current.id), 0)
            AND (
                (t.id<current.id AND (current.context_id IS NULL OR m.id<=current.context_id))
                OR (t.id=current.id AND (?=0 OR m.id=(SELECT MIN(id) FROM messages WHERE turn_id=current.id))))
            ORDER BY t.id DESC,m.id DESC
        """, (turn_id, room_id, independent))
        # Only explicit submissions consume the upload budget. Pin immutable
        # metadata here; the worker reads the bodies one at a time.
        selected = {}
        for row in rows:
            selected.setdefault(row["path"], row)
        # Reusing the exact same path creates a revision, including across steps.
        check_names(dict.fromkeys([*selected, *planned_outputs(schedule)]))
        return [dict(selected[path]) for path in sorted(selected)]
