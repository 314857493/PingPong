const assert = require("node:assert/strict");
const {randomUUID} = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = ["diff", "drafts", "review", "app"].map(name => fs.readFileSync(path.join(__dirname, "../web/" + name + ".js"), "utf8")).join("\n");
const roomId = "1111111111111111";

// Exercise the actual composer and progress callbacks with a disconnected
// event stream and an in-memory POST handler. Never launch a CLI.
function client({onPost, content} = {}) {
  function node(tag) {
    return {
      tag, children: [], classList: {toggle() {}, add() {}}, style: {setProperty() {}}, dataset: {}, value: "", textContent: "",
      addEventListener(event, fn) { this[event] = fn; }, setAttribute() {}, removeAttribute() {}, focus() {},
      append(...items) { this.children.push(...items); }, before() {},
      prepend(...items) { this.children.unshift(...items); },
      replaceChildren(...items) { this.children = items; },
      querySelector(tag) { return this.children.find(child => child.tag === tag); },
      querySelectorAll(tag) { return this.children.filter(child => child.tag === tag); }
    };
  }
  const nodes = new Map(), posts = [];
  const $ = selector => {
    if (!nodes.has(selector)) nodes.set(selector, node(selector));
    return nodes.get(selector);
  };
  const document = Object.assign(node("document"), {querySelector: $, createElement: node,
    createElementNS: (_, tag) => node(tag), createDocumentFragment: node, body: node("body")});
  const env = {
    document, window: {location: {hash: "#room/" + roomId}, addEventListener() {}},
    matchMedia: () => ({matches: true, addEventListener() {}}), ResizeObserver: class {observe() {}},
    AbortController, crypto: {randomUUID}, TextDecoder, TextEncoder, NodeFilter: {SHOW_TEXT: 4},
    setTimeout: () => 0, clearTimeout() {},
    fetch: (url, options) => {
      if (content && /\/files\/\d+$/.test(url)) return {ok: true, json: () => ({content: content(url)})};
      if (options.method !== "POST") return new Promise(() => {});
      posts.push(JSON.parse(options.body));
      if (onPost) return {ok: true, json: () => onPost(posts.at(-1), posts.length)};
      if (posts.length === 1) throw Error("连接中断");
      return {ok: true, json: () => ({id: 8, room_id: roomId, messages: [{}]})};
    }
  };
  const app = vm.runInNewContext(source + `
    online = true;
    selected = ["beta"];
    ({turnStatus, showDraft, drawRoom, messageNode, review, bind: (turn, row) => liveTurn = {turn, row, nodes: new Map()},
      navigate: id => {
        window.location.hash = id === undefined ? "#" + window.location.hash.replace(/^#/, "") : id ? "#room/" + id : "";
        openRoute();
        online = true;
        review.sync(null, false, true);
        updateInput();
        return roomId;
      },
      setTurns: turns => timeline = {turns: new Map(turns.map(t => [t.id, t])), nodes: new Map(), backgrounds: new Map()}});
  `, env);
  function send(text) {
    if (text != null) {
      $("#message").value = text;
      $("#message").input({isComposing: false});
    }
    assert.equal($("#send").disabled, false);
    return $("#composer").submit({preventDefault() {}});
  }
  function chip(title) {
    const button = $("#refs").children.flatMap(child => child.children).find(b => b.title === title);
    assert.ok(button && !button.disabled, title);
    return button.onclick();
  }
  return {...app, $, posts, document, send, chip};
}

const flush = () => new Promise(resolve => setImmediate(resolve));
async function upload(app, name, text = "new") {
  const bytes = new TextEncoder().encode(text);
  const file = {name, size: bytes.length, arrayBuffer: async () => bytes};
  app.$("#upload").files = [file];
  app.$("#upload").onchange();
  await flush();
  assert.equal(app.review.hasFiles(), true);
}

function fileRoom(onPost) {
  const files = ["a.md", "b.md", "c.md"].map((path, i) =>
    ({id: i + 1, room_id: roomId, path, version: 1, actor: "you", message_id: 1, turn_id: 1, size: 3}));
  const revised = {...files[1], id: 4, version: 2, parent_id: 2, message_id: 2, turn_id: 2, size: 6};
  const result = {id: 2, room_id: roomId, messages: [{id: 2, files: [revised]}]};
  const app = client({onPost: onPost || (() => result), content: url => url.endsWith("/4") ? "latest" : "old"});
  const turns = [{id: 1, messages: [{id: 1, files}]}];
  app.setTurns(turns);
  app.review.sync({input_file_ids: [1, 2, 3], turns}, false, true);
  const acknowledge = () => app.review.sync({input_file_ids: [1, 4, 3], turns: [result]}, false, true);
  return {...app, files, result, acknowledge};
}

async function saveWhilePosting(app) {
  app.chip("沿用 3 个文件");
  await app.chip("查看 b.md · v1");
  await app.$("#edit").onclick();
  app.$("#editor").value = "latest";
  app.$("#editor").oninput();
  return {saving: app.$("#foot").children.find(b => b.title === "保存新版本").onclick()};
}

async function editUpload(app, path, text) {
  await app.chip("查看 " + path + " · 待发送");
  await app.$("#edit").onclick();
  const editor = app.$("#editor");
  editor.value = text;
  editor.oninput();
}

test("parallel errors remain visible alongside active controls and streaming drafts", () => {
  const app = client();
  for (const status of ["queued", "running"]) {
    const turn = {id: 9, status, stage: "poll", actors: ["alpha", "beta", "gamma"],
                  step: 1, speakers: ["beta"], error: "alpha 超时"};
    const row = app.turnStatus(turn);
    if (status === "running") {
      app.bind(turn, row);
      app.showDraft({actor: "beta", body: "答复", created: Date.now()});
    }
    assert.equal(row.querySelector("button").dataset.action, "stop");
    assert.match(row.querySelector("span").textContent, /已完成 1\/3.*beta/);
    assert.ok(!row.querySelector("span").hidden);
    assert.ok(row.children.some(n => n.className === "partial-error" && n.textContent === turn.error));
    const updated = app.turnStatus({...turn, step: 2});
    assert.match(updated.querySelector("span").textContent, /已完成 2\/3/);
  }
});

test("excerpt notices show character ranges and link only to the pinned original", () => {
  const {review} = client();
  const file = {id: 4, room_id: roomId, path: "orders.py", version: 1, actor: "you"};
  const later = {...file, id: 5, version: 2};
  const excerpt = {path: file.path, chars: 3977, total_chars: 75200};
  const reply = {id: 2, body: "意见保留", input_file_ids: [4],
    input_notice: {mode: "text", denied: "read_file", partial: [excerpt]}};
  const turn = {id: 1, messages: [{id: 1, files: [file]}, reply, {id: 3, files: [later]}]};
  review.sync({input_file_ids: [5], turns: [turn]}, false, true);
  function render(message) {
    let notice;
    review.decorate({querySelector(selector) {
      assert.equal(selector, ".message-body");
      return {before(node) { notice = node; }};
    }}, message, turn);
    return notice;
  }
  assert.equal(render({...reply, input_notice: undefined}), undefined);
  const notice = render(reply);
  assert.equal(notice.open, true);
  assert.equal(notice.querySelector("summary").textContent, "文件读取受限 · 1 个文件仅提供节选");
  const row = notice.querySelector("ul").querySelector("li");
  assert.equal(row.querySelector("button").title, "查看完整原文 orders.py · v1");
  assert.equal(row.querySelector("span").textContent, "前 3,977 个字符，共 75,200 个字符");
  const missing = render({...reply, input_file_ids: []});
  assert.equal(missing.querySelector("ul").querySelector("li").querySelector("button"), undefined);
});

test("a report reused later retains its original excerpt warning and current recipient", () => {
  const {$, review, setTurns} = client();
  const report = {id: 2, room_id: roomId, turn_id: 1, message_id: 3, actor: "agy", path: "review.md", version: 1};
  const author = {id: 3, actor: "agy", files: [report], input_notice: {mode: "text",
    partial: [{path: "a.py", chars: 300, total_chars: 700}]}};
  const share = {id: 4, files: [report], body: "分享报告"};
  const later = {id: 2, messages: [share, {id: 5, actor: "beta", input_file_ids: [2]}]};
  const turns = [{id: 1, messages: [{id: 1}, author]}, later];
  setTurns(turns);
  review.sync({input_file_ids: [2], turns}, false, true);
  review.decorate({append(row) { row.querySelector("button").onclick(); }}, share, later);
  const info = $("#foot").children[0];
  assert.ok(info.children.some(n => n.className === "receipt" && n.textContent === "agy 基于节选发布"));
  assert.ok(info.children.some(n => n.textContent === "beta 已接收"));
});

test("a pinned report keeps the excerpt flag without loading the author's page", () => {
  const {$, review, setTurns} = client();
  const report = {id: 7, room_id: roomId, turn_id: 1, message_id: 2, actor: "agy",
    path: "report.md", version: 1, based_on_excerpts: true};
  const share = {id: 50, files: [report], body: "分享报告"};
  const turn = {id: 42, messages: [share]};
  setTurns([turn]);
  review.sync({input_file_ids: [7], turns: [turn]}, false, true);
  review.decorate({append(row) { row.querySelector("button").onclick(); }}, share, turn);
  assert.ok($("#foot").children[0].children.some(n => n.textContent === "agy 基于节选发布"));
});

test("clearing inherited files stays explicit across SSE updates and a lost response", async () => {
  const {$, review, posts} = client();
  const files = [1, 2].map(id => ({id, path: id + ".md", version: 1, actor: "alpha", room_id: roomId}));
  review.sync({input_file_ids: [1, 2], turns: [{id: 4, messages: [{id: 6, files}]}]}, false, true);
  const buttons = $("#refs").children[0].children;
  assert.equal(buttons[0].title, "沿用 2 个文件");
  assert.equal(review.hasFiles(), false);
  buttons[0].onclick();
  assert.equal($("#refs").children.length, 3);
  $("#refs").children[1].children[1].onclick();
  assert.deepEqual(structuredClone(review.prepare(false).fields), {files: [{id: 2}]});
  $("#refs").children[0].children[1].onclick();
  assert.equal($("#refs").children[0].textContent, "本轮不带文件");
  $("#refs").children[1].onclick();
  assert.equal($("#refs").children.length, 1);
  $("#refs").children[0].children.find(b => b.title === "移除全部引用").onclick();
  $("#message").value = "继续";
  $("#message").input({isComposing: false});
  const submit = () => $("#composer").submit({preventDefault() {}});
  await submit();
  review.sync({input_file_ids: [2], turns: []}, false, true);
  await submit();
  assert.equal(posts.length, 2);
  assert.deepEqual(posts[0].files, []);
  assert.deepEqual(posts[1], posts[0]);
  assert.ok(posts[0].request_id);
  assert.ok(!("files" in review.prepare(false).fields));
});

test("clear all drops a hidden old version behind a same-path upload", async () => {
  const app = client(), {$, review} = app;
  const files = [1, 2, 3, 4, 5].map(id => ({id, path: id + ".md", version: 1, actor: "alpha", room_id: roomId}));
  review.sync({input_file_ids: files.map(f => f.id), turns: [{id: 1, messages: [{id: 1, files}]}]}, false, true);
  const refs = $("#refs");
  refs.children[0].children[0].onclick();
  refs.children[5].children[1].onclick();
  await upload(app, "1.md");
  assert.equal(review.prepare(false).fields.files.at(-1).parent_id, 1);
  refs.children[0].children.find(b => b.title === "移除全部引用").onclick();
  assert.deepEqual(structuredClone(review.prepare(false).fields), {files: []});
  assert.equal(refs.children[0].textContent, "本轮不带文件");
  assert.equal(review.hasFiles(), false);
});

function citations({review, document}, turn, message, text = message.body, parent = {}) {
  const buttons = [];
  document.createTreeWalker = () => {
    let read = false;
    const currentNode = {data: text, parentElement: {closest() {}, ...parent},
      replaceWith(node) { buttons.push(...node.children.filter(n => n.tag === "button")); }};
    return {nextNode() { if (read) return false; read = true; return true; }, currentNode};
  };
  review.decorate({append() {}, querySelector() {}}, message, turn);
  return buttons;
}

test("a later revision never turns an old prediction into a link", () => {
  const app = client(), {review} = app;
  const file = {id: 4, room_id: roomId, path: "orders.py", version: 1, actor: "you"};
  const edit = {...file, id: 5, version: 2}, later = {...file, id: 6, version: 3};
  const reply = {id: 2, input_file_ids: [4], files: [edit], body: "orders.py v1:3 orders.py v2:4 orders.py v3:5"};
  const turn = {id: 1, messages: [{id: 1, files: [file]}, reply]};
  const links = () => citations(app, turn, reply).map(n => n.textContent);
  review.sync({input_file_ids: [5], turns: [turn]}, false, true);
  const expected = ["orders.py v1:3", "orders.py v2:4"];
  assert.deepEqual(links(), expected);
  review.sync({input_file_ids: [6], turns: [{id: 2, messages: [{id: 3, files: [later]}]}]}, false, true);
  assert.deepEqual(links(), expected);
});

test("the delivered filename opens the same revision as its card, while lines default to the reviewed input", () => {
  const app = client();
  const before = {id: 121, room_id: roomId, path: "stock.csv", version: 2, actor: "agy", message_id: 232, turn_id: 112};
  const after = {...before, id: 122, version: 3, parent_id: 121, actor: "cursor", message_id: 234};
  const message = {id: 234, actor: "cursor", input_file_ids: [121], files: [after], body: "已按出库单扣减库存，交付 stock.csv。"};
  const turn = {id: 112, messages: [{id: 232, files: [before]}, message]};
  app.setTurns([turn]);
  app.review.sync({input_file_ids: [122], turns: [turn]}, false, true);
  const [link] = citations(app, turn, message);
  assert.equal(link.title, "查看 stock.csv · v3");
  link.onclick();
  const version = () => app.$("#version").querySelector("span").textContent;
  assert.equal(version(), "v2 → v3");
  message.body = "stock.csv:3 stock.csv v3:3 in/stock.csv:3 out/stock.csv:3 stock.csv v2";
  const actual = citations(app, turn, message).map(button => { button.onclick(); return version(); });
  assert.deepEqual(actual, ["v2", "v3", "v2", "v3", "v2"]);
  // Inline Markdown splits the filename and its explicit version into two nodes.
  for (const localName of ["code", "strong"]) {
    const inline = nodeValue => citations(app, turn, message, "stock.csv", {localName, nextSibling: {nodeValue}});
    const [pinned] = inline(" v2:3。");
    assert.equal(pinned.textContent, "stock.csv");
    pinned.onclick();
    assert.equal(version(), "v2");
    assert.equal(app.$("#cite").title, "引用第 3 行");
    assert.equal(inline(" v4").length, 0);
    assert.equal(inline("（v4）").length, 0);
    assert.equal(inline("（v2，id 122）").length, 0);
    inline("（v2，id 121）第 2–4 行")[0].onclick();
    assert.equal(version(), "v2");
    assert.equal(app.$("#cite").title, "引用第 2–4 行");
    assert.equal(inline("](file:///other/stock.csv)").length, 0);
  }
  message.body = "stock.csv（v3）第 2–4 行，stock.csv（v4），stock.csv（v2，id 122）。";
  const plain = citations(app, turn, message);
  assert.equal(plain.length, 1);
  plain[0].onclick();
  assert.equal(version(), "v3");
  assert.equal(app.$("#cite").title, "引用第 2–4 行");
});

test("revision and file ID constrain both sides of a line range across inline Markdown", () => {
  const app = client();
  const before = {id: 121, path: "stock.csv", version: 2, room_id: roomId};
  const after = {...before, id: 122, version: 3, parent_id: 121};
  const message = {id: 2, input_file_ids: [121], files: [after], body:
    "stock.csv:3（v3，id 122） stock.csv#L2-L4 v2，in/stock.csv:3（v3，id 122） out/stock.csv:3（v3，id 121）"};
  const turn = {id: 1, messages: [{id: 1, files: [before]}, message]};
  app.review.sync({turns: [turn]}, false, true);
  assert.deepEqual(citations(app, turn, message).map(b => b.title),
    ["查看 stock.csv · v3 第 3 行", "查看 stock.csv · v2 第 2 行"]);
  for (const localName of ["code", "strong"]) {
    const inline = (text, nodeValue) => citations(app, turn, message, text, {localName, nextSibling: {nodeValue}});
    assert.equal(inline("stock.csv:3", "（v3，id 122）")[0].title, "查看 stock.csv · v3 第 3 行");
    assert.equal(inline("stock.csv:3", "（id 122，version 3）")[0].title, "查看 stock.csv · v3 第 3 行");
    assert.equal(inline("in/stock.csv:3", "（id 122，version 3）").length, 0);
    assert.equal(inline("stock.csv v2", ":3")[0].title, "查看 stock.csv · v2 第 3 行");
    assert.equal(inline("in/stock.csv:3", "（v3）").length, 0);
    assert.equal(inline("stock.csv:3", "（v3，id 121）").length, 0);
    assert.equal(inline("stock.csv:3", " v4").length, 0);
  }
});

test("only ranges within the loaded revision may be cited, including empty and short files", async () => {
  const app = client({content: url => url.endsWith("/1") ? "a\nb\nc\nd\n" : ""});
  const files = ["four.csv", "empty.csv"].map((path, i) =>
    ({path, id: i + 1, room_id: roomId, actor: "you", version: 1}));
  const message = {id: 2, actor: "agy", input_file_ids: [1, 2], body:
    "in/four.csv:2-4 in/four.csv:1-999 in/four.csv:5 in/empty.csv:1"};
  const turn = {id: 1, messages: [{id: 1, files}, message]};
  app.setTurns([turn]);
  app.review.sync({turns: [turn]}, false, true);
  const links = citations(app, turn, message);
  assert.equal(links.length, 4);
  for (const [i, link] of links.entries()) {
    const loaded = link.onclick();
    const cite = app.$("#cite");
    assert.equal(cite.disabled, true);
    await loaded;
    assert.equal(cite.disabled, false);
    assert.equal(cite.title, i ? "引用" : "引用第 2–4 行");
  }
  message.body = "in/four.csv:0 in/four.csv:1-0 in/four.csv#L4-L2 in/four.csv 第 3–1 行";
  assert.equal(citations(app, turn, message).length, 0);
});

test("workspace references open the pinned file and the exact line range including Chinese paths", () => {
  const app = client();
  const files = ["stock.csv", "receipt.json", "acceptance.csv", "目录/中文 报告.csv"].map((path, i) =>
    ({id: 122 + i, room_id: roomId, path, version: i ? 1 : 3, actor: "you"}));
  const message = {id: 244, input_file_ids: files.map(file => file.id),
    body: "`in/stock.csv`（v3，id 122）第 2–4 行。`in/receipt.json`（v1，id 123）第 1 行。in/acceptance.csv:1-4，in/目录/中文 报告.csv:2"};
  const turn = {id: 114, messages: [{id: 240, files}, message]};
  app.review.sync({input_file_ids: message.input_file_ids, turns: [turn]}, false, true);
  const [stock, receipt, paths] = message.body.split("。");
  function inline(text) {
    const [, name, nodeValue] = text.split("`");
    return citations(app, turn, message, name, {localName: "code", nextSibling: {nodeValue}});
  }
  const buttons = [...inline(stock), ...inline(receipt), ...citations(app, turn, message, paths)];
  assert.deepEqual(buttons.map(b => b.textContent),
    ["in/stock.csv", "in/receipt.json", "in/acceptance.csv:1-4", "in/目录/中文 报告.csv:2"]);
  buttons[0].onclick();
  assert.equal(app.$("#cite").title, "引用第 2–4 行");
  buttons[1].onclick();
  assert.equal(app.$("#cite").title, "引用第 1 行");
  buttons[2].onclick();
  assert.equal(app.$("#cite").title, "引用第 1–4 行");
  buttons[3].onclick();
  assert.equal(app.$("#filepath").textContent, "目录/中文 报告.csv");
  assert.equal(app.$("#cite").title, "引用第 2 行");
});

test("workspace links never take a filename from a longer path, URL, or an unreceived version", () => {
  const app = client();
  const file = {id: 1, room_id: roomId, path: "stock.csv", version: 1, actor: "you"};
  const report = {...file, id: 2, path: "report.md"};
  const message = {id: 2, input_file_ids: [1], files: [report], body: [
    "file:///tmp/in/stock.csv#L3", "https://example.com/in/stock.csv", "https://example.com/?q=in/stock.csv",
    "[stock.csv](file:///tmp/other.csv)", "abc/in/stock.csv", "../in/stock.csv", "C:\\tmp\\stock.csv",
    "in/stock.csv.bak", "in/stock.csv.1", "in/stock.csv/child", "other-stock.csv", "stock.csv?raw=1",
    "in/stock.csv v2:3", "out/stock.csv", "in/report.md", "out/report.md#L1-L4"
  ].join(" ")};
  const turn = {id: 1, messages: [{id: 1, files: [file]}, message]};
  app.review.sync({input_file_ids: [1, 2], turns: [turn]}, false, true);
  assert.deepEqual(citations(app, turn, message).map(link => link.textContent), ["out/report.md#L1-L4"]);
});

test("a delayed SSE selection cannot undo a POST, but an older turn retry still updates it", async () => {
  const app = client(), {$, review} = app;
  const file = {id: 1, room_id: roomId, path: "orders.py", version: 1, actor: "you"};
  const first = {id: 1, messages: [{id: 1, files: [file]}]};
  const second = {id: 2, room_id: roomId, messages: [{id: 2, files: [{...file, id: 2, version: 2}]}]};
  const title = () => $("#refs").children[0].children[0].title;
  const receive = (turn, id) => review.sync({input_file_ids: [id], turns: [turn]}, false, true);
  receive(first, 1);
  await upload(app, file.path);
  const plan = review.prepare(false);
  review.sent(roomId, second, plan);
  assert.match(title(), /v2$/);
  receive(first, 1);
  assert.match(title(), /v2$/);
  receive(second, 2);
  receive(first, 1);
  assert.match(title(), /v1$/);
  review.sent(roomId, second, plan);
  assert.match(title(), /v1$/);
});

test("a delayed save and a later share both survive until the stream confirms their turns", async () => {
  for (const event of ["none", "before", "after"]) {
    let release;
    const first = new Promise(resolve => { release = resolve; });
    const added = {id: 5, room_id: roomId, path: "x.md", version: 1, actor: "you", turn_id: 3, message_id: 3};
    const third = {id: 3, room_id: roomId, messages: [{id: 3, files: [added]}]};
    const app = fileRoom((_, count) => count === 1 ? first : third);
    const {saving} = await saveWhilePosting(app);
    await upload(app, "x.md");
    await app.send("");
    if (event === "before") app.acknowledge();
    release(app.result);
    await saving;
    if (event === "after") app.acknowledge();
    app.chip("沿用 4 个文件");
    app.chip("移除引用 a.md · v1");
    app.review.sync({input_file_ids: [1, 4, 3, 5], turns: [third]}, false, true);
    await app.send("继续评审");
    assert.deepEqual(app.posts[2].files.map(file => file.id).sort(), [3, 4, 5], event);
  }
});

test("a delayed save respects a later historical pin or a full replacement", async () => {
  for (const pin of [true, false]) {
    let release;
    const first = new Promise(resolve => { release = resolve; });
    const added = {id: 5, room_id: roomId, path: "x.md", version: 1, actor: "you", turn_id: 3, message_id: 3};
    const app = fileRoom((_, count) => count === 1 ? first :
      {id: 3, room_id: roomId, messages: [{id: 3, files: [pin ? app.files[1] : added]}]});
    const {saving} = await saveWhilePosting(app);
    if (pin) app.$("#cite").onclick();
    else await upload(app, "x.md");
    await app.send(pin ? "" : "只看 x");
    release(app.result);
    await saving;
    if (pin) app.chip("沿用 3 个文件");
    app.chip(pin ? "移除引用 b.md · v1" : "移除引用 x.md · v1");
    await app.send("再核对");
    assert.deepEqual(app.posts[2].files.map(file => file.id).sort(), pin ? [1, 3] : []);
  }
});

test("a save follows its room across navigation without taking over a newer editor", async () => {
  for (const returned of [false, true]) {
    let release;
    const first = new Promise(resolve => { release = resolve; });
    const app = fileRoom(() => first);
    const {saving} = await saveWhilePosting(app);
    app.navigate("2222222222222222");
    if (returned) {
      app.navigate(roomId);
      app.review.sync({input_file_ids: [1, 2, 3], turns: [{id: 1, messages: [{id: 1, files: app.files}]}]}, false, true);
    }
    await upload(app, "next.md");
    await editUpload(app, "next.md", "new draft");
    release(app.result);
    await saving;
    assert.equal(app.$("#editor").value, "new draft");
    assert.equal(app.review.prepare(false).fields.files[0].content, "new draft");
    app.chip("移除引用 next.md · 待发送");
    if (returned) {
      app.chip("沿用 3 个文件");
      app.chip("移除引用 b.md · v2");
    } else assert.equal(app.$("#refs").children.length, 0);
  }
});

test("the opening message shows background as separate collapsed plain text only when present", () => {
  const {messageNode, setTurns} = client();
  const message = {id: 1, actor: "you", body: "本轮问题", created: Date.now()};
  const turn = {id: 1, messages: [message]};
  setTurns([turn]);
  const details = () => messageNode(message, false, false, turn).children[1].querySelector("details");
  assert.equal(details(), undefined);
  message.background = "  @Cursor 之前提到\n<b>依次发言</b>\n";
  const block = details();
  assert.equal(block.querySelector("summary").textContent, "讨论背景");
  assert.ok(!block.open);
  assert.equal(block.querySelector("div").textContent, message.background);
  block.open = true;
  assert.equal(details().open, true);
  setTurns([turn]);
  assert.ok(!details().open);
});

test("an empty input selection does not invalidate the opening on every new reply", () => {
  const {$, review, drawRoom, setTurns} = client();
  const question = {id: 1, actor: "you", created: Date.now(), body: "请各自评审", background: "上轮依次发言"};
  const turn = {id: 1, status: "done", messages: [question]};
  const room = {id: roomId, input_file_ids: [], turns: [turn]};
  setTurns(room.turns);
  function opening() {
    review.sync(room, false, true);
    drawRoom(room);
    return $("#transcript").children[0].children.find(n => n.tag === "article");
  }
  const first = opening();
  turn.messages.push({id: 2, actor: "agy", created: Date.now(), body: "答复", input_file_ids: []});
  assert.ok(opening() === first);
});

test("turn-level input notices survive completion without adding phantom messages", () => {
  const {$, review, drawRoom, setTurns} = client();
  const file = {id: 4, room_id: roomId, path: "a.py", version: 1, actor: "you"};
  const turn = {id: 1, status: "running", messages: [{id: 1, actor: "you", body: "评审", files: [file], created: Date.now()}],
    speakers: ["agy"], input_notices: [{step: 1, from: "beta", mode: "files", denied: "command", input_file_ids: []}]};
  setTurns([turn]);
  function render() {
    const room = {id: roomId, turns: [turn], input_file_ids: [4]};
    review.sync(room, false, true);
    drawRoom(room);
    const nodes = $("#transcript").children[0].children;
    assert.equal(nodes.filter(n => n.tag === "article").length, 1);
    return nodes.find(n => n.className === "turn-notices").children;
  }
  const active = render();
  assert.equal(active.length, 1);
  assert.match(active[0].textContent, /第 1 步.*beta.*命令执行受限/);
  turn.status = "done";
  turn.input_notices.push({step: 2, from: "agy", mode: "text", denied: "", input_file_ids: [4],
    partial: [{path: file.path, chars: 6, total_chars: 31}]});
  const done = render();
  assert.equal(done.length, 2);
  assert.match(done[1].querySelector("summary").textContent, /第 2 步.*agy.*仅提供节选/);
  const link = done[1].querySelector("ul").querySelector("li").querySelector("button");
  assert.equal(link.title, "查看完整原文 a.py · v1");
  link.onclick();
  assert.ok($("#foot").children[0].children.some(n => n.textContent === "agy 仅收到节选"));
});

test("cancelling an identical upload restores the same scope as cancelling different bytes", async () => {
  for (const contents of ["old", "different"]) {
    const app = fileRoom();
    await upload(app, "b.md", contents);
    const remove = app.$("#refs").children[0].children[1];
    remove.onclick();
    await app.send("继续评审");
    assert.ok(!("files" in app.posts[0]), contents);
  }
});

test("identical uploads reuse a pinned ID only if the actual outgoing bytes still match", async () => {
  for (const sharing of [true, false]) {
    const app = fileRoom();
    await upload(app, "b.md", "old");
    await app.send(sharing ? "" : "评审");
    const field = sharing ? "add_files" : "files";
    assert.deepEqual(app.posts[0][field], [{id: 2}]);
    for (const apply of [true, false]) {
      const edited = fileRoom();
      await upload(edited, "b.md", "old");
      await editUpload(edited, "b.md", "latest");
      if (apply) await edited.$("#foot").children.find(b => b.title === "更新附件").onclick();
      await edited.send(sharing ? "" : "评审");
      assert.deepEqual(edited.posts[0][field], [{path: "b.md", content: "latest", parent_id: 2}]);
    }
  }
});

test("an identical local upload preserves its published excerpt warning until edited", async () => {
  const app = client({content: () => "old"});
  const report = {id: 7, path: "notes.md", actor: "agy", room_id: roomId, size: 3, version: 1, based_on_excerpts: true};
  app.review.sync({input_file_ids: [7], turns: [{id: 1, messages: [{id: 1, files: [report]}]}]}, false, true);
  await upload(app, report.path, "old");
  const badge = () => app.$("#refs").children[0].children[0].querySelector("small").textContent;
  assert.match(badge(), /基于节选/);
  await app.chip("查看 notes.md · 待发送");
  assert.ok(app.$("#foot").children[0].children.some(n => /agy 基于节选发布/.test(n.textContent)));
  await editUpload(app, report.path, "different");
  assert.doesNotMatch(badge(), /基于节选/);
  app.$("#foot").children.find(b => b.title === "取消编辑").onclick();
  assert.match(badge(), /基于节选/);
});

test("an upload sharing a name with a dirty draft cannot silently replace it", async () => {
  const app = fileRoom();
  await upload(app, "b.md", "old");
  await editUpload(app, "b.md", "unsaved");
  await upload(app, "b.md", "incoming");
  assert.match(app.$("#notify").textContent, /已附上/);
  await app.send("评审编辑稿");
  assert.deepEqual(app.posts[0].files, [{path: "b.md", content: "unsaved", parent_id: 2}]);
});

test("sharing a revision replaces its old pin even when another file is removed in flight", async () => {
  for (const sseFirst of [true, false]) {
    let release;
    const first = new Promise(resolve => { release = resolve; });
    const app = fileRoom((_, count) => count === 1 ? first : app.result);
    app.chip("沿用 3 个文件");
    app.chip("移除引用 a.md · v1");
    await upload(app, "b.md", "latest");
    const sending = app.send("");
    assert.equal(app.posts[0].add_files[0].content, "latest");
    app.chip("移除引用 c.md · v1");
    if (sseFirst) app.acknowledge();
    release(app.result);
    await sending;
    if (!sseFirst) app.acknowledge();
    await app.send("请评审");
    assert.deepEqual(app.posts[1].files, [{id: 4}]);
  }
});

test("a receipt cannot clear an upload re-edited or replaced while sharing", async () => {
  for (const replace of [false, true]) {
    let release;
    const first = new Promise(resolve => { release = resolve; });
    const app = fileRoom((_, count) => count === 1 ? first : app.result);
    await upload(app, "b.md", "latest");
    const sending = app.send("");
    if (replace) {
      app.chip("移除引用 b.md · 待发送");
      await upload(app, "b.md", "other");
    } else await editUpload(app, "b.md", "other");
    release(app.result);
    await sending;
    app.acknowledge();
    await app.send("下一步");
    assert.equal(app.posts[1].files[0].content, "other");
    assert.equal(app.posts[1].files[0].parent_id, replace ? 2 : 4);
  }
});

test("removing a newer draft uncovers the revision just shared, not the earlier pin", async () => {
  for (const apply of [false, true]) for (const sseFirst of [false, true]) {
    let release;
    const first = new Promise(resolve => { release = resolve; });
    const app = fileRoom((_, count) => count === 1 ? first : app.result);
    app.chip("沿用 3 个文件");
    app.chip("移除引用 a.md · v1");
    await upload(app, "b.md", "latest");
    const sending = app.send("");
    await editUpload(app, "b.md", "next edit");
    if (apply) await app.$("#foot").children.find(b => b.title === "更新附件").onclick();
    if (sseFirst) app.acknowledge();
    release(app.result);
    await sending;
    if (!sseFirst) app.acknowledge();
    assert.equal(app.review.prepare(false).fields.files.find(f => f.path === "b.md").parent_id, 4);
    app.chip("移除引用 b.md · 待发送");
    await app.send("继续评审");
    assert.deepEqual(app.posts[1].files.map(f => f.id).sort(), [3, 4]);
  }
});

test("a newly re-pinned historical version is not consumed by an older request", async () => {
  let release;
  const first = new Promise(resolve => { release = resolve; });
  const app = fileRoom((_, count) => count === 1 ? first : app.result);
  app.chip("沿用 3 个文件");
  await app.chip("查看 b.md · v1");
  app.$("#cite").onclick();
  const sending = app.send("第一次");
  app.chip("移除引用 b.md · v1");
  app.$("#toggle").onclick();
  app.$("#cite").onclick();
  release(app.result);
  await sending;
  app.acknowledge();
  await app.send("明确沿用第一版");
  assert.deepEqual(app.posts[1].files, [{id: 2}]);
});

test("retry after a lost share receipt reuses the request only for unchanged bytes", async () => {
  for (const change of [false, true]) {
    const app = fileRoom((_, count) => {
      if (count === 1) throw Error("连接中断");
      return app.result;
    });
    await upload(app, "b.md", "old");
    await editUpload(app, "b.md", "latest");
    await app.send("");
    app.acknowledge();
    if (change) await editUpload(app, "b.md", "changed");
    await app.send("");
    if (change) {
      assert.notEqual(app.posts[1].request_id, app.posts[0].request_id);
      assert.equal(app.posts[1].add_files[0].content, "changed");
    } else assert.deepEqual(app.posts[1], app.posts[0]);
  }
});

test("room creation carries subsequent text, edited uploads and slow reads to the new room only", async () => {
  const createdId = "2222222222222222";
  for (const slow of [false, true]) {
    let release, read;
    const first = new Promise(resolve => { release = resolve; });
    const opened = {id: 4, room_id: createdId, messages: [{id: 11}]};
    const app = client({onPost: (_, count) => count === 1 ? first : opened});
    app.navigate("");
    const creating = app.send("初始问题");
    app.$("#message").value = "补充信息";
    app.$("#message").input({isComposing: false});
    if (slow) {
      app.$("#upload").files = [{name: "extra.md", size: 3, arrayBuffer: () => new Promise(r => { read = r; })}];
      app.$("#upload").onchange();
    } else {
      await upload(app, "extra.md");
      await editUpload(app, "extra.md", "edited");
    }
    release(opened);
    await creating;
    assert.equal(app.$("#send").disabled, true, "the blank route must not accept another send before hashchange");
    assert.equal(app.navigate(), createdId);
    if (slow) {
      assert.equal(app.$("#send").disabled, true);
      read(new TextEncoder().encode("new"));
      await flush();
    }
    assert.equal(app.$("#message").value, "补充信息");
    await app.send();
    assert.equal(app.posts[1].room_id, createdId);
    assert.deepEqual(app.posts[1].files, [{path: "extra.md", content: slow ? "new" : "edited"}]);
    app.navigate("");
    assert.equal(app.$("#message").value, "");
    assert.equal(app.review.hasFiles(), false);
  }
});

test("a late room creation must not change another room or take its draft", async () => {
  const createdId = "2222222222222222";
  let release;
  const first = new Promise(resolve => { release = resolve; });
  const app = client({onPost: (_, count) => count === 1 ? first : {id: 9, room_id: roomId, messages: [{}]}});
  app.navigate("");
  const creating = app.send("建新房间");
  app.$("#message").value = "留在新房间";
  await upload(app, "next.md");
  app.navigate(roomId);
  app.$("#message").value = "另一房间";
  app.$("#message").input({isComposing: false});
  await upload(app, "other.md");
  release({id: 8, room_id: createdId, messages: [{}]});
  await creating;
  assert.equal(app.$("#message").value, "另一房间");
  await app.send();
  assert.equal(app.posts[1].room_id, roomId);
  assert.equal(app.posts[1].files[0].path, "other.md");
  app.navigate(createdId);
  assert.equal(app.$("#message").value, "留在新房间");
  assert.equal(app.review.prepare(false).fields.files[0].path, "next.md");
  app.navigate("");
  assert.equal(app.review.hasFiles(), false);
});

async function delayedRoom() {
  const id = "2222222222222222";
  const file = {id: 7, room_id: id, path: "a.md", version: 1, actor: "you", message_id: 1, turn_id: 1, size: 3};
  const opened = {id: 1, room_id: id, messages: [{id: 1, files: [file]}]};
  let release;
  const first = new Promise(resolve => { release = resolve; });
  const app = client({onPost: (_, count) => count === 1 ? first : {id: count, room_id: id, messages: [{}]}});
  app.navigate("");
  await upload(app, "a.md");
  const creating = app.send("");
  function visit() {
    app.navigate(id);
    app.review.sync({input_file_ids: [7], turns: [opened]}, false, true);
  }
  return {...app, id, visit, finish: () => { release(opened); return creating; }};
}

test("visiting an SSE-listed room before its receipt does not strand the next draft in a blank room", async () => {
  for (const current of ["blank", "created", "other"]) {
    const app = await delayedRoom();
    app.visit();
    app.navigate("");
    app.$("#message").value = "继续核对";
    await upload(app, "extra.md", "follow-up");
    if (current === "created") app.visit();
    if (current === "other") app.navigate(roomId);
    await app.finish();
    if (current === "blank") assert.equal(app.navigate(), app.id);
    if (current === "other") {
      assert.equal(app.$("#message").value, "");
      assert.equal(app.review.hasFiles(), false);
      app.visit();
    }
    assert.equal(app.$("#message").value, "继续核对", current);
    await app.send();
    assert.equal(app.posts[1].room_id, app.id);
    assert.deepEqual(app.posts[1].files, [{path: "extra.md", content: "follow-up"}]);
    app.navigate("");
    assert.equal(app.$("#message").value, "");
    assert.equal(app.review.hasFiles(), false);
  }
});

test("an already open destination keeps live textarea edits when the original POST completes", async () => {
  const app = await delayedRoom();
  app.visit();
  app.$("#message").value = "留在已打开的房间";
  app.$("#message").input({isComposing: false});
  await app.finish();
  app.navigate("");
  assert.equal(app.$("#message").value, "");
  assert.equal(app.review.hasFiles(), false);
  app.visit();
  assert.equal(app.$("#message").value, "留在已打开的房间");
  await app.send();
  assert.equal(app.posts[1].room_id, app.id);
  assert.ok(!("files" in app.posts[1]));
});

test("the active draft wins a creation race and the other draft returns in that room after sending", async () => {
  for (const current of ["blank", "created"]) {
    const app = await delayedRoom();
    app.visit();
    app.$("#message").value = "新房间";
    await upload(app, "new.md", "new room");
    app.navigate("");
    app.$("#message").value = "原页面";
    await upload(app, "extra.md", "extra");
    if (current === "created") app.visit();
    await app.finish();
    if (current === "blank") assert.equal(app.navigate(), app.id);
    const drafts = [["原页面", "extra.md"], ["新房间", "new.md"]];
    if (current === "created") drafts.reverse();
    for (const [text, path] of drafts) {
      assert.equal(app.$("#message").value, text);
      const before = app.posts.length;
      await app.send();
      assert.equal(app.posts.length, before + 1);
      assert.equal(app.posts.at(-1).room_id, app.id);
      assert.deepEqual(app.posts.at(-1).files.map(f => f.path), [path]);
      app.navigate("");
      assert.equal(app.$("#message").value, "");
      assert.equal(app.review.hasFiles(), false);
      app.visit();
    }
  }
});

test("a slow file read stays with its draft even across a sidebar visit and a conflicting edit", async () => {
  for (const slowFirst of [false, true]) {
    const app = await delayedRoom();
    let read;
    app.$("#upload").files = [{name: "slow.md", size: 3, arrayBuffer: () => new Promise(r => { read = r; })}];
    app.$("#upload").onchange();
    app.visit();
    app.$("#message").value = "另一条";
    await app.finish();
    if (slowFirst) {
      read(new TextEncoder().encode("abc"));
      await flush();
    }
    await app.send();
    assert.ok(!("files" in app.posts[1]));
    if (!slowFirst) {
      assert.equal(app.review.reading(), true);
      read(new TextEncoder().encode("abc"));
      await flush();
    }
    await app.send("读完了");
    assert.equal(app.posts[2].room_id, app.id);
    assert.deepEqual(app.posts[2].files, [{path: "slow.md", content: "abc"}]);
  }
});
