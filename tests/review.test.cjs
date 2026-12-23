const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = ["drafts", "review"].map(name => fs.readFileSync(path.join(__dirname, "../web/" + name + ".js"), "utf8")).join("\n");
const {FileDraft, FileSelection, fileReferences, citedFile, fileOccurrence, nextDelivery, inputStatus, revisionBase} =
  vm.runInNewContext(source + "\n({FileDraft, FileSelection, fileReferences, citedFile, fileOccurrence, nextDelivery, inputStatus, revisionBase})", {TextEncoder});
const unchanged = item => item;
const fields = selection => structuredClone(selection.prepare(false, unchanged).fields);

test("sending an edited upload uses the current text and its encoded byte count", () => {
  const file = {local: true, content: "old\r\n", size: 5, parent_id: 8};
  const draft = new FileDraft(file.content);
  assert.equal(draft.attachment(file), file);
  draft.update("新版\n");
  const upload = draft.attachment(file);
  assert.equal(upload.content, "新版\r\n");
  assert.equal(upload.size, 8);
  assert.equal(upload.parent_id, 8);
  assert.equal(file.content, "old\r\n");
});

test("an in-flight upload matches retries but cannot clear a later edit", () => {
  const file = {local: true, content: "old"};
  const draft = new FileDraft(file.content);
  draft.update("sent");
  const sent = draft.attachment(file);
  assert.equal(draft.attachment(file), sent);
  draft.update("newer");
  assert.notEqual(draft.attachment(file), sent);
  assert.equal(sent.content, "sent");
  draft.update("old");
  assert.equal(draft.attachment(file), file);
});

test("editing a published file does not change a pinned reference", () => {
  const file = {id: 8, version: 2};
  const draft = new FileDraft("published");
  draft.update("unsaved");
  assert.equal(draft.attachment(file), file);
  assert.equal(draft.content, "unsaved");
});

test("the active room inherits until exclusions narrow the next question, even to no files", () => {
  const a = {id: 3, path: "orders.py"}, b = {id: 5, path: "notes.md"};
  const room = new FileSelection(), other = new FileSelection();
  assert.deepEqual(fields(room), {});
  assert.deepEqual(room.files([a, b]), [a, b]);
  room.remove(a, [a, b]);
  assert.deepEqual(fields(room), {files: [{id: 5}]});
  assert.deepEqual(fields(other), {});
  const retry = room.prepare(false, unchanged);
  room.remove(b, [a, b]);
  room.sent(retry, [b], unchanged);
  assert.deepEqual(fields(room), {files: []});
  const clear = room.prepare(false, unchanged);
  assert.deepEqual(fields(room), structuredClone(clear.fields));
  room.sent(clear, [], unchanged);
  assert.deepEqual(fields(room), {});
});

test("cancelling a local upload restores the prior choice, removing a published pin clears it", () => {
  const room = new FileSelection();
  const a = {id: 3, path: "orders.py"}, b = {id: 4, path: "review.md"};
  const file = {id: "upload", local: true, path: a.path, content: "edited", parent_id: a.id};
  room.staged.set(file.path, file);
  assert.deepEqual(fields(room), {files: [{path: a.path, content: file.content, parent_id: a.id}]});
  room.remove(file, [a, b]);
  assert.deepEqual(fields(room), {});
  room.remove(b, [a, b]);
  room.staged.set(file.path, file);
  assert.equal(room.files([a, b]).length, 1);
  room.remove(file, [a, b]);
  assert.deepEqual(fields(room), {files: [{id: a.id}]});
  const pinned = new FileSelection();
  pinned.staged.set(a.path, a);
  assert.deepEqual(fields(pinned), {files: [{id: a.id}]});
  pinned.remove(a, [a, b]);
  pinned.staged.set(file.path, file);
  pinned.remove(file, [a, b]);
  assert.deepEqual(fields(pinned), {files: []});
});

test("sharing appends only the upload and preserves exclusions, edits and pinned versions", () => {
  const room = new FileSelection();
  const file = {local: true, path: "a.md", content: "A"}, saved = {id: 9, path: "a.md"};
  const draft = new FileDraft(file.content), attachment = item => draft.attachment(item);
  room.staged.set(file.path, file);
  draft.update("B");
  const send = room.prepare(true, attachment);
  assert.deepEqual(structuredClone(send.fields), {
    note: true, message: "分享了 a.md", add_files: [{path: file.path, content: "B"}]
  });
  draft.update("C");
  room.sent(send, [saved], attachment);
  assert.equal(room.prepare(false, attachment).fields.files[0].content, "C");
  room.sent(room.prepare(true, attachment), [saved], attachment);
  assert.equal(room.inherits, true);
  const excluded = {id: 11, path: "old.txt"}, keep = {id: 12, path: "keep.txt"};
  room.remove(excluded, [excluded, keep]);
  room.staged.set(file.path, file);
  const share = room.prepare(true, unchanged);
  assert.equal(share.fields.add_files.length, 1);
  room.sent(share, [saved], unchanged);
  assert.deepEqual(fields(room), {files: [{id: keep.id}, {id: saved.id}]});
});

test("legacy reports ignore a summary parent but respect an explicitly pinned personal version", () => {
  const path = "results/agy/review.md";
  const first = {id: 1, path, version: 1}, second = {id: 2, path, version: 2};
  const summary = {id: 3, path: "review.md", version: 2};
  const catalog = new Map([first, second, summary].map(file => [file.id, file]));
  const paths = new Map([[path, [first, second]], [summary.path, [summary]]]);
  const legacy = {id: 4, path, version: 3, parent_id: summary.id};
  assert.equal(revisionBase(legacy, catalog, paths), second);
  assert.equal(revisionBase({...legacy, parent_id: first.id}, catalog, paths), first);
  assert.equal(revisionBase({...first, parent_id: summary.id}, catalog, paths), undefined);
});

test("an empty input list never falls back to the opening attachment", () => {
  const file = {id: 4, path: "orders.py"};
  const legacy = {id: 2}, check = {id: 3, input_file_ids: []};
  const turn = {messages: [{id: 1, files: [file]}, legacy, check]};
  const catalog = new Map([[file.id, file]]);
  const opening = fileReferences(turn, turn.messages[0], catalog);
  assert.equal(citedFile(opening, "in/orders.py"), file);
  assert.equal(citedFile(opening, "out/orders.py"), undefined);
  assert.equal(fileReferences(turn, legacy, catalog).get(file.path).input, file);
  assert.equal(fileReferences(turn, check, catalog).size, 0);
});

test("workspace prefixes constrain explicit versions to the message's own inputs and outputs", () => {
  const input = {id: 7, path: "stock.csv", version: 2};
  const output = {id: 8, path: input.path, version: 3, parent_id: input.id};
  const other = {id: 9, path: input.path, version: 4};
  const catalog = new Map([output, other].map(file => [file.id, file]));
  const message = {id: 2, input_file_ids: [7], files: [output]};
  const turn = {messages: [{id: 1}, message]};
  const partial = fileReferences(turn, message, catalog);
  assert.equal(citedFile(partial, "stock.csv", undefined, 3), undefined);
  assert.equal(citedFile(partial, "out/stock.csv", undefined, 3), output);
  assert.equal(citedFile(partial, "stock.csv", 3, 3), output);
  catalog.set(input.id, input);
  const refs = fileReferences(turn, message, catalog);
  assert.equal(citedFile(refs, "stock.csv", undefined, 3), input);
  assert.equal(citedFile(refs, "stock.csv", 2), input);
  assert.equal(citedFile(refs, "stock.csv", 3, 1), output);
  assert.equal(citedFile(refs, "stock.csv", 4), undefined);
  assert.equal(citedFile(refs, "in/stock.csv", 3), undefined);
  assert.equal(citedFile(refs, "out/stock.csv", 2), undefined);
  assert.equal(citedFile(refs, "out/stock.csv", 3), output);
});

test("a real in or out directory cannot silently shadow a workspace alias", () => {
  const input = {id: 1, path: "a.md"}, nested = {id: 2, path: "in/a.md"};
  const output = {id: 3, path: "a.md"}, another = {id: 4, path: "out/a.md"};
  const catalog = new Map([input, nested, output, another].map(file => [file.id, file]));
  const message = {id: 2, input_file_ids: [1, 2, 4], files: [output]};
  const refs = fileReferences({messages: [{id: 1}, message]}, message, catalog);
  assert.equal(citedFile(refs, "in/a.md"), undefined);
  assert.equal(citedFile(refs, "out/a.md"), undefined);
  assert.equal(citedFile(refs, "in/in/a.md"), nested);
  assert.equal(citedFile(refs, "in/out/a.md"), another);
  const only = {...message, input_file_ids: [2], files: []};
  assert.equal(citedFile(fileReferences({messages: [only]}, only, catalog), "in/a.md"), nested);
});

test("the same source version can have different recipients and input coverage in one turn", () => {
  const file = {id: 7, path: "orders.py"};
  const opening = {id: 10, files: [file]}, full = {id: 11, input_file_ids: [7]};
  const limited = {id: 12, input_file_ids: [7], input_notice: {mode: "text", denied: "read_file",
    partial: [{path: file.path, chars: 3977, total_chars: 75200}]}};
  const turn = {id: 4, messages: [opening, full, limited]};
  const recipient = message => nextDelivery(turn, fileOccurrence(turn, message, file));
  assert.equal(recipient(opening), full);
  assert.equal(inputStatus(recipient(full).input_notice, file.path), "");
  assert.equal(recipient(limited), limited);
  assert.equal(inputStatus(recipient(limited).input_notice, file.path), "仅收到节选");
  assert.equal(inputStatus(limited.input_notice, "other.py"), "已收到全文");
  assert.equal(inputStatus({...limited.input_notice, partial: [{path: file.path, chars: 0}]}, file.path), "未收到正文");
});

test("a reply after a blocked tool is distinct from a complete text fallback", () => {
  assert.equal(inputStatus(), "");
  assert.equal(inputStatus({mode: "files", denied: "read_file"}), "文件读取受限");
  assert.equal(inputStatus({mode: "files", denied: "command"}, "file.py"), "命令执行受限");
  assert.equal(inputStatus({mode: "files", denied: "other"}), "工具调用受限");
  assert.equal(inputStatus({mode: "text", denied: "command", partial: []}), "命令执行受限 · 已提供完整文本");
});

test("a reused version follows the handoff where it was referenced, not where it was created", () => {
  const source = {id: 7, path: "orders.py", message_id: 1, turn_id: 1};
  const earlier = {id: 1, steps: [{}], messages: [
    {id: 1, files: [source]}, {id: 2, input_file_ids: [7], files: [{id: 8, path: "old.md"}]}
  ]};
  const later = {id: 2, steps: [{}], messages: [
    {id: 3, files: [source]}, {id: 4, input_file_ids: []},
    {id: 5, input_file_ids: [7], files: [{id: 9, path: "new.md"}]}
  ]};
  for (const turn of [earlier, later]) {
    const origin = fileOccurrence(turn, turn.messages[0], source);
    assert.equal(origin.turn_id, turn.id);
    assert.equal(origin.message_id, turn.messages[0].id);
    assert.equal(nextDelivery(turn, origin), turn.messages.at(-1));
  }
  assert.equal(source.turn_id, 1);
  assert.equal(nextDelivery(later, fileOccurrence(later, later.messages.at(-1), source)).files[0].path, "new.md");
});
