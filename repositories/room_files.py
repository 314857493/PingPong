"""Immutable room-scoped revisions. Publishing participates in the caller's SQLite transaction."""

import json

from discussion import Schedule
from errors import Problem
from file_references import FileReferences
from handoff import Document, MAX_INPUT_BYTES, check_names, planned_outputs


META = """SELECT f.id, f.room_id, f.path, f.version, f.parent_id, f.sha256, f.size,
                 f.message_id, m.actor, m.turn_id, m.created, f.based_on_excerpts
          FROM room_files f JOIN messages m ON m.id=f.message_id"""


def file_view(row):
    data = dict(row)
    if data.pop("based_on_excerpts"):
        data["based_on_excerpts"] = True
    return data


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
                based_on_excerpts INTEGER NOT NULL DEFAULT 0,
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

    def migrate(self):
        """Run once, inside the repository migration after messages.input_notice is available."""
        if any(col["name"] == "based_on_excerpts" for col in self.db.execute("PRAGMA table_info(room_files)")):
            return
        self.db.execute("ALTER TABLE room_files ADD COLUMN based_on_excerpts INTEGER NOT NULL DEFAULT 0")
        # A parent is always published first. Follow explicit, byte-identical
        # revisions in one pass, without reading blobs or copying attachment names.
        limited = {}
        for row in self.db.execute("""
                SELECT f.id, f.room_id, f.path, f.sha256, f.parent_id, m.input_notice
                FROM room_files f JOIN messages m ON m.id=f.message_id ORDER BY f.id
        """):
            key = row["room_id"], row["path"], row["sha256"]
            notice = row["input_notice"]
            if limited.get(row["parent_id"]) == key or (notice and json.loads(notice).get("partial")):
                limited[row["id"]] = key
        self.db.executemany("UPDATE room_files SET based_on_excerpts=1 WHERE id=?", ((i,) for i in limited))

    def metadata(self, room_id, file_id):
        row = self.db.execute(META + " WHERE f.room_id=? AND f.id=?", (room_id, file_id)).fetchone()
        if row is None:
            raise Problem("本讨论中找不到该文件版本。", 404, "file_not_found")
        return file_view(row)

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
        return {"room_id": room_id, "files": [file_view(f) for f in rows[:limit]],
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
                item = file_view(row)
                by_id[item.pop("attachment")].setdefault("files", []).append(item)

    def migrate_references(self, runs):
        """Preserve original text. Only pre-upgrade replies lack an exact invocation match."""
        rows = self.db.execute("""
            SELECT m.id, t.room_id, m.body, m.input_file_ids
            FROM messages m JOIN turns t ON t.id=m.turn_id
            WHERE m.input_file_ids IS NOT NULL AND instr(m.body, '/run-') > 0
        """).fetchall()
        for row in rows:
            ids = json.loads(row["input_file_ids"])
            paths = []
            for i in range(0, len(ids), 500):
                batch = ids[i:i + 500]
                marks = ",".join("?" for _ in batch)
                files = self.db.execute(f"SELECT path FROM room_files WHERE room_id=? AND id IN ({marks})",
                                        (row["room_id"], *batch))
                paths.extend(f["path"] for f in files)
            refs = FileReferences(runs / row["room_id"], paths, legacy=True)
            rendered = refs.render(row["body"])
            if rendered != row["body"]:
                self.db.execute("UPDATE messages SET legacy_reference_body=? WHERE id=?", (rendered, row["id"]))

    def select(self, room_id, turn_id, message_id, items, merge=False):
        """A selection, including [], resets the scope. Editing a copy keeps the other documents."""
        if not merge:
            self.db.execute("INSERT INTO file_selections VALUES(?,?)", (room_id, turn_id))
        self.attach(room_id, message_id, items)

    def _publish(self, room_id, message_id, item, input_notice):
        limited = bool(input_notice and input_notice.get("partial"))
        if item.parent_id is not None:
            parent = self.metadata(room_id, item.parent_id)
            if parent["path"] != item.path:
                raise Problem("原文件版本与当前路径不一致。", 400, "invalid_parent")
            if parent["sha256"] == item.digest and parent.get("based_on_excerpts"):
                limited = True
        version = self.db.execute("""
            SELECT COALESCE(MAX(version),0)+1 FROM room_files WHERE room_id=? AND path=?
        """, (room_id, item.path)).fetchone()[0]
        self.db.execute("INSERT OR IGNORE INTO file_contents VALUES(?,?)", (item.digest, item.data))
        return self.db.execute("""
            INSERT INTO room_files(room_id,path,version,parent_id,sha256,size,message_id,based_on_excerpts)
            VALUES(?,?,?,?,?,?,?,?)
        """, (room_id, item.path, version, item.parent_id, item.digest, len(item.data), message_id, limited)).lastrowid

    def attach(self, room_id, message_id, items, *, input_notice=None):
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
            file_id = self._publish(room_id, message_id, item, input_notice) if isinstance(item, Document) else item
            self.db.execute("INSERT INTO message_files VALUES(?,?)", (message_id, file_id))

    def _selected(self, room_id, turn_id=None, independent=False):
        # A running turn has a frozen history boundary. A future turn will see
        # all published attachments, even a late reply to a previously retried turn.
        rows = self.db.execute(f"""
            SELECT f.* FROM message_files a
            JOIN ({META}) f ON f.id=a.file_id
            JOIN messages m ON m.id=a.message_id
            JOIN turns t ON t.id=m.turn_id
            LEFT JOIN turns current ON current.id=:turn
            WHERE f.room_id=:room AND t.room_id=:room
            AND t.id >= COALESCE((SELECT MAX(turn_id) FROM file_selections
                                   WHERE room_id=:room AND (:turn IS NULL OR turn_id<=:turn)), 0)
            AND (
                :turn IS NULL
                OR (t.id<current.id AND (current.context_id IS NULL OR m.id<=current.context_id))
                OR (t.id=:turn AND (:independent=0 OR m.id=(SELECT MIN(id) FROM messages WHERE turn_id=:turn))))
            ORDER BY t.id DESC,m.id DESC
        """, {"turn": turn_id, "room": room_id, "independent": independent})
        # The most recent attachment in transcript order wins, even when it
        # explicitly pins an older version of a path.
        selected = {}
        for row in rows:
            selected.setdefault(row["path"], row)
        return selected

    def current_ids(self, room_id):
        # Listing an old conflicting selection must still allow the user to replace it.
        selected = self._selected(room_id)
        return [selected[path]["id"] for path in sorted(selected)]

    def cleared(self, room_id, turn_id):
        reset = self.db.execute("SELECT 1 FROM file_selections WHERE room_id=? AND turn_id<=? LIMIT 1",
                                (room_id, turn_id)).fetchone()
        # Reports produced during this turn must not reopen the original project
        # for the next poll batch, handoff step or summary.
        return reset is not None and not self._selected(room_id, turn_id, independent=True)

    def check_pending(self, room_id, turn_id):
        """Check the inherited selection and all reserved outputs in the same transaction."""
        reset = self.db.execute("SELECT COALESCE(MAX(turn_id),0) FROM file_selections WHERE room_id=?",
                                (room_id,)).fetchone()[0]
        if turn_id < reset:
            return  # An old delivery cannot affect a newer, explicitly replaced selection.
        paths = list(self._selected(room_id))
        for row in self.db.execute("""
                SELECT plan,schedule FROM turns
                WHERE room_id=? AND id>=? AND status IN ('queued','running') ORDER BY id
        """, (room_id, reset)):
            paths.extend(planned_outputs(Schedule.load(row)))
        check_names(dict.fromkeys(paths))

    def inputs(self, room_id, turn_id, schedule, independent=False):
        selected = self._selected(room_id, turn_id, independent)
        # Reusing the exact same path creates a revision, including across steps.
        check_names(dict.fromkeys([*selected, *planned_outputs(schedule)]))
        return [file_view(selected[path]) for path in sorted(selected)]
