"""Fair scheduling of individual CLI calls across all rooms in one service."""

import logging
import sqlite3
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import partial

from agents import prompt_for
from discussion import IncompleteReply, PARALLELISM, Schedule
from errors import Problem
from handoff import FileJob


def storage_busy(exc):
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    # Python 3.9 does not expose the numeric SQLite result code.
    return (getattr(exc, "sqlite_errorcode", 0) & 255 in (5, 6)
            or str(exc).startswith(("database is locked", "database table is locked", "database is busy")))


@dataclass
class Batch:
    turn_id: int
    step: int
    schedule: Schedule
    workspace: str
    waiting: list
    active: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)

    def refresh(self, agents):
        # A poll may yield to another room between claims. Never replace a speaker
        # who has already launched or silently discard a failed slot.
        available = {key for key, agent in agents.items() if agent.command}
        reserved = self.active.keys() | self.errors.keys()
        if (self.schedule.stage(self.step) in ("moderate", "close") or
                (available - reserved).intersection(self.schedule.actors[self.step:])):
            self.schedule.refresh(self.step, available | reserved)
        pending = (key for key in self.schedule.batch(self.step) if key not in reserved)
        self.waiting = list(pending)[:len(self.waiting)]


class Scheduler:
    """Each ready room holds one queue position, regardless of the number of speakers."""

    def __init__(self, repo, registry, bus, empty_workspace, invocation, limit=PARALLELISM):
        self.repo, self.registry, self.bus = repo, registry, bus
        self.empty_workspace = str(empty_workspace)
        self.invocation = invocation
        self.limit = limit
        self.ready = OrderedDict()
        self.batches = {}
        self.threads = []

    def schedule(self, room_id):
        with self.bus.changed:
            if self.bus.closing or room_id in self.batches:
                return
            self.ready[room_id] = None
            if not self.threads:
                for slot in range(self.limit):
                    worker = threading.Thread(target=self._work, name=f"speaker-{slot}", daemon=True)
                    worker.start()
                    self.threads.append(worker)
            self.bus.changed.notify_all()

    def drain(self, room_id):
        """Run queued work synchronously through the same bounded workers."""
        with self.bus.changed:
            self.schedule(room_id)
            self.bus.changed.wait_for(lambda: self.bus.closing or
                                      (room_id not in self.ready and room_id not in self.batches))

    def speakers(self, row, schedule):
        batch = self.batches.get(row["room_id"])
        if batch and batch.turn_id == row["id"]:
            if row["status"] == "running":
                return list(batch.active)
            if row["status"] == "queued" and batch.waiting:
                return list(batch.waiting)
        return schedule.batch(row["step"] or 0)

    def cancel(self, room_id, turn_id):
        batch = self.batches.get(room_id)
        if not batch:
            if room_id in self.ready and not self.repo.next_turn(room_id):
                self.ready.pop(room_id)
            return
        if batch.turn_id != turn_id:
            return
        self.ready.pop(room_id, None)
        batch.waiting.clear()
        self.bus.discard(turn_id)
        for invocation in batch.active.values():
            invocation.cancel()
        if not batch.active:
            self._retire(room_id)

    def _retire(self, room_id):
        self.batches.pop(room_id, None)
        if not self.bus.closing and self.repo.next_turn(room_id):
            self.ready[room_id] = None
        self.bus.changed.notify_all()

    def _read_file(self, meta):
        with self.bus.changed:
            return self.repo.files.content(meta)

    def _claim(self, room_id):
        batch = self.batches.get(room_id)
        if batch is None:
            row = self.repo.next_turn(room_id)
            if row is None:
                self.bus.changed.notify_all()
                return
            schedule, step = Schedule.load(row), row["step"] or 0
            batch = Batch(row["id"], step, schedule, row["workspace"], schedule.batch(step))
            self.batches[room_id] = batch

        agents = self.registry.all()
        batch.refresh(agents)
        stage = batch.schedule.stage(batch.step)
        self.repo.start(batch.turn_id, batch.schedule)
        check = batch.schedule.moderation.verification if stage == "verify" else None
        history = self.repo.history_for(room_id, batch.turn_id, stage == "poll",
                                       check["message_ids"] if check else None)
        files = self.repo.files.inputs(room_id, batch.turn_id, batch.schedule, independent=stage == "poll")
        if check:
            wanted = set(check["file_ids"])
            files = [file for file in files if file["id"] in wanted]
            if len(files) != len(wanted):
                raise Problem("本轮核验所引用的文件版本不可用。")
        actor = batch.waiting.pop(0)
        members = [a for a in dict.fromkeys(batch.schedule.actors) if a in agents and agents[a].command]
        opinions = [m for m in history if m["turn_id"] == batch.turn_id][1:]
        briefing = batch.schedule.briefing(batch.step, actor, members, opinions, files)
        invocation = self.invocation(agents)
        spec = batch.schedule.steps[batch.step] if batch.schedule.steps else {}
        output = spec.get("output", batch.schedule.output)
        handoff = None
        # A verification always runs in its own input directory, even if it
        # references messages alone. Never fall back to the room's project.
        if files or output or check:
            invocation.input_file_ids = [meta["id"] for meta in files]
            handoff = FileJob(room_id, batch.turn_id, actor, spec.get("task", ""), output,
                              stage == "poll", files)
        if stage != "moderate":
            # A moderator may return only a private verification request. Commit
            # a public conclusion atomically after the entire answer is parsed.
            invocation.progress = partial(self.bus.progress, batch.turn_id, actor, invocation)
        batch.active[actor] = invocation
        if batch.waiting:
            self.ready[room_id] = None  # Rotate after each speaker, even inside a poll.
        self.bus.publish(room_id, batch.turn_id)
        return batch, actor, invocation, stage, history, agents, handoff, briefing

    def _finish(self, room_id, batch, actor, invocation, stage, briefing, answer, error):
        if self.batches.get(room_id) is not batch or batch.active.get(actor) is not invocation:
            return
        row = self.repo.turn_row(batch.turn_id)
        # A stop followed by an immediate retry can already have requeued this turn.
        if (row["status"] == "running" and (row["step"] or 0) == batch.step
                and batch.schedule.stage(batch.step) == stage):
            # Stage the transition from committed state. A failed transaction must
            # leave the speaker, draft, schedule and progress intact for a retry.
            schedule, step = Schedule.load(row), row["step"] or 0
            errors = dict(batch.errors)
            body = ""
            if error:
                errors[actor] = error
            else:
                try:
                    body = schedule.accept(step, actor, answer, briefing)
                    step += 1
                except IncompleteReply as exc:
                    # accept() stages poll order and intent in memory. Keep
                    # the previous durable plan if this reply is rejected.
                    schedule = Schedule.load(row)
                    errors[actor] = str(exc)
            if len(batch.active) > 1:
                status = "running"
            elif batch.waiting:
                status = "queued"
            elif errors:
                status = "failed"
            else:
                status = "done" if step == len(schedule.actors) else "queued"
            self.repo.finish_speaker(room_id, batch.turn_id, actor, body, invocation.model,
                                     invocation.model_source, step, status, schedule, " ".join(errors.values()),
                                     invocation.delivery, invocation.input_file_ids)
            batch.step, batch.schedule, batch.errors = step, schedule, errors
            self.bus.publish(room_id, batch.turn_id)
        del batch.active[actor]
        self.bus.discard(batch.turn_id, actor)
        if not batch.active and not batch.waiting:
            self._retire(room_id)

    def _fail_room(self, room_id, finished_actor=None, reason=None):
        """Contain unexpected job errors without losing a worker from the shared pool."""
        logging.exception("讨论 %s 调度失败", room_id)
        batch = self.batches.get(room_id)
        try:
            row = self.repo.turn_row(batch.turn_id) if batch else self.repo.next_turn(room_id)
            if row and row["status"] in ("queued", "running"):
                self.repo.set_status(row["id"], "failed", reason or "发言未能完成，可以从这里继续。")
                self.bus.publish(room_id, row["id"])
        except sqlite3.Error:
            logging.exception("无法保存讨论 %s 的失败状态", room_id)
            if batch:
                self.bus.discard(batch.turn_id)
            self.ready.pop(room_id, None)
            self.batches.pop(room_id, None)
            self.bus.changed.notify_all()
            return
        if batch:
            batch.active.pop(finished_actor, None)
            self.cancel(room_id, batch.turn_id)
        else:
            self._retire(room_id)

    def _work(self):
        while True:
            with self.bus.changed:
                self.bus.changed.wait_for(lambda: self.bus.closing or self.ready)
                if self.bus.closing:
                    return
                room_id, _ = self.ready.popitem(last=False)
                try:
                    job = self._claim(room_id)
                except Exception as exc:
                    if storage_busy(exc):
                        self.ready[room_id] = None
                        self.bus.changed.wait_for(lambda: self.bus.closing, timeout=.1)
                    else:
                        self._fail_room(room_id, reason=str(exc) if isinstance(exc, Problem) else None)
                    continue
                if not job:
                    continue
                batch, actor, invocation, stage, history, agents, handoff, briefing = job
                speakers, reply_to = list(batch.schedule.actors), batch.schedule.reply_to

            # Only a worker holding a slot may launch a CLI. No service lock during I/O.
            answer = error = ""
            try:
                prompt = prompt_for(actor, history, stage, agents, speakers, reply_to,
                                    handoff=bool(handoff and handoff.output), moderation=briefing)
                if handoff:
                    base = self.repo.runs / room_id
                    base.mkdir(parents=True, exist_ok=True)
                    project = "" if stage == "verify" else batch.workspace
                    answer, invocation.delivery = handoff.deliver(invocation, prompt, base, project,
                                                                  self._read_file)
                else:
                    answer = invocation.run(actor, prompt, batch.workspace or self.empty_workspace)
            except Exception as exc:
                reason = str(exc).strip() if isinstance(exc, (OSError, RuntimeError, ValueError, Problem)) else ""
                error = reason or f"{actor} 发言失败（{type(exc).__name__}）。"

            with self.bus.changed:
                while not self.bus.closing:
                    try:
                        self._finish(room_id, batch, actor, invocation, stage, briefing, answer, error)
                    except Exception as exc:
                        if storage_busy(exc):
                            # Release the shared lock during backoff. The answer stays
                            # in this worker, never in the queue of CLI invocations.
                            self.bus.changed.wait_for(lambda: self.bus.closing, timeout=.1)
                            continue
                        self._fail_room(room_id, actor)
                    break

    def shutdown(self):
        with self.bus.changed:
            self.bus.closing = True
            self.ready.clear()
            self.repo.shutdown()
            for room_id, batch in list(self.batches.items()):
                self.cancel(room_id, batch.turn_id)
            self.bus.publish()
        for worker in self.threads:
            worker.join()
