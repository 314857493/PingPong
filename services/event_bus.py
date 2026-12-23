"""Coordinate durable state changes and transient, per-speaker text deltas."""

import threading
import time
import uuid
from collections import deque

from discussion import visible_draft


class EventBus:
    def __init__(self, data_version):
        self.data_version = data_version
        lock = threading.RLock()
        self.changed = threading.Condition(lock)
        self.streaming = threading.Condition(lock)
        self.generation = uuid.uuid4().hex[:12]
        self.serial = 0
        self.revisions = {}
        self.changes = deque(maxlen=128)
        self.drafts = {}
        self.closing = False

    def version(self):
        return f"{self.generation}.{self.serial}.{self.data_version()}"

    def publish(self, room_id=None, *turn_ids):
        self.serial += 1
        # Keep only IDs. A slow subscriber that falls behind gets a fresh page.
        self.changes.append((self.serial, room_id, turn_ids if len(turn_ids) <= 100 else None))
        self.revisions[room_id] = self.serial  # None invalidates the catalog for every subscriber.
        self.changed.notify_all()
        self.streaming.notify_all()

    def changed_turns(self, room_id, serial):
        if serial is None or self.serial - serial > len(self.changes):
            return None
        ids = set()
        for revision, room, changed in reversed(self.changes):
            if revision <= serial:
                break
            if room == room_id:
                if changed is None:
                    return None
                ids.update(changed)
        return sorted(ids) if len(ids) <= 100 else None

    def discard(self, turn_id, actor=None):
        draft = self.drafts.get(turn_id)
        if draft and actor is not None:
            draft.pop(actor, None)
            if draft:
                return
        self.drafts.pop(turn_id, None)

    def progress(self, turn_id, actor, invocation, text, model):
        body = visible_draft(text)
        if invocation.references:
            body = invocation.references.render(body, streaming=True)
        with self.streaming:
            if invocation.cancelled or self.closing:
                return
            draft = self.drafts.setdefault(turn_id, {})
            previous = draft.get(actor)
            if previous is None and not body:
                return
            message = {"actor": actor, "body": body, "model": model,
                       "created": previous["created"] if previous else time.time_ns() // 1_000_000}
            if message != previous:
                draft[actor] = message
                # Token updates should not wake MCP observers or cause database reads.
                self.streaming.notify_all()

    def subscribe(self, room_id, heartbeat, snapshot, list_agents, list_rooms, incremental=False):
        """Start each connection with an atomic snapshot; diff only this room's live replies."""
        serial, running, previous = None, None, {}
        while True:
            with self.streaming:
                notified = self.streaming.wait_for(
                    lambda: self.closing or self.serial != serial or self.drafts.get(running, {}) != previous,
                    heartbeat)
                if self.closing:
                    return
                if not notified:
                    # CLI installs and uninstalls can happen without a database write.
                    list_agents()
                if serial is None or max(self.revisions.get(room_id, 0), self.revisions.get(None, 0)) > serial:
                    ids = self.changed_turns(room_id, serial) if incremental and room_id else None
                    kind = "snapshot" if ids is None else "turns"
                    data = snapshot(ids)
                    serial = self.serial
                    if incremental:
                        running = data["running"]
                    else:
                        turns = data["room"]["turns"] if data["room"] else ()
                        running = next((t["id"] for t in turns if t["status"] == "running"), None)
                    previous = self.drafts.get(running, {}).copy()
                    data["drafts"] = list(previous.values())
                elif self.serial != serial:
                    # Activity in another room only affects the sidebar.
                    serial = self.serial
                    kind, data = "rooms", {"rooms": list_rooms()}
                else:
                    current = self.drafts.get(running, {}).copy()
                    changes = []
                    for actor, message in current.items():
                        old = previous.get(actor)
                        if old == message:
                            continue
                        prefix = old["body"] if old else ""
                        reset = not message["body"].startswith(prefix)
                        delta = message["body"] if reset else message["body"][len(prefix):]
                        changes.append({**message, "body": delta, "reset": reset})
                    previous = current
                    kind = "delta" if changes else "heartbeat"
                    data = {"turn": running, "changes": changes}
            # No room lock is held during socket writes.
            yield kind, data
