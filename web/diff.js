"use strict";

// A run holds only its two starting offsets and length. The viewer requests
// individual rows as they scroll into view, including for very long files.
function fileDiff(before, after) {
  function lines(text) {
    if (!text) return [];
    const result = text.split(/\r?\n/);
    if (result.at(-1) === "") result.pop();
    return result;
  }
  const original = lines(before), updated = lines(after);
  const change = before != null;
  const missingEnd = text => Boolean(text && !text.endsWith("\n"));
  const oldEnd = missingEnd(before), newEnd = missingEnd(after);
  const equal = (i, j) => original[i] === updated[j] &&
    (oldEnd && i === original.length - 1) === (newEnd && j === updated.length - 1);
  const runs = [];
  let x = 0, y = 0, length = 0, added = 0, deleted = 0, approximate = false;
  function take(kind, count) {
    if (!count) return;
    runs.push({kind, count, start: length, x, y});
    length += count;
    if (kind === "add") added += count;
    else x += count;
    if (kind === "del") deleted += count;
    else y += count;
  }

  // Myers' shortest edit path. Bound trace size and comparisons for unrelated
  // inputs. Both files remain fully readable if the changed block is too large.
  function align(n, m) {
    const limit = Math.min(n + m, 1024), trace = [];
    if (Math.abs(n - m) > limit) return null;
    const edge = new Int32Array(2 * limit + 3), zero = limit + 1;
    let budget = 3000000;
    for (let d = 0; d <= limit; d++) {
      trace.push(edge.slice());
      for (let k = -d; k <= d; k += 2) {
        const p = zero + k;
        let i = k === -d || (k !== d && edge[p - 1] < edge[p + 1]) ? edge[p + 1] : edge[p - 1] + 1;
        let j = i - k;
        while (i < n && j < m && equal(x + i, y + j)) {
          if (--budget <= 0) return null;
          i++; j++;
        }
        edge[p] = i;
        if (i < n || j < m) continue;
        const moves = [];
        for (let h = d; h > 0; h--) {
          const row = trace[h], diag = i - j, q = zero + diag;
          const add = diag === -h || (diag !== h && row[q - 1] < row[q + 1]);
          const prev = diag + (add ? 1 : -1);
          const a = row[zero + prev], b = a - prev;
          moves.push(["", Math.min(i - a, j - b)], [add ? "add" : "del", 1]);
          i = a; j = b;
        }
        moves.push(["", i]);
        return moves.reverse();
      }
    }
    return null;
  }

  if (!change) take("", updated.length);
  else {
    let n = original.length, m = updated.length, head = 0;
    while (head < n && head < m && equal(head, head)) head++;
    take("", head);
    while (n > x && m > y && equal(n - 1, m - 1)) { n--; m--; }
    const moves = n > x && m > y && align(n - x, m - y);
    if (moves) {
      for (const [kind, count] of moves) take(kind, count);
    } else {
      approximate = n > x && m > y;
      take("del", n - x);
      take("add", m - y);
    }
    take("", updated.length - m);
  }
  function row(index) {
    let left = 0, right = runs.length;
    while (right - left > 1) {
      const mid = (left + right) >> 1;
      if (runs[mid].start > index) right = mid;
      else left = mid;
    }
    const run = runs[left], offset = index - run.start;
    const old = !change || run.kind === "add" ? 0 : run.x + offset + 1;
    const next = run.kind === "del" ? 0 : run.y + offset + 1;
    return {kind: run.kind, old, next, text: next ? updated[next - 1] : original[old - 1],
            missing: next ? newEnd && next === updated.length : oldEnd && old === original.length};
  }
  return {length, row, added, deleted, approximate};
}
