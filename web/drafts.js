"use strict";

class FileDraft {
  constructor(original) {
    this.initial = original.replace(/\r\n?/g, "\n");
    this.crlf = original.includes("\r\n");
    this.update(this.initial);
  }
  update(value) {
    this.value = value;
    this.request = this.snapshot = null;
  }
  get changed() { return this.value !== this.initial; }
  get content() { return this.crlf ? this.value.replace(/\n/g, "\r\n") : this.value; }

  // A pending upload follows the editor. Published versions stay pinned until
  // the user saves a new revision. Keep the snapshot stable across retries.
  attachment(file) {
    if (!file.local || !this.changed) return file;
    if (!this.snapshot) {
      const content = this.content;
      this.snapshot = {...file, content, size: new TextEncoder().encode(content).length};
    }
    return this.snapshot;
  }
}

// A local upload stays editable until it is sent, even if the room already
// holds these exact bytes. Only serialization can reuse an existing version.
function serializeFile(item) {
  if (!item.local) return {id: item.id};
  if (item.parent_id && item.content === item.parentContent) return {id: item.parent_id};
  const data = {path: item.path, content: item.content};
  if (item.parent_id) data.parent_id = item.parent_id;
  return data;
}

// Null follows the room. An explicit empty list clears the next question.
// A staged upload can temporarily cover a previously selected same-path file.
class FileSelection {
  constructor() {
    this.kept = null;
    this.staged = new Map();
    this.edits = new Map();
    this.reading = false;
  }
  get inherits() { return this.kept === null && !this.staged.size; }
  files(inherited = [], staged = this.staged) {
    if (!staged.size && this.kept === null) return inherited;
    const kept = (this.kept || []).filter(f => !staged.has(f.path));
    return [...kept, ...staged.values()];
  }
  attachment(file) {
    return this.edits.get(file.id)?.attachment(file) || file;
  }
  stage(item, valid) {
    // Each explicit pin is a new selection, even if another copy of that
    // exact version was included in a POST that has yet to return.
    const staged = new Map(this.staged).set(item.path, item.local ? item : {...item});
    if (!valid(this.files([], staged).map(file => this.attachment(file)))) return false;
    this.staged = staged;
    return true;
  }
  remove(file, inherited) {
    if (this.staged.delete(file.path)) {
      if (file.local) this.edits.delete(file.id);
      else this.kept = (this.kept || []).filter(f => f.path !== file.path);
    } else {
      this.kept = (this.kept || inherited).filter(f => f.id !== file.id);
    }
  }
  clear() {
    for (const file of this.staged.values()) if (file.local) this.edits.delete(file.id);
    this.staged.clear();
    this.kept = [];
  }
  prepare(sharing, attachment = file => this.attachment(file)) {
    const selected = sharing ? [...this.staged.values()] : this.files();
    const items = selected.map(attachment);
    const fields = {};
    if (sharing) {
      fields.note = true;
      fields.message = items.length === 1 ? "分享了 " + items[0].path : "分享了 " + items.length + " 个文件";
      fields.add_files = items.map(serializeFile);
    } else if (!this.inherits) fields.files = items.map(serializeFile);
    return {items, kept: this.kept, fields};
  }
  sent(plan, saved, attachment = file => this.attachment(file)) {
    const versions = new Map(saved.map(file => [file.path, file]));
    const accepted = new Map();
    for (const item of plan.items) {
      const file = this.staged.get(item.path);
      if (!file) continue;
      const revision = versions.get(item.path);
      if (attachment(file) === item) {
        this.staged.delete(item.path);
        if (file.local) this.edits.delete(file.id);
      } else if (revision && file.local && file.id === item.id) {
        // A later edit to this upload descends from the just-published bytes.
        // A replacement upload has a different ID and keeps its own base.
        file.parent_id = revision.id;
        file.parentContent = item.content;
        const edit = this.edits.get(file.id);
        if (edit) edit.snapshot = null;
      } else continue;
      // A later edit still covers this version until the user removes it.
      if (revision) accepted.set(item.path, revision);
    }
    if (!plan.fields.note && this.kept === plan.kept && !this.staged.size) {
      this.kept = null;
    } else if (this.kept && accepted.size) {
      // Merge by path into the current selection. Never restore an unrelated
      // exclusion or an old version that had been covered by this upload.
      const selected = new Map(this.kept.map(file => [file.path, file]));
      for (const [path, file] of accepted) selected.set(path, file);
      this.kept = [...selected.values()];
    }
  }
}

// The composer, editor and in-flight file reads belong to the same draft.
// Creating a room changes its key, not the identity of that work in progress.
class RoomDraft {
  constructor() {
    this.text = "";
    this.participants = null;
    this.files = new FileSelection();
    this.pending = null;
    this.posting = false;
    this.next = null;
  }
  get edited() {
    return Boolean(this.text || this.participants || !this.files.inherits || this.files.reading || this.files.edits.size);
  }
  request(payload) {
    if (!this.pending || JSON.stringify(this.pending.payload) !== JSON.stringify(payload)) {
      this.pending = {payload, request_id: crypto.randomUUID()};
    }
    return this.pending;
  }
  sent(message) {
    const {participants} = this.pending.payload;
    if (participants && JSON.stringify(this.participants) === JSON.stringify(participants)) this.participants = null;
    if (this.text.trim() === message) this.text = "";
    this.pending = null;
  }
}

class RoomDrafts {
  constructor() { this.rooms = new Map(); }
  get(id) {
    if (!this.rooms.has(id)) this.rooms.set(id, new RoomDraft());
    return this.rooms.get(id);
  }
  created(draft, id, active) {
    if (!id || this.rooms.get("") !== draft) return;
    this.rooms.delete("");
    // SSE may have exposed the new room before its POST returned. A visit
    // alone creates an empty draft. If both were edited, keep them separate.
    const target = this.rooms.get(id);
    const preferTarget = target?.posting || (target?.edited && (active !== draft || !draft.edited));
    const [first, next] = preferTarget ? [target, draft] : [draft, target];
    if (next?.edited) first.next = next;
    this.rooms.set(id, first);
  }
  advance(draft, id) {
    if (draft.next && !draft.edited && this.rooms.get(id) === draft) {
      this.rooms.set(id, draft.next);
      draft.next = null;
    }
  }
}
