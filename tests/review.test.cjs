const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/review.js"), "utf8");
const FileDraft = vm.runInNewContext(source + "\nFileDraft", {TextEncoder});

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
