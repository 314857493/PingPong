"use strict";

const $ = (selector) => document.querySelector(selector);
const apiRoot = "/api/v1";
const legacyRoot = "/api";
const appName = $(".brand strong").textContent;
let choices = [], names = new Map([["you", "你"]]);
let selected = [], catalogKey = "";
let logos = new Map();
const stream = $("#stream");
const input = $("#message");
const firstSpeaker = $("#first");
const speakerMenu = $("#speaker-menu");
const mentionMenu = $("#mention-menu");
let mention = null;
const narrow = matchMedia("(max-width: 680px)");
const clock = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
const dayLabel = new Intl.DateTimeFormat("zh-CN", {month: "long", day: "numeric", weekday: "short"});
const drafts = new RoomDrafts();
let draft = drafts.get("");
let roomId = "", guide = false, events, timeline, liveTurn, online = false;
let roomList = [], lastDisplay = "", lastActivity = "";

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  svg.setAttribute("class", "ico");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}

function avatar(actor) {
  const src = logos.get(actor);
  const mark = element("span", "avatar " + (src ? "branded" : actor === "you" ? "you" : "guest"));
  mark.setAttribute("aria-hidden", "true");
  if (src) {
    const image = element("img");
    image.alt = "";
    image.src = src;
    mark.append(image);
  } else if (actor === "you") mark.append(icon("person"));
  else mark.textContent = Array.from(agentName(actor))[0]?.toUpperCase() || "·";
  return mark;
}

function agentName(id) {
  return names.get(id) || id;
}

function speakerIdentity(id) {
  const label = element("span", "speaker-identity");
  if (id) label.append(avatar(id));
  label.append(element("span", "speaker-name", id ? agentName(id) : (choices.length ? "请选择参与者" : "暂无可用的 Agent")));
  return label;
}

function positionMenu(menu, rect, preferAbove = false) {
  const viewport = window.visualViewport;
  const top = viewport?.offsetTop || 0;
  const left = viewport?.offsetLeft || 0;
  const above = rect.top - top - 14;
  const below = top + (viewport?.height || window.innerHeight) - rect.bottom - 14;
  menu.style.removeProperty("--menu-space");
  const height = menu.offsetHeight;
  const opensAbove = (preferAbove && above >= height) || (below < height && above > below);
  menu.style.setProperty("--menu-space", Math.max(0, opensAbove ? above : below) + "px");
  const limit = left + (viewport?.width || window.innerWidth) - menu.offsetWidth - 8;
  menu.style.left = Math.max(left + 8, Math.min(rect.left, limit)) + "px";
  menu.style.top = (opensAbove ? rect.top - 6 - menu.offsetHeight : rect.bottom + 6) + "px";
}

function positionMenus() {
  if (!speakerMenu.hidden) positionMenu(speakerMenu, firstSpeaker.getBoundingClientRect());
  if (!mention) return;
  // A textarea has no DOM range for the @. Measure the same wrapping at its text width.
  const measure = element("div", "mention-measure");
  const marker = element("span", "", input.value.slice(mention.start));
  measure.style.width = input.clientWidth + "px";
  measure.append(input.value.slice(0, mention.start), marker);
  input.after(measure);
  const line = marker.getClientRects()[0];
  measure.remove();
  const box = input.getBoundingClientRect();
  const top = box.top + line.top - input.scrollTop;
  if (top >= box.bottom || top + line.height <= box.top) return closeMentions();
  positionMenu(mentionMenu, {left: box.left + line.left - 8, top, bottom: top + line.height}, true);
}

function adjacentOption(row, key) {
  if (key === "ArrowDown") return row.nextElementSibling || row.parentElement.firstElementChild;
  return row.previousElementSibling || row.parentElement.lastElementChild;
}

function openSpeakerMenu(focusId = selected[0]) {
  const rows = choices.filter(agent => selected.includes(agent.id)).map(({id}) => {
    const row = element("button", "speaker-option");
    row.type = "button";
    row.tabIndex = -1;
    row.value = id;
    row.setAttribute("role", "menuitemradio");
    row.setAttribute("aria-checked", String(id === selected[0]));
    row.append(speakerIdentity(id));
    if (id === selected[0]) row.append(icon("check"));
    return row;
  });
  speakerMenu.replaceChildren(...rows);
  speakerMenu.hidden = false;
  firstSpeaker.setAttribute("aria-expanded", "true");
  positionMenus();
  (rows.find(row => row.value === focusId) || speakerMenu.querySelector('[aria-checked="true"]')).focus();
}

function closeSpeakerMenu() {
  speakerMenu.hidden = true;
  firstSpeaker.setAttribute("aria-expanded", "false");
}

function closeMentions() {
  mention = null;
  mentionMenu.hidden = true;
  input.removeAttribute("aria-activedescendant");
}

function highlightMention(row) {
  mention.active?.setAttribute("aria-selected", "false");
  mention.active = row;
  row.setAttribute("aria-selected", "true");
  input.setAttribute("aria-activedescendant", row.id);
}

function updateMentions() {
  const end = input.selectionStart;
  // Keep the address boundary in sync with discussion.addressed (including 请@ and email).
  const match = input.value.slice(0, end).match(/(?:^|[^\w@＠])[@＠]([^@＠\n]*)$/);
  if (!match || end !== input.selectionEnd || document.activeElement !== input) return closeMentions();
  const query = match[1].toLowerCase();
  const matches = choices.filter(({id, name}) => selected.includes(id) &&
    (id.startsWith(query) || name.toLowerCase().startsWith(query)));
  if (!matches.length) return closeMentions();

  const rows = matches.map(({id, name}) => {
    const row = element("div", "mention-option");
    row.id = "mention-option-" + id;
    row.dataset.id = id;
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", "false");
    row.append(speakerIdentity(id));
    if (id !== name.toLowerCase()) row.append(element("span", "mention-id", "@" + id));
    return row;
  });
  mention = {start: end - match[1].length - 1, end};
  mentionMenu.replaceChildren(...rows);
  mentionMenu.hidden = false;
  mentionMenu.scrollTop = 0;
  highlightMention(rows[0]);
  positionMenus();
}

function insertMention(row) {
  const {start, end} = mention;
  const id = row.dataset.id, name = agentName(id);
  // An ID also disambiguates custom agents with the same display name.
  const alias = name.toLowerCase();
  const ambiguous = [...names].some(([key, label]) => key !== id && (key === alias || label.toLowerCase() === alias));
  const address = "@" + (ambiguous ? id : name);
  const next = input.value[end] || "";
  const separator = /[\n\t，。！？、：,.!?:]/.test(next) ? "" : " ";
  closeMentions();
  input.setRangeText(address + separator, start, next === " " ? end + 1 : end, "end");
  updateInput();
  showError("");
}

function drawChoices() {
  const roster = document.createDocumentFragment(), examples = document.createDocumentFragment();
  for (const agent of choices) {
    const label = element("label", "agent-choice");
    const checkbox = element("input");
    checkbox.type = "checkbox";
    checkbox.value = agent.id;
    const mark = avatar(agent.id);
    const tick = element("span", "choice-tick");
    tick.append(icon("check"));
    mark.append(tick);
    label.append(checkbox, mark, element("span", "choice-name", agent.name));
    roster.append(label);

    if (choices.length < 2) continue;
    const example = element("div", "example"), heading = element("div", "example-title");
    heading.append(avatar(agent.id), element("h2", "", "在 " + agent.name + " 里"));
    const peers = choices.filter(a => a.id !== agent.id).slice(0, 2).map(a => a.name);
    const line = element("div", "example-line"), copy = element("button", "icon-button copy");
    copy.setAttribute("aria-label", "复制 " + agent.name + " 邀请示例");
    copy.append(icon("copy"));
    line.append(element("p", "", "请你和 " + peers.join("、") + " 一起讨论这个方案，最后给出结论。有分歧的地方请说明原因。"), copy);
    example.append(heading, line);
    examples.append(example);
  }
  $("#intro p").textContent = choices.length ? "和大家聊聊，或用 @ 点名提问。" :
    "安装受支持的客户端，或用 peer.py agents add 接入本机命令。";
  $(".roster").hidden = !choices.length;
  $(".guide-inner > p").textContent = choices.length >= 2 ?
    "在工作会话里点名邀请参与者，答复会回到发起会话。" : "接入两位或更多 Agent 后，就可以从工作会话发起邀请。";
  $("#participants").replaceChildren(roster);
  $("#client-examples").replaceChildren(examples);
}

function selectMembers(ids) {
  selected = ids.filter(id => choices.some(agent => agent.id === id));
  for (const box of $("#participants").querySelectorAll("input")) box.checked = selected.includes(box.value);
  firstSpeaker.disabled = selected.length < 2;
  firstSpeaker.replaceChildren(speakerIdentity(selected[0]));
  if (selected.length > 1) firstSpeaker.append(element("span", "speaker-suffix", "默认先发言"));
  if (!firstSpeaker.disabled) firstSpeaker.append(icon("down"));
  if (firstSpeaker.disabled) closeSpeakerMenu();
  else if (!speakerMenu.hidden) openSpeakerMenu(document.activeElement.value);
  updateInput();
  if (mention) updateMentions();
}

function syncAgents(agents, room) {
  const key = JSON.stringify(agents);
  const changed = key !== catalogKey;
  if (changed) {
    catalogKey = key;
    timeline?.nodes.clear();
    names = new Map([["you", "你"], ...agents.map(a => [a.id, a.name])]);
    logos = new Map(agents.filter(a => a.icon).map(a => [a.id, a.icon]));
    choices = agents.filter(a => a.available);
    drawChoices();
  }
  const ids = draft.participants || (room?.participants?.length ? room.participants : choices.map(a => a.id));
  if (changed || JSON.stringify(ids) !== JSON.stringify(selected)) selectMembers(ids);
}

async function api(path, options = {}) {
  const response = await fetch(path, {cache: "no-store", ...options});
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error?.message || data.error || "本机服务暂时无法处理请求。");
    error.status = response.status;
    throw error;
  }
  return data;
}

function post(path, data) {
  return api(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)});
}

function updateInput() {
  const writing = Boolean(input.value.trim());
  const sharing = !writing && review?.hasFiles();
  $("#send").disabled = draft.posting || !online || review?.reading() || (!sharing && (!selected.length || !writing));
  $("#send span").textContent = sharing ? "分享" : "发送";
  input.style.height = "auto";
  if (input.scrollHeight) input.style.height = Math.min(180, Math.max(50, input.scrollHeight)) + "px";
}

function connection(value) {
  online = value;
  const node = $("#connection");
  node.className = value ? "online" : "offline";
  node.lastElementChild.textContent = value ? "本机已连接" : "正在重连";
  updateInput();
}

function showError(message) {
  const node = $("#form-error");
  node.textContent = message;
  node.hidden = !message;
}

function drawHistory() {
  const links = document.createDocumentFragment();
  for (const room of roomList) {
    const link = element("a", room.busy ? "busy" : "");
    link.href = "#room/" + room.id;
    link.title = room.title;
    if (room.id === roomId && !guide) link.setAttribute("aria-current", "page");
    link.append(icon("msg"), element("span", "", room.title));
    links.append(link);
  }
  if (!roomList.length) links.append(element("p", "empty-history", "还没有讨论"));
  $("#history").replaceChildren(links);
  if (guide) $("#client-link").setAttribute("aria-current", "page");
  else $("#client-link").removeAttribute("aria-current");
}

// Render common CLI Markdown with DOM nodes. Model output is always text.
function inline(parent, text) {
  const pattern = /(\x60[^\x60\n]+\x60|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\(https?:\/\/[^\s)]+\))/g;
  let offset = 0;
  for (const found of text.matchAll(pattern)) {
    parent.append(text.slice(offset, found.index));
    const token = found[0];
    if (token.startsWith("**")) parent.append(element("strong", "", token.slice(2, -2)));
    else if (token.charCodeAt(0) === 96) parent.append(element("code", "", token.slice(1, -1)));
    else {
      const cut = token.indexOf("](");
      const link = element("a", "", token.slice(1, cut));
      link.href = token.slice(cut + 2, -1);
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      parent.append(link);
    }
    offset = found.index + token.length;
  }
  parent.append(text.slice(offset));
}

function markdown(text) {
  const result = element("div", "message-body");
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  let paragraph = [], list = null;
  const flush = () => {
    if (paragraph.length) {
      const p = element("p");
      inline(p, paragraph.join("\n"));
      result.append(p);
      paragraph = [];
    }
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = line.match(/^\s*(\x60{3,}|~{3,})/);
    const item = line.match(/^\s*([-*+]|\d+[.)])\s+(.*)/);
    const heading = line.match(/^#{1,6}\s+(.*)/);
    if (fence) {
      flush(); list = null;
      const code = [];
      while (++i < lines.length && !lines[i].trimStart().startsWith(fence[1])) code.push(lines[i]);
      const pre = element("pre");
      pre.append(element("code", "", code.join("\n")));
      result.append(pre);
    } else if (item) {
      flush();
      const tag = /^\d/.test(item[1]) ? "ol" : "ul";
      if (!list || list.localName !== tag) { list = element(tag); result.append(list); }
      const li = element("li");
      inline(li, item[2]); list.append(li);
    } else if (heading || /^>\s?/.test(line)) {
      flush(); list = null;
      const block = element(heading ? "h3" : "blockquote");
      inline(block, heading ? heading[1] : line.replace(/^>\s?/, ""));
      result.append(block);
    } else if (!line.trim()) {
      flush(); list = null;
    } else {
      list = null; paragraph.push(line);
    }
  }
  flush();
  return result;
}

function messageNode(message, conclusion, streaming = false, turn = null) {
  const article = element("article", streaming ? "message streaming" : "message");
  article.dataset.actor = message.actor;
  const column = element("div");
  const header = element("header", "message-head");
  const timestamp = new Date(message.created);
  const when = element("time", "", clock.format(timestamp));
  when.dateTime = timestamp.toISOString();
  header.append(element("strong", "", agentName(message.actor)));
  if (message.model) {
    const model = element("span", "message-model", message.model);
    if (message.model_source === "selection") {
      model.append("（已选）");
      model.title = "客户端当前选用的模型，本次回复未返回具体型号";
    }
    header.append(model);
  }
  header.append(when);
  if (conclusion) header.append(element("span", "conclusion", "讨论总结"));
  column.append(header, streaming ? element("div", "message-body", message.body) : markdown(message.body));
  if (message.background) {
    // Rebuilding citations or reconnecting must not collapse an open excerpt.
    const {backgrounds} = timeline;
    if (!backgrounds.has(message.id)) {
      const block = element("details", "message-background");
      block.append(element("summary", "", "讨论背景"), element("div", "", message.background));
      backgrounds.set(message.id, block);
    }
    column.append(backgrounds.get(message.id));
  }
  if (!streaming) review?.decorate(column, message, turn);
  article.append(avatar(message.actor), column);
  return article;
}

const stageActions = {moderate: "梳理意见", verify: "核实分歧", close: "整理结论"};

function turnActivity(turn, speakers = turn.speakers) {
  const actor = speakers.map(agentName).join("、");
  const action = stageActions[turn.stage];
  const who = actor ? actor + " " : "";
  const progress = turn.error && turn.stage === "poll" ? "已完成 " + turn.step + "/" + turn.actors.length + " · " : "";
  if (turn.status === "queued") return progress + "等待 " + who + (action || "发言");
  return progress + who + "正在" + (action || "思考") + "…";
}

function turnStatus(turn) {
  const active = ["queued", "running"].includes(turn.status);
  const label = active ? turnActivity(turn) : turn.status === "stopped" ? "本轮已停止" : turn.error;
  const row = element("div", "turn-status " + turn.status);
  if (active) row.append(element("i", "activity-dot"));
  row.append(element("span", "", label));
  const action = active ? "stop" : "retry";
  const button = element("button", "turn-action");
  button.type = "button";
  button.dataset.action = action;
  button.dataset.turn = turn.id;
  button.append(icon(active ? "stop" : "retry"), active ? "停止" : "从这里继续");
  row.append(button);
  if (active && turn.error) {
    const error = element("span", "partial-error", turn.error);
    error.setAttribute("role", "status");
    row.append(error);
  }
  return row;
}

function showDraft(message) {
  const {nodes, row, turn} = liveTurn;
  const {actor, body, reset, model} = message;
  const node = nodes.get(actor);
  if (node && !reset) {
    node.querySelector(".message-body").firstChild.appendData(body);
    const label = node.querySelector(".message-model");
    if (label?.textContent !== model) {
      if (label) label.remove();
      if (model) node.querySelector("time").before(element("span", "message-model", model));
    }
    return;
  }
  if (body) {
    const next = messageNode(message, false, true);
    if (node) node.replaceWith(next);
    else row.before(next);
    nodes.set(actor, next);
  } else {
    node?.remove();
    nodes.delete(actor);
  }
  // Keep the stage visible while the verification or conclusion streams in.
  if (stageActions[turn.stage] || turn.error) return;
  const waiting = turn.speakers.filter(id => !nodes.has(id));
  const label = row.querySelector("span");
  label.hidden = row.querySelector("i").hidden = !waiting.length;
  label.textContent = waiting.length ? turnActivity(turn, waiting) : "";
}

function nearEnd() {
  return stream.scrollHeight - stream.scrollTop - stream.clientHeight < 95;
}

function drawRoom(room, previews = []) {
  liveTurn = null;
  const fresh = room?.id !== lastDisplay;
  const atEnd = nearEnd();
  const top = stream.scrollTop;
  const content = document.createDocumentFragment();
  const activeLabels = [];
  $("#intro").hidden = Boolean(room);
  $(".workspace").dataset.empty = String(!room);
  $("#location").textContent = guide ? "客户端" : (room?.title || "讨论室");
  document.title = (room?.title || (guide ? "客户端" : "多 Agent 讨论室")) + " · " + appName;
  input.placeholder = room ? (review?.enabled() ? "继续讨论，或拖入文件…" : "继续讨论，或补充你的想法…") : "输入你想讨论的问题…";
  if (room?.workspace) {
    const project = element("p", "project-line");
    project.append(icon("folder"), room.workspace);
    content.append(project);
  }
  function appendStatus(turn) {
    const row = turnStatus(turn);
    content.append(row);
    if (turn.status === "running") {
      liveTurn = {turn, row, nodes: new Map()};
      previews.forEach(showDraft);
      activeLabels.push(turnActivity(turn));
    }
  }

  let previousDay = "";
  for (const turn of room?.turns || []) {
    const detached = turn.id < timeline.before;
    if (detached) content.append(element("blockquote", "retry-question", "“" + turn.messages[0].body + "”"));
    for (const m of detached ? turn.messages.slice(1) : turn.messages) {
      const date = new Date(m.created);
      if (date.toDateString() !== previousDay) {
        previousDay = date.toDateString();
        content.append(element("div", "date-line", dayLabel.format(date)));
      }
      const conclusion = turn.summary && m === turn.messages[turn.messages.length - 1];
      let node = timeline.nodes.get(m.id);
      if (!node) {
        node = messageNode(m, conclusion, false, turn);
        node.dataset.message = m.id;
        timeline.nodes.set(m.id, node);
      }
      content.append(node);
    }
    review?.turnNotices(content, turn);
    if (turn.status !== "done") appendStatus(turn);
  }
  $("#transcript").replaceChildren(content);
  const activity = activeLabels.filter(Boolean).join("，");
  if (activity !== lastActivity) $("#announcement").textContent = activity || "发言状态已更新";
  lastActivity = activity;
  lastDisplay = room?.id || "";
  stream.scrollTop = fresh || atEnd ? stream.scrollHeight : top;
}

function setDrawer(open) {
  const collapsible = narrow.matches || !$("#files").hidden;
  const active = Boolean(open && collapsible);
  document.body.classList.toggle("nav-open", active);
  $("#mobile-menu").setAttribute("aria-expanded", String(active));
  $(".scrim").hidden = !active;
  $("#sidebar").inert = collapsible && !active;
  $(".workspace").inert = active;
  if (active) $("#new-room").focus();
}

function readingPosition() {
  if (!timeline || nearEnd()) return null;
  const edge = stream.getBoundingClientRect().top;
  for (const node of stream.querySelectorAll("[data-message]")) {
    const rect = node.getBoundingClientRect();
    if (rect.bottom > edge) return {id: Number(node.dataset.message), top: rect.top};
  }
  return null;
}

function renderTimeline() {
  const {room, turns, before, previews, nodes, restore} = timeline;
  const visible = [...turns.values()].filter(t => !before || t.id >= before).sort((a, b) => a.id - b.id);
  // Keep an older retry and its result accessible until its page is loaded or
  // the next question arrives. Never render a second copy in the transcript.
  const retry = turns.get(timeline.retry);
  if (retry && retry.id < before) visible.push(retry);
  drawRoom({...room, turns: visible}, [...previews.values()]);
  if (restore) {
    const anchor = nodes.get(restore.id);
    if (anchor) stream.scrollTop += anchor.getBoundingClientRect().top - restore.top;
    if (anchor || !before) timeline.restore = null;
  }
  if (timeline.restore || stream.scrollTop < 120) loadEarlier();
}

async function loadEarlier() {
  const current = timeline;
  if (!current?.before || current.loading) return;
  current.loading = true;
  try {
    const older = await api(apiRoot + "/rooms/" + current.room.id + "?before=" + current.before);
    if (current !== timeline) return;
    // An SSE update may already contain a newer version of a retried turn.
    for (const turn of older.turns) {
      if (!current.turns.has(turn.id)) current.turns.set(turn.id, turn);
    }
    current.before = older.next_before;
    current.restore ||= readingPosition();
    current.loading = false;
    renderTimeline();
  } catch (error) {
    current.loading = false;
    if (current === timeline) showError(error.message);
  }
}

stream.addEventListener("scroll", () => {
  if (stream.scrollTop < 120) loadEarlier();
});

function receiveRoom(data, snapshot) {
  if (!online) connection(true);
  roomList = data.rooms;
  syncAgents(data.agents, data.room);
  drawHistory();
  if (!data.room) {
    review?.sync(null, snapshot, !events.legacy && !guide);
    return drawRoom(null);
  }
  if (snapshot) {
    timeline = {turns: new Map(), nodes: new Map(), backgrounds: timeline?.backgrounds || new Map(),
      before: data.room.next_before, restore: readingPosition()};
  }
  timeline.room = data.room;
  timeline.running = data.running;
  if (data.running && data.running < timeline.before) timeline.retry = data.running;
  else if (data.room.turns.some(turn => turn.id >= timeline.before)) timeline.retry = null;
  timeline.previews = new Map(data.drafts.map(m => [m.actor, m]));
  if (data.active_turn) timeline.turns.set(data.active_turn.id, data.active_turn);
  for (const turn of data.room.turns) timeline.turns.set(turn.id, turn);
  review?.sync(data.room, snapshot, !events.legacy && !guide);
  renderTimeline();
}

async function watchLegacy(session) {
  let since = "";
  while (events === session) {
    const query = new URLSearchParams({room: roomId, since});
    const data = await api(legacyRoot + "/snapshot?" + query, {signal: session.signal});
    if (events !== session || data.unchanged) continue;
    since = data.revision;
    const room = data.room;
    if (room && !room.participants) {
      const last = [...room.turns].reverse().find(t => t.participants?.length);
      const members = last?.participants || [];
      const from = last?.messages[0]?.actor;
      room.participants = members.length === 1 && from && from !== "you" && !members.includes(from)
        ? [from, ...members] : members;
    }
    receiveRoom({...data, drafts: []}, true);
  }
}

async function watch() {
  const controller = new AbortController();
  const session = {signal: controller.signal, close: () => controller.abort(), legacy: false};
  events = session;
  try {
    const health = await api(legacyRoot + "/health?include_version=1", {signal: session.signal});
    if (health.service !== "tongxi-local-v1") throw new Error("本机服务不匹配。");
    if (!("api_version" in health)) {
      session.legacy = true;
      await watchLegacy(session);
      return;
    }
    if (health.api_version !== "v1") throw new Error("本机服务版本不兼容。");
  } catch (error) {
    if (session !== events || session.signal.aborted) return;
    if (session.legacy && roomId && error.status === 404) {
      window.location.hash = "";
      return;
    }
    connection(false);
    setTimeout(() => { if (session === events) watch(); }, 1200);
    return;
  }
  if (session !== events) return;
  const source = new EventSource(roomId ? apiRoot + "/rooms/" + roomId + "/events" : apiRoot + "/events");
  events = source;
  function receive(event) {
    if (source === events) receiveRoom(JSON.parse(event.data), event.type === "snapshot");
  }
  source.addEventListener("snapshot", receive);
  source.addEventListener("turns", receive);
  source.addEventListener("rooms", event => {
    if (source !== events) return;
    roomList = JSON.parse(event.data).rooms;
    drawHistory();
  });
  source.addEventListener("delta", event => {
    if (source !== events) return;
    const data = JSON.parse(event.data);
    if (timeline?.running !== data.turn) return;
    const follow = nearEnd();
    for (const change of data.changes) {
      const previous = timeline.previews.get(change.actor);
      const body = change.reset ? change.body : (previous?.body || "") + change.body;
      timeline.previews.set(change.actor, {...change, body});
      if (liveTurn?.turn.id === data.turn) showDraft(change);
    }
    if (follow) stream.scrollTop = stream.scrollHeight;
  });
  source.addEventListener("missing", () => {
    if (source !== events) return;
    source.close();
    window.location.hash = "";
  });
  source.onerror = () => {
    if (source !== events) return;
    connection(false);
    // Native EventSource retries a dropped stream but may close after a failed connection.
    if (source.readyState === EventSource.CLOSED) {
      setTimeout(() => { if (source === events) watch(); }, 1200);
    }
  };
}

function openRoute() {
  closeSpeakerMenu();
  closeMentions();
  draft.text = input.value;
  events?.close();
  timeline = null;
  const hash = window.location.hash;
  roomId = hash.match(/^#room\/([0-9a-f]{16})$/)?.[1] || "";
  guide = hash === "#clients";
  draft = guide ? new RoomDraft() : drafts.get(roomId);
  review?.enter(roomId, draft.files);
  $("#guide").hidden = !guide;
  $("#chat").hidden = guide;
  setDrawer(false);
  lastDisplay = "";
  drawRoom(null);
  drawHistory();
  input.value = draft.text;
  online = false;
  showError("");
  updateInput();
  watch();
}

$("#new-room").addEventListener("click", () => {
  if (window.location.hash) window.location.hash = "";
  setDrawer(false);
  requestAnimationFrame(() => input.focus());
});
$("#mobile-menu").addEventListener("click", () => setDrawer(true));
$(".scrim").addEventListener("click", () => { setDrawer(false); $("#mobile-menu").focus(); });
$("#sidebar").addEventListener("click", event => { if (event.target.closest("a")) setDrawer(false); });
narrow.addEventListener("change", () => setDrawer(false));
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && document.body.classList.contains("nav-open")) {
    event.preventDefault();
    setDrawer(false); $("#mobile-menu").focus();
  }
});
$("#participants").addEventListener("change", event => {
  const box = event.target;
  selectMembers(box.checked ? [...selected, box.value] : selected.filter(id => id !== box.value));
  draft.participants = [...selected];
});
firstSpeaker.addEventListener("click", () => {
  if (speakerMenu.hidden) openSpeakerMenu();
  else closeSpeakerMenu();
});
firstSpeaker.addEventListener("keydown", event => {
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    openSpeakerMenu();
  }
});
speakerMenu.addEventListener("click", event => {
  const row = event.target.closest(".speaker-option");
  if (!row) return;
  closeSpeakerMenu();
  selectMembers([row.value, ...selected.filter(id => id !== row.value)]);
  draft.participants = [...selected];
  firstSpeaker.focus({preventScroll: true});
});
speakerMenu.addEventListener("keydown", event => {
  const row = event.target;
  let next;
  switch (event.key) {
    case "ArrowDown":
    case "ArrowUp": next = adjacentOption(row, event.key); break;
    case "Home": next = speakerMenu.firstElementChild; break;
    case "End": next = speakerMenu.lastElementChild; break;
    case "Escape":
    case "Tab":
      if (event.key === "Escape") event.preventDefault();
      closeSpeakerMenu();
      firstSpeaker.focus({preventScroll: true});
      return;
    default:
      if (event.key.length !== 1 || !event.key.trim() || event.ctrlKey || event.metaKey || event.altKey) return;
      const rows = [...speakerMenu.children], after = rows.indexOf(row) + 1;
      next = rows.slice(after).concat(rows.slice(0, after)).find(option =>
        agentName(option.value).toLowerCase().startsWith(event.key.toLowerCase()));
  }
  if (next) {
    event.preventDefault();
    next.focus();
  }
});
function dismissSpeakerMenu(event) {
  if (!speakerMenu.hidden && !firstSpeaker.parentElement.contains(event.target)) closeSpeakerMenu();
}
document.addEventListener("pointerdown", dismissSpeakerMenu);
document.addEventListener("focusin", dismissSpeakerMenu);
window.addEventListener("resize", positionMenus);
window.visualViewport?.addEventListener("resize", positionMenus);
window.visualViewport?.addEventListener("scroll", positionMenus);

// The textarea keeps focus so choosing a suggestion never dismisses the mobile keyboard.
mentionMenu.addEventListener("mousedown", event => event.preventDefault());
mentionMenu.addEventListener("pointermove", event => {
  const row = event.target.closest(".mention-option");
  if (row && event.pointerType === "mouse" && row !== mention.active) highlightMention(row);
});
mentionMenu.addEventListener("click", event => {
  const row = event.target.closest(".mention-option");
  if (row && mention) insertMention(row);
});
input.addEventListener("blur", closeMentions);
input.addEventListener("click", () => {
  if (input.selectionStart === input.value.length) updateMentions();
});
input.addEventListener("selectionchange", () => {
  if (mention && (input.selectionStart !== mention.end || input.selectionEnd !== mention.end)) closeMentions();
});
input.addEventListener("scroll", positionMenus);
input.addEventListener("input", event => {
  updateInput();
  showError("");
  if (!event.isComposing) updateMentions();
});
let compositionEnd = -Infinity;
input.addEventListener("compositionstart", closeMentions);
input.addEventListener("compositionend", () => {
  compositionEnd = performance.now();
  updateMentions();
});
input.addEventListener("keydown", event => {
  if (event.isComposing || event.keyCode === 229 ||
      (event.key === "Enter" && performance.now() - compositionEnd <= 50)) return;
  if (mention && !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey) {
    const row = mention.active;
    switch (event.key) {
      case "ArrowDown":
      case "ArrowUp":
        event.preventDefault();
        highlightMention(adjacentOption(row, event.key));
        mention.active.scrollIntoView({block: "nearest"});
        return;
      case "Enter":
      case "Tab":
        event.preventDefault();
        insertMention(row);
        return;
      case "Escape":
        event.preventDefault();
        closeMentions();
        return;
    }
  }
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    if (!event.repeat && !$("#send").disabled) $("#composer").requestSubmit();
  }
});

$("#composer").addEventListener("submit", async event => {
  event.preventDefault();
  if ($("#send").disabled) return;
  closeMentions();
  const sourceRoom = roomId, source = draft, message = input.value.trim();
  const plan = review?.prepare(!message);
  if (review && !plan) return;
  const payload = {room_id: sourceRoom, message, ...plan?.fields};
  if (!payload.note) payload.participants = [...selected];
  const pending = source.request(payload);
  source.posting = true;
  showError(""); updateInput();
  try {
    const path = events.legacy ? legacyRoot + "/turns" :
      (sourceRoom ? apiRoot + "/rooms/" + sourceRoom + "/turns" : apiRoot + "/turns");
    const turn = await post(path, {...pending.payload, request_id: pending.request_id});
    if (draft === source || roomId === turn.room_id) draft.text = input.value;
    source.sent(message);
    review?.sent(sourceRoom, turn, plan);
    if (!sourceRoom) drafts.created(source, turn.room_id, draft);
    else drafts.advance(source, sourceRoom);
    if (draft === source && !guide) {
      input.value = source.text;
      if (!sourceRoom) {
        // Until hashchange, another submit would create a second room.
        online = false;
        events.close();
        window.location.hash = "room/" + turn.room_id;
      } else stream.scrollTop = stream.scrollHeight;
    }
    // The sidebar may already be showing the new room. Rebind just the
    // composer, keeping the live stream and the loaded file catalog.
    if (roomId === turn.room_id && draft !== drafts.get(roomId)) {
      draft = drafts.get(roomId);
      input.value = draft.text;
      review?.resume(draft.files);
      if (draft.participants) selectMembers(draft.participants);
    }
  } catch (error) { if (draft === source) showError(error.message); }
  finally { source.posting = false; updateInput(); }
});

$("#transcript").addEventListener("click", async event => {
  const button = event.target.closest("button[data-turn]");
  if (!button) return;
  button.disabled = true;
  const root = events.legacy ? legacyRoot : apiRoot;
  try { await post(root + "/turns/" + button.dataset.turn + "/" + button.dataset.action, {}); }
  catch (error) { showError(error.message); button.disabled = false; }
});
$("#guide").addEventListener("click", async event => {
  const button = event.target.closest(".copy");
  if (!button) return;
  try {
    await navigator.clipboard.writeText(button.parentElement.querySelector("p").textContent);
    $("#copy-status").textContent = "邀请示例已复制";
  } catch { $("#copy-status").textContent = "选中示例文字即可复制。"; }
});
const review = typeof createRoomFiles === "function" ? createRoomFiles() : null;
window.addEventListener("hashchange", openRoute);
openRoute();
