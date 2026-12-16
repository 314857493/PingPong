const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/diff.js"), "utf8");
const diff = vm.runInNewContext(source + "\nfileDiff");

test("change and deletion line numbers map to different source versions", () => {
  const change = diff("first\nold\nlast\n", "first\nnew\nextra\nlast\n");
  const rows = Array.from({length: change.length}, (_, i) => change.row(i));
  assert.deepEqual(rows.map(r => [r.old, r.next, r.text]), [
    [1, 1, "first"], [2, 0, "old"], [0, 2, "new"], [0, 3, "extra"], [3, 4, "last"]
  ]);
  assert.equal(change.added, 2);
  assert.equal(change.deleted, 1);
});

test("empty content, blank lines and line ending changes", () => {
  assert.equal(diff(null, "").length, 0);
  assert.equal(diff("", "\n").added, 1);
  assert.equal(diff("a\r\n", "a\n").added, 0);
  const final = diff("a\n", "a");
  assert.equal(final.deleted, 1);
  assert.equal(final.row(1).missing, true);
});

test("large repeated inputs retain unchanged blocks and support direct row lookup", () => {
  const unchanged = "same\n".repeat(50000);
  const comparison = diff("a\n" + unchanged + "b\n", "x\n" + unchanged + "y\n");
  assert.equal(comparison.added, 2);
  assert.equal(comparison.deleted, 2);
  assert.equal(comparison.row(40000).text, "same");
  assert.equal(comparison.row(comparison.length - 1).next, 50002);
  const replaced = diff("before\n".repeat(6000), "after\n".repeat(6000));
  assert.equal(replaced.approximate, true);
  assert.equal(replaced.row(5999).old, 6000);
  assert.equal(replaced.row(6000).next, 1);
});
