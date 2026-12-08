"use strict";

const $ = (selector) => document.querySelector(selector);
const appName = $(".brand strong").textContent;
let choices = [], names = new Map([["you", "你"]]);
let selected = [], catalogKey = "";
const selections = new Map();
const logos = new Map([["agy", "/icons/antigravity.svg"], ["codex", "/icons/codex.png"],
                       ["claude code", "/icons/claude-code.png"]]);
const stream = $("#stream");
const input = $("#message");
const firstSpeaker = $("#first");
const speakerMenu = $("#speaker-menu");
const narrow = matchMedia("(max-width: 680px)");
const clock = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
const dayLabel = new Intl.DateTimeFormat("zh-CN", {month: "long", day: "numeric", weekday: "short"});
const drafts = new Map();
const pendingSends = new Map();
let roomId = "", guide = false, controller, online = false, posting = false;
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
  const src = logos.get(actor) || logos.get(agentName(actor).toLowerCase());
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
  label.append(element("span", "speaker-name", id ? agentName(id) : "请选择参与者"));
  return label;
}

function positionSpeakerMenu() {
  if (speakerMenu.hidden) return;
  const rect = firstSpeaker.getBoundingClientRect();
  const viewport = window.visualViewport;
  const top = viewport?.offsetTop || 0;
  const above = rect.top - top - 14;
  const below = top + (viewport?.height || window.innerHeight) - rect.bottom - 14;
  speakerMenu.style.removeProperty("--menu-space");
  const opensAbove = below < speakerMenu.offsetHeight && above > below;
  speakerMenu.classList.toggle("above", opensAbove);
  speakerMenu.style.setProperty("--menu-space", Math.max(0, opensAbove ? above : below) + "px");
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
  positionSpeakerMenu();
  (rows.find(row => row.value === focusId) || speakerMenu.querySelector('[aria-checked="true"]')).focus();
}

function closeSpeakerMenu() {
  speakerMenu.hidden = true;
  firstSpeaker.setAttribute("aria-expanded", "false");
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

    const example = element("div", "example"), heading = element("div", "example-title");
    heading.append(avatar(agent.id), element("h2", "", "在 " + agent.name + " 里"));
    const peers = choices.filter(a => a.id !== agent.id).slice(0, 2).map(a => a.name);
    const line = element("div", "example-line"), copy = element("button", "icon-button copy");
    copy.setAttribute("aria-label", "复制 " + agent.name + " 邀请示例");
    copy.append(icon("copy"));
    line.append(element("p", "", "请邀请 " + peers.join("、") + " 一起讨论这个方案，最后总结共识和分歧。"), copy);
    example.append(heading, line);
    examples.append(example);
  }
  $("#participants").replaceChildren(roster);
  $("#client-examples").replaceChildren(examples);
}

function selectMembers(ids) {
  selected = ids.filter(id => choices.some(agent => agent.id === id));
  for (const box of $("#participants").querySelectorAll("input")) box.checked = selected.includes(box.value);
  firstSpeaker.disabled = selected.length < 2;
  firstSpeaker.replaceChildren(speakerIdentity(selected[0]));
  if (selected.length) firstSpeaker.append(element("span", "speaker-suffix", "先发言"));
  if (!firstSpeaker.disabled) firstSpeaker.append(icon("down"));
  if (firstSpeaker.disabled) closeSpeakerMenu();
  else if (!speakerMenu.hidden) openSpeakerMenu(document.activeElement.value);
  updateInput();
}

function syncAgents(agents, room) {
  const key = JSON.stringify(agents);
  const changed = key !== catalogKey;
  if (changed) {
    catalogKey = key;
    names = new Map([["you", "你"], ...agents.map(a => [a.id, a.name])]);
    choices = agents.filter(a => a.available);
    drawChoices();
  }
  let ids = selections.get(roomId);
  if (!ids) {
    const turn = room?.turns.slice().reverse().find(t => t.actors.length);
    ids = turn ? [...new Set(turn.actors)] : choices.map(a => a.id);
    const sender = turn?.messages[0]?.actor;
    if (turn?.actors.length === 1 && sender !== "you" && !ids.includes(sender)) ids.unshift(sender);
  }
  if (changed || JSON.stringify(ids) !== JSON.stringify(selected)) selectMembers(ids);
}

async function api(path, options = {}) {
  const response = await fetch(path, {cache: "no-store", ...options});
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || "本机服务暂时无法处理请求。");
    error.status = response.status;
    throw error;
  }
  return data;
}

function post(path, data) {
  return api(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)});
}

function updateInput() {
  $("#send").disabled = posting || !online || !selected.length || !input.value.trim();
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

function messageNode(message, conclusion) {
  const article = element("article", "message");
  article.dataset.actor = message.actor;
  const column = element("div");
  const header = element("header", "message-head");
  const timestamp = new Date(message.created);
  const when = element("time", "", clock.format(timestamp));
  when.dateTime = timestamp.toISOString();
  header.append(element("strong", "", agentName(message.actor)), when);
  if (conclusion) header.append(element("span", "conclusion", "讨论总结"));
  column.append(header, markdown(message.body));
  article.append(avatar(message.actor), column);
  return article;
}

function turnStatus(turn) {
  const active = ["queued", "running"].includes(turn.status);
  const actor = agentName(turn.actors[turn.step]);
  const label = {queued: "等待 " + actor + " 发言", running: actor + " 正在思考…",
                 stopped: "本轮已停止", failed: turn.error};
  const row = element("div", "turn-status " + turn.status);
  if (active) row.append(element("i", "activity-dot"));
  const progress = active && turn.actors.length > 1 ? " · " + (turn.step + 1) + "/" + turn.actors.length : "";
  row.append(element("span", "", label[turn.status] + progress));
  const action = active ? "stop" : "retry";
  const button = element("button", "turn-action");
  button.type = "button";
  button.dataset.action = action;
  button.dataset.turn = turn.id;
  button.append(icon(active ? "stop" : "retry"), active ? "停止" : "从这里继续");
  row.append(button);
  return row;
}

function drawRoom(room) {
  const fresh = room?.id !== lastDisplay;
  const atEnd = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 95;
  const top = stream.scrollTop;
  const content = document.createDocumentFragment();
  const activeLabels = [];
  $("#intro").hidden = Boolean(room);
  $(".workspace").dataset.empty = String(!room);
  $("#location").textContent = guide ? "客户端" : (room?.title || "讨论室");
  document.title = (room?.title || (guide ? "客户端" : "多 Agent 讨论室")) + " · " + appName;
  input.placeholder = room ? "继续讨论，或补充你的想法…" : "输入你想讨论的问题…";
  if (room?.workspace) {
    const project = element("p", "project-line");
    project.append(icon("folder"), room.workspace);
    content.append(project);
  }
  let previousDay = "";
  for (const turn of room?.turns || []) {
    for (const m of turn.messages) {
      const date = new Date(m.created);
      if (date.toDateString() !== previousDay) {
        previousDay = date.toDateString();
        content.append(element("div", "date-line", dayLabel.format(date)));
      }
      const conclusion = turn.actors.length > 1 && turn.status === "done" && m === turn.messages[turn.messages.length - 1];
      content.append(messageNode(m, conclusion));
    }
    if (turn.status !== "done") {
      content.append(turnStatus(turn));
      activeLabels.push(turn.status === "running" ? agentName(turn.actors[turn.step]) + " 正在发言" : "");
    }
  }
  $("#transcript").replaceChildren(content);
  const activity = activeLabels.filter(Boolean).join("，");
  if (activity !== lastActivity) $("#announcement").textContent = activity || "发言状态已更新";
  lastActivity = activity;
  lastDisplay = room?.id || "";
  stream.scrollTop = fresh || atEnd ? stream.scrollHeight : top;
}

function setDrawer(open) {
  const active = Boolean(open && narrow.matches);
  document.body.classList.toggle("nav-open", active);
  $("#mobile-menu").setAttribute("aria-expanded", String(active));
  $(".scrim").hidden = !active;
  $("#sidebar").inert = narrow.matches && !active;
  $(".workspace").inert = active;
  if (active) $("#new-room").focus();
}

async function watch(signal) {
  let revision = "";
  while (!signal.aborted) {
    const query = new URLSearchParams({room: roomId, since: revision});
    try {
      const data = await api("/api/snapshot?" + query, {signal});
      if (signal.aborted) break;
      if (!online) connection(true);
      if (!data.unchanged) {
        roomList = data.rooms;
        syncAgents(data.agents, data.room);
        drawHistory();
        drawRoom(data.room);
      }
      revision = data.revision;
    } catch (error) {
      if (signal.aborted) break;
      if (error.status === 404 && roomId) {
        window.location.hash = "";
        break;
      }
      connection(false);
      await new Promise(resolve => setTimeout(resolve, 1100));
    }
  }
}

function openRoute() {
  closeSpeakerMenu();
  drafts.set(roomId, input.value);
  controller?.abort();
  controller = new AbortController();
  const hash = window.location.hash;
  roomId = hash.match(/^#room\/([0-9a-f]{16})$/)?.[1] || "";
  guide = hash === "#clients";
  $("#guide").hidden = !guide;
  $("#chat").hidden = guide;
  setDrawer(false);
  lastDisplay = "";
  drawRoom(null);
  drawHistory();
  input.value = drafts.get(roomId) || "";
  online = false;
  showError("");
  updateInput();
  watch(controller.signal);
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
    setDrawer(false); $("#mobile-menu").focus();
  }
});
$("#participants").addEventListener("change", event => {
  const box = event.target;
  selectMembers(box.checked ? [...selected, box.value] : selected.filter(id => id !== box.value));
  selections.set(roomId, [...selected]);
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
  selections.set(roomId, [...selected]);
  firstSpeaker.focus({preventScroll: true});
});
speakerMenu.addEventListener("keydown", event => {
  const row = event.target;
  let next;
  switch (event.key) {
    case "ArrowDown": next = row.nextElementSibling || speakerMenu.firstElementChild; break;
    case "ArrowUp": next = row.previousElementSibling || speakerMenu.lastElementChild; break;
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
window.addEventListener("resize", positionSpeakerMenu);
window.visualViewport?.addEventListener("resize", positionSpeakerMenu);
input.addEventListener("input", () => { updateInput(); showError(""); });
let compositionEnd = -Infinity;
input.addEventListener("compositionend", () => { compositionEnd = performance.now(); });
input.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229 &&
      performance.now() - compositionEnd > 50) {
    event.preventDefault();
    if (!$("#send").disabled) $("#composer").requestSubmit();
  }
});

$("#composer").addEventListener("submit", async event => {
  event.preventDefault();
  if ($("#send").disabled) return;
  const sourceRoom = roomId, message = input.value.trim();
  let pending = pendingSends.get(sourceRoom);
  if (!pending || pending.message !== message || JSON.stringify(pending.participants) !== JSON.stringify(selected)) {
    pending = {room_id: sourceRoom, message, participants: [...selected], request_id: crypto.randomUUID()};
    pendingSends.set(sourceRoom, pending);
  }
  posting = true;
  showError(""); updateInput();
  try {
    const turn = await post("/api/turns", pending);
    pendingSends.delete(sourceRoom);
    if (JSON.stringify(selections.get(sourceRoom)) === JSON.stringify(pending.participants)) selections.delete(sourceRoom);
    if (roomId === sourceRoom && !guide) {
      if (input.value.trim() === message) input.value = "";
      if (!sourceRoom) window.location.hash = "room/" + turn.room_id;
      else stream.scrollTop = stream.scrollHeight;
    } else if (drafts.get(sourceRoom)?.trim() === message) drafts.delete(sourceRoom);
  } catch (error) { showError(error.message); }
  finally { posting = false; updateInput(); }
});

$("#transcript").addEventListener("click", async event => {
  const button = event.target.closest("button[data-turn]");
  if (!button) return;
  button.disabled = true;
  try { await post("/api/turns/" + button.dataset.turn + "/" + button.dataset.action, {}); }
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
window.addEventListener("hashchange", openRoute);
openRoute();
