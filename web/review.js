"use strict";

function fileReferences(turn, message, catalog) {
  const opening = message === turn.messages[0];
  const ids = message.input_file_ids ?? (opening && !message.files ? turn.messages[1]?.input_file_ids : null);
  // An explicit [] is a real input selection. Only pre-versioning replies
  // without any selection metadata may fall back to earlier attachments.
  const inputs = ids != null ? ids.map(id => catalog.get(id)).filter(Boolean) :
    turn.messages.filter(m => m.id < message.id).flatMap(m => m.files || []);
  const refs = new Map();
  for (const input of inputs) refs.set(input.path, {input});
  for (const file of message.files || []) {
    const ref = refs.get(file.path) || {};
    if (opening) ref.input = file;
    else {
      ref.output = file;
      // The input may belong to an older page still loading in the catalog.
      if (ids?.includes(file.parent_id) && !catalog.has(file.parent_id)) ref.pendingInput = true;
    }
    refs.set(file.path, ref);
  }
  return refs;
}

function citedFile(refs, path, version, line) {
  const direct = refs.get(path);
  const scoped = path.startsWith("in/") ? refs.get(path.slice(3))?.input :
    path.startsWith("out/") ? refs.get(path.slice(4))?.output : null;
  // A literal subdirectory and a workspace alias can name different files.
  // Don't silently choose one. An extra in/ or out/ makes the scope explicit.
  if (direct && scoped) return;
  if (version != null) return [scoped, direct?.input, direct?.output].find(f => f?.version === Number(version));
  if (scoped) return scoped;
  if (!direct || (!line && !path.includes("."))) return;
  if (line && direct.pendingInput) return;
  return line ? direct.input || direct.output : direct.output || direct.input;
}

// An explicit revision may appear on either side of the line range.
function citationSuffix(text) {
  let length = 0;
  function take(pattern) {
    const match = pattern.exec(text.slice(length));
    if (match) length += match[0].length;
    return match;
  }
  function revision() {
    const short = take(/^\s+v(\d+)/);
    if (short) return {version: short[1]};
    const tagged = take(/^\s*（v(\d+)(?:[，,]\s*id\s*(\d+))?）/);
    if (tagged) return {version: tagged[1], id: tagged[2]};
    const manifest = take(/^\s*（id\s*(\d+)[，,]\s*version\s*(\d+)）/);
    if (manifest) return {id: manifest[1], version: manifest[2]};
  }
  const before = revision();
  const lines = take(/^(?:[:：]|#L|\s*第\s*)(\d+)(?:(?:-L?|–)(\d+))?(?:\s*行)?/);
  const after = lines && revision();
  if ((before && after) || /^(?:\]\(|[\w/\\?#@%=&+-]|\.\w)/.test(text.slice(length))) return;
  let range = null;
  if (lines) {
    const start = Number(lines[1]), end = Number(lines[2] ?? lines[1]);
    if (start < 1 || end < start || !Number.isSafeInteger(end)) return;
    range = [start, end];
  }
  return {length, range, ...(before || after)};
}

// File metadata identifies the original publication, not later reuses.
// Keep the exact occurrence for navigation without mutating that metadata.
function fileOccurrence(turn, message, file) {
  const source = turn.messages.find(m => m.id <= message.id && m.files?.some(f => f.id === file.id));
  const origin = {id: file.id, turn_id: turn.id, message_id: source?.id ?? turn.messages[0].id};
  // Several agents may receive the same version with different access.
  if (message.id > origin.message_id && message.input_file_ids?.includes(file.id)) origin.reader_id = message.id;
  return origin;
}

function nextDelivery(turn, origin) {
  return turn?.messages.find(m => m.id > origin.message_id &&
    (origin.reader_id == null || origin.reader_id === m.id) &&
    (m.input_file_ids?.includes(origin.id) || (turn.steps && m.input_file_ids == null)));
}

function inputStatus(notice, path) {
  if (!notice) return "";
  const {denied, mode, partial = []} = notice;
  const reason = denied === "read_file" ? "文件读取受限" : denied === "command" ? "命令执行受限" :
    denied ? "工具调用受限" : "";
  if (path !== undefined) {
    const excerpt = partial.find(item => item.path === path);
    if (excerpt) return excerpt.chars ? "仅收到节选" : "未收到正文";
    return mode === "text" ? "已收到全文" : reason;
  }
  const scope = partial.length ? partial.length + " 个文件仅提供节选" : mode === "text" ? "已提供完整文本" : "";
  return [reason, scope].filter(Boolean).join(" · ");
}

function revisionBase(file, catalog, paths) {
  // Older parallel reports may point to the previous summary instead of the
  // reviewer's own report. Keep real same-path pins, even across skipped versions.
  const parent = catalog.get(file.parent_id);
  if (file.parent_id && (!parent || parent.path === file.path)) return parent;
  return paths.get(file.path)?.find(v => v.version === file.version - 1);
}

// Published revisions are immutable. Uploads and unsaved edits stay in this tab,
// scoped to their room, until the user shares them or saves a new version.
function createRoomFiles() {
  const pane = $("#files"), toggle = $("#toggle"), viewer = $("#files .viewer");
  const contents = $("#contents"), editor = $("#editor"), upload = $("#upload");
  const compact = matchMedia("(max-width: 840px)");
  const bodies = new Map();
  const maxBytes = 1024 * 1024;
  let room, current, parent, mode, pin, timer, renderId = 0, focusOrigin, scrollPreview, occurrence;
  const displayed = () => mode === "base" ? parent : current;
  const turnById = id => timeline?.turns.get(id) || room.history.get(id);
  function originOf(file) {
    if (!occurrence) return file;
    if (occurrence.id === file.id) return occurrence;
    // The original side of a diff may itself be a reused input.
    const turn = turnById(occurrence.turn_id);
    const reply = turn?.messages.find(m => m.id === occurrence.message_id);
    return reply?.input_file_ids?.includes(file.id) ? fileOccurrence(turn, reply, file) : file;
  }
  const key = file => file.room_id + "/" + file.id;
  const version = file => file.local ? "待发送" : "v" + file.version;
  const label = file => file.path + " · " + version(file);
  const newer = (a, b) => a.turn_id - b.turn_id || a.message_id - b.message_id;
  const kind = path => /\.(py|js|ts|tsx|mjs|vue|java|rs|css|html|jsx|go|php|c|h|cpp|rb|json|sql|sh|kt|swift|yml|yaml)$/i.test(path) ? "code" : "doc";
  function button(title, click, cls, text) {
    const node = element("button", cls, text);
    node.type = "button";
    node.title = title;
    node.setAttribute("aria-label", title);
    node.onclick = click;
    return node;
  }
  function notify(message) {
    clearTimeout(timer);
    $("#notify").textContent = message;
    timer = setTimeout(() => { $("#notify").textContent = ""; }, 3200);
  }
  function enter(id, selection) {
    room = {id, selection, syncedTurn: 0, syncedIds: [], receipts: new Map(),
            catalog: new Map(), paths: new Map(), counts: new Map(), history: new Map(),
            enabled: false, manual: false, dismissed: false};
    current = parent = focusOrigin = occurrence = null;
    toggle.hidden = $("#attach").hidden = true;
    $("#notify").textContent = "";
    display(false);
    drawRefs();
    showList();
  }
  function resume(selection) {
    room.selection = selection;
    drawRefs();
    if (current?.local) current = null;
    if (!pane.hidden && current && mode === "edit") openFile(current, {view: "edit", origin: occurrence});
    else refresh();
  }
  function display(open) {
    const follow = nearEnd();
    pane.hidden = !open;
    $(".app").classList.toggle("reviewing", open);
    $(".review-brand").hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    $("#chat").inert = open && compact.matches;
    setDrawer(false);
    if (!open) {
      renderId++;
      contents.replaceChildren();
      scrollPreview = null;
      editor.value = "";
    }
    if (follow) stream.scrollTop = stream.scrollHeight;
    updateInput();
  }
  function close(restore = true) {
    room.dismissed = true;
    display(false);
    if (restore) (focusOrigin?.isConnected && focusOrigin !== document.body ? focusOrigin : toggle).focus({preventScroll: true});
  }
  function remember(item) {
    if (item.room_id !== room.id || room.catalog.has(item.id)) return false;
    room.catalog.set(item.id, item);
    const versions = room.paths.get(item.path) || [];
    versions.push(item);
    versions.sort((a, b) => a.version - b.version);
    room.paths.set(item.path, versions);
    return true;
  }
  function latest(path, state = room) {
    return state.paths.get(path)?.reduce((best, item) => newer(item, best) > 0 ? item : best);
  }
  function heads() {
    const files = new Map();
    for (const path of room.paths.keys()) files.set(path, latest(path));
    for (const item of room.selection.staged.values()) if (item.local) files.set(item.path, item);
    return [...files.values()].sort((a, b) => (room.paths.get(a.path)?.[0].id ?? Infinity) -
                                             (room.paths.get(b.path)?.[0].id ?? Infinity));
  }
  function baseOf(file) {
    return revisionBase(file, room.catalog, room.paths);
  }
  async function content(file) {
    if (file.local) return file.content;
    const id = key(file);
    if (!bodies.has(id)) {
      const query = api(apiRoot + "/rooms/" + file.room_id + "/files/" + file.id)
        .then(data => data.content).catch(error => { bodies.delete(id); throw error; });
      bodies.set(id, query);
      if (bodies.size > 12) bodies.delete(bodies.keys().next().value);
    }
    return bodies.get(id);
  }
  function refresh() {
    const files = heads();
    if (!files.length) {
      current = null;
      showList();
      if (!pane.hidden) openFile(null);
      return;
    }
    const best = files.find(f => f.local) || files.filter(f => baseOf(f)).sort(newer).at(-1) || files[0];
    if (!room.manual || !current) {
      const changed = best !== current || parent !== baseOf(best);
      if (!room.dismissed && (!compact.matches || !pane.hidden) && (changed || pane.hidden)) {
        openFile(best, {manual: false});
        return;
      }
    }
    showList();
    if (!pane.hidden && current && mode !== "edit") {
      if (baseOf(current) !== parent) openFile(current, {view: mode, range: pin, manual: room.manual, origin: occurrence});
      else { showHeader(); showFooter(); }
    }
  }
  async function loadCatalog(state) {
    let before = "", changed = false;
    try {
      do {
        const page = await api(apiRoot + "/rooms/" + state.id + "/files?limit=100" + before);
        if (state !== room) return;
        for (const item of page.files) changed = remember(item) || changed;
        before = page.next_before ? "&before=" + page.next_before : "";
      } while (before);
      refresh();
      if (changed) drawRefs();
      if (changed && timeline?.room?.id === room.id) {
        timeline.nodes.clear();
        renderTimeline();
      }
    } catch (error) {
      if (room === state) { refresh(); notify(error.message); }
    }
  }
  function sync(data, snapshot, enabled) {
    room.enabled = enabled;
    toggle.hidden = $("#attach").hidden = !enabled;
    if (!enabled) return;
    let changed = false;
    for (const turn of data?.turns || []) {
      room.syncedTurn = Math.max(room.syncedTurn, turn.id);
      const first = turn.messages[0];
      if (turn.messages[1]?.input_file_ids?.length && !first.files && !snapshot) timeline.nodes.delete(first.id);
      for (const m of turn.messages) {
        for (const file of m.files || []) changed = remember(file) || changed;
      }
    }
    // Every event, including an older turn's retry, carries the room's current
    // selection. Retire only the POSTs that this stream has caught up with.
    const {receipts, syncedIds} = room, ids = data?.input_file_ids || [];
    const pending = receipts.size;
    for (const id of receipts.keys()) if (id <= room.syncedTurn) receipts.delete(id);
    room.syncedIds = ids;
    if (changed || pending !== receipts.size || ids.length !== syncedIds.length ||
        ids.some((id, i) => syncedIds[i] !== id)) drawRefs();
    if (snapshot && data) loadCatalog(room);
    else if (changed || (snapshot && !data)) refresh();
    else if (!pane.hidden && current && mode !== "edit") showFooter();
  }

  function excerptSource(file) {
    const source = file.local ? room.catalog.get(file.parent_id) : file;
    if (!source) return null;
    const author = turnById(source.turn_id)?.messages.find(m => m.id === source.message_id);
    if (!source.based_on_excerpts && !author?.input_notice?.partial?.length) return null;
    return !file.local || serializeFile(room.selection.attachment(file)).id === source.id ? source : null;
  }
  function fileRef(file, arrow = true, origin = null) {
    const pill = button("查看 " + label(file), () => openFile(file, {origin}), "ref");
    const warning = excerptSource(file) ? " · 基于节选" : "";
    if (warning) pill.setAttribute("aria-label", pill.title + warning);
    pill.append(icon(kind(file.path)), element("span", "", file.path), element("small", "", version(file) + warning));
    if (arrow) pill.append(icon("out"));
    return pill;
  }
  function inputNotice(turn, entry, message) {
    const {partial = []} = entry;
    const heading = message ? "" : "第 " + entry.step + " 步 · " + agentName(entry.from) + " · ";
    const summary = heading + inputStatus(entry);
    if (!partial.length) return element("div", "input-notice", summary);
    const notice = element("details", "input-notice");
    notice.open = partial.length === 1;
    notice.append(element("summary", "", summary));
    const list = element("ul");
    const files = (message || entry).input_file_ids?.map(id => room.catalog.get(id)) || [];
    for (const {path, chars, total_chars} of partial) {
      const row = element("li"), file = files.find(f => f?.path === path);
      // Never use a report or a later revision as the source for an excerpt.
      if (file) {
        const origin = message ? fileOccurrence(turn, message, file) :
          {id: file.id, turn_id: turn.id, notice_step: entry.step};
        row.append(button("查看完整原文 " + label(file), () => openFile(file, {view: "full", origin}),
                          "anchor", label(file) + " 全文"));
      } else row.append(element("span", "", path));
      const range = chars ? "前 " + chars.toLocaleString("zh-CN") + " 个字符" : "未提供正文";
      row.append(element("span", "", range + "，共 " + total_chars.toLocaleString("zh-CN") + " 个字符"));
      list.append(row);
    }
    notice.append(list);
    return notice;
  }
  function turnNotices(column, turn) {
    if (!turn.input_notices?.length) return;
    const row = element("div", "turn-notices");
    for (const entry of turn.input_notices) row.append(inputNotice(turn, entry));
    column.append(row);
  }
  function decorate(column, message, turn) {
    if (!room.enabled) return;
    if (message.files?.length) {
      const row = element("div", "refs");
      for (const file of message.files) {
        row.append(fileRef(room.catalog.get(file.id) || file, true, fileOccurrence(turn, message, file)));
      }
      column.append(row);
    }
    const refs = fileReferences(turn, message, room.catalog);
    if (message.input_notice) {
      column.querySelector(".message-body").before(inputNotice(turn, message.input_notice, message));
    }
    if (!refs.size) return;
    const paths = [...refs.keys()].filter(p => message.body.includes(p)).sort((a, b) => b.length - a.length);
    if (!paths.length) return;
    const escaped = paths.map(path => path.replace(/[.*+?^$()|[\]\\]/g, "\\$&"));
    // Leave Markdown links and URL tokens alone, including local file URLs.
    const skip = String.raw`\[[^\[\]\n]*\]\([^\n)]*\)|//[^\s<>"，。；）]+`;
    const name = String.raw`(?<![\w/\\.:@?#%=&+-])((?:in/|out/)?(?:${escaped.join("|")}))(?![\w/\\-]|\.\w)`;
    const pattern = new RegExp(skip + "|" + name, "g");
    const walker = document.createTreeWalker(column.querySelector(".message-body"), NodeFilter.SHOW_TEXT);
    const texts = [];
    while (walker.nextNode()) if (!walker.currentNode.parentElement.closest("pre,a")) texts.push(walker.currentNode);
    for (const node of texts) {
      const parent = node.parentElement;
      // Markdown may split a citation at the filename, revision or line number.
      // Read the adjacent text for context but only replace this node's text.
      const following = ["code", "strong"].includes(parent.localName) && parent.nextSibling?.nodeValue;
      const text = node.data + (following || "");
      let offset = 0;
      const fragment = document.createDocumentFragment();
      for (const hit of node.data.matchAll(pattern)) {
        const path = hit[1];
        if (!path || hit.index < offset) continue;
        const end = hit.index + path.length;
        const suffix = citationSuffix(text.slice(end));
        if (!suffix) continue;
        const {version, id, range} = suffix, line = range?.[0];
        const file = citedFile(refs, path, version, line);
        if (!file || (id != null && file.id !== Number(id))) continue;
        const next = Math.min(end + suffix.length, node.data.length);
        const title = "查看 " + label(file) + (line ? " 第 " + line + " 行" : "");
        const origin = fileOccurrence(turn, message, file);
        const link = button(title, () => openFile(file, {view: line ? "full" : null, range, origin}),
                            "anchor", node.data.slice(hit.index, next));
        fragment.append(node.data.slice(offset, hit.index), link);
        offset = next;
      }
      if (offset) { fragment.append(node.data.slice(offset)); node.replaceWith(fragment); }
    }
  }

  function showList() {
    const files = heads();
    $("#total").textContent = files.length || "";
    const list = $("#listing"), top = list.scrollTop;
    const rows = files.map(file => {
      const node = button("查看 " + label(file), () => openFile(file), "file");
      node.setAttribute("aria-pressed", String(current?.path === file.path));
      node.append(icon(kind(file.path)), element("span", "path", file.path),
                  element("span", "owner", file.local ? "待发送" : agentName(file.actor)));
      const counts = room.counts.get(file);
      if (counts) {
        const count = element("span", "count");
        count.append(element("span", "add", "+" + counts.added), element("span", "del", "−" + counts.deleted));
        node.append(count);
      } else if (file.version > 1) node.append(element("span", "rev", version(file)));
      return node;
    });
    list.replaceChildren(...rows);
    list.scrollTop = top;
    $("#file-empty").hidden = files.length > 0;
    viewer.hidden = !current;
  }
  function showHeader() {
    const shown = displayed();
    $("#filepath").textContent = $("#filepath").title = shown.path;
    const group = $("#version"), versions = [...(room.paths.get(shown.path) || [])];
    const pendingFile = room.selection.staged.get(shown.path);
    if (pendingFile?.local) versions.push(pendingFile);
    const index = versions.findIndex(v => v.id === shown.id);
    function arrow(delta) {
      const file = versions[index + delta];
      const b = button(delta < 0 ? "上一版" : "下一版", () => openFile(file, {view: mode === "base" ? "full" : null}));
      const mark = icon("next");
      if (delta < 0) mark.classList.add("prev");
      b.append(mark);
      b.disabled = !file;
      return b;
    }
    const caption = mode === "diff" ? version(parent) + " → " + version(current) : version(shown);
    group.replaceChildren(element("span", "", caption));
    if (versions.length > 1 && mode !== "edit") { group.prepend(arrow(-1)); group.append(arrow(1)); }
    const tabs = $("#tabs");
    tabs.replaceChildren();
    const editing = mode === "edit";
    if (editing) tabs.append(element("span", "editing", current.local ? "编辑待发送文件" : "编辑房间副本"));
    else {
      const modes = parent ? [["diff", "差异"], ["base", "原文"], ["full", "修改后"]] : [["full", "预览"]];
      for (const [view, name] of modes) {
        const b = button(name, () => {
          openFile(current, {view, origin: occurrence});
          tabs.querySelector('[aria-pressed="true"]')?.focus({preventScroll: true});
        }, "", name);
        b.setAttribute("aria-pressed", String(mode === view));
        tabs.append(b);
      }
    }
    for (const id of ["edit","download","cite","contents"]) $("#" + id).hidden = editing;
    editor.hidden = !editing;
    updateCite();
  }

  function showFooter(extra = "") {
    const file = displayed(), footer = $("#foot"), info = element("span", "info");
    footer.replaceChildren(info);
    if (!file) return;
    const source = excerptSource(file);
    if (file.local) {
      info.append(icon("clip"), "待发送", " · " + file.size.toLocaleString("zh-CN") + " 字节");
      if (source) info.append(element("span", "receipt", agentName(source.actor) + " 基于节选发布"));
      return;
    }
    info.append(avatar(file.actor), source ?
      element("span", "receipt", agentName(file.actor) + " 基于节选发布") : agentName(file.actor) + " 发布");
    const origin = originOf(file);
    const turn = turnById(origin.turn_id);
    if (origin.notice_step) {
      const entry = turn?.input_notices?.find(item => item.step === origin.notice_step && item.input_file_ids?.includes(file.id));
      if (entry) info.append(icon("next"), avatar(entry.from),
        element("span", "receipt", agentName(entry.from) + " " + inputStatus(entry, file.path)));
      return;
    }
    const next = nextDelivery(turn, origin);
    const status = inputStatus(next?.input_notice, file.path);
    if (extra && !status) info.append(" · " + extra);
    else if (next) {
      info.append(icon("next"), avatar(next.actor),
                  element("span", status ? "receipt" : "", agentName(next.actor) + " " + (status || "已接收")));
      if (next.files?.length) {
        const target = next.files[0];
        const follow = button("查看下一份交付", () =>
          openFile(target, {origin: fileOccurrence(turn, next, target)}), "follow", "下一份");
        follow.append(icon("next"));
        footer.append(follow);
      }
    } else if (turn?.steps && turn.status === "done") {
      info.append(icon("check"), "交接完成");
      const source = turn.messages[0].files?.[0];
      if (source && source.id !== file.id) {
        footer.append(button("回到原稿", () =>
          openFile(source, {origin: fileOccurrence(turn, turn.messages[0], source)}), "follow", "回到原稿"));
      }
    }
  }
  function updateCite() {
    const text = pin ? "引用第 " + pin[0] + (pin[1] > pin[0] ? "–" + pin[1] : "") + " 行" : "引用";
    $("#cite").title = text;
    $("#cite").setAttribute("aria-label", text);
    $("#cite").replaceChildren(icon("quote"), text);
  }
  async function openFile(file, {view, range, manual = true, origin = null} = {}) {
    const token = ++renderId;
    room.manual = manual;
    room.dismissed = false;
    if (pane.hidden) {
      focusOrigin = document.activeElement;
      display(true);
      if (compact.matches) $("#files h2").focus();
    }
    current = file && (room.catalog.get(file.id) || file);
    occurrence = origin;
    parent = current && baseOf(current);
    showList();
    if (!current) return;
    pin = range || null;
    $("#cite").disabled = Boolean(pin); // Wait for this revision's actual line count.
    const unchanged = current.local && current.content === current.parentContent;
    mode = view || (room.selection.edits.has(current.id) ? "edit" : parent && !unchanged ? "diff" : "full");
    if (!parent && (mode === "base" || mode === "diff")) mode = "full";
    showHeader();
    showFooter();
    scrollPreview = null;
    contents.replaceChildren();
    contents.scrollTop = contents.scrollLeft = 0;
    contents.setAttribute("aria-busy", "true");
    editor.value = "";
    editor.disabled = true;
    try {
      const target = displayed();
      const [text, base] = await Promise.all([content(target), mode === "diff" ? content(parent) : null]);
      if (token !== renderId) return;
      if (mode === "edit") return startEditing(current, text);
      renderPreview(text, base);
      $("#cite").disabled = false;
      // A reused report has separate publication and handoff histories.
      for (const turnId of new Set([originOf(target).turn_id, target.turn_id])) {
        if (!turnId || turnById(turnId)) continue;
        const turn = await api(apiRoot + "/turns/" + turnId).catch(() => null);
        if (token !== renderId) return;
        if (turn?.room_id !== room.id) continue;
        room.history.set(turn.id, turn);
        showFooter();
      }
    } catch (error) {
      if (token !== renderId) return;
      const retry = button("重新加载文件", () => openFile(file, {view, range, manual, origin}), "load-again", "重新加载");
      contents.hidden = false;
      editor.hidden = true;
      contents.replaceChildren(element("p", "file-error", error.message), retry);
    } finally {
      if (token === renderId) contents.removeAttribute("aria-busy");
    }
  }

  function addCode(cell, text) {
    if (text.length > 1200 || !/\.(py|js|mjs|tsx?|jsx|java|rs|go|cpp|c|kt|swift)$/i.test(current.path)) {
      cell.textContent = text || " ";
      return;
    }
    const tokens = /("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\b(?:def|return|import|from|assert|for|in|if|else|elif|const|var|let|class|function|while|try|except|catch|export|async|await|new|raise|throw|true|false|null|True|False|None)\b)/g;
    const parts = (text || " ").split(tokens);
    parts.forEach((part, i) => {
      if (part) cell.append(i % 2 ? element("span", /^["']/.test(part) ? "lit" : "kw", part) : part);
    });
  }
  function renderPreview(text, base) {
    if (mode !== "diff" && !pin && /\.md$/i.test(displayed().path) && text.length < 80000) {
      const article = markdown(text);
      article.classList.add("document");
      contents.append(article);
      return;
    }
    const rows = fileDiff(base, text), diff = mode === "diff";
    if (diff) {
      const {added, deleted, approximate} = rows;
      room.counts.set(current, {added, deleted});
      showList();
      if (approximate) showFooter("大段改动按区块显示");
      else if (!added && !deleted) showFooter(text === base ? "内容相同" : "仅换行符不同");
    }
    if (pin && pin[1] > rows.length) {
      notify("此版本共 " + rows.length + " 行");
      pin = null;
      updateCite();
    }
    if (!rows.length) {
      contents.append(element("p", "empty-file", "空文件"));
      return;
    }
    const source = element("div", "source" + (diff ? " comparison" : ""));
    source.style.setProperty("--digits", String(rows.length).length + "ch");
    contents.append(source);
    const height = 26, virtual = rows.length > 500;
    let lastStart = -1, lastEnd = -1;
    function draw() {
      const start = virtual ? Math.max(0, Math.floor(contents.scrollTop / height) - 30) : 0;
      const end = virtual ? Math.min(rows.length, start + 60 + Math.ceil(contents.clientHeight / height)) : rows.length;
      if (start === lastStart && end === lastEnd) return;
      lastStart = start; lastEnd = end;
      source.style.paddingTop = (start * height) + "px";
      source.style.paddingBottom = ((rows.length - end) * height) + "px";
      const chunk = document.createDocumentFragment();
      for (let i = start; i < end; i++) {
        const row = rows.row(i), line = element("div", "line " + row.kind);
        const number = (n, isBase) => {
          if (!n) return element("span", "num");
          const b = button((isBase ? "原文" : "") + "第 " + n + " 行", event => {
            if (isBase) openFile(parent, {view: "full", range: [n, n], origin: originOf(parent)});
            else if (diff || mode === "base") openFile(displayed(), {view: "full", range: [n, n], origin: occurrence});
            else {
              const other = event.shiftKey && pin ? pin[0] : n;
              pin = [Math.min(n, other), Math.max(n, other)];
              for (const item of source.children) {
                const at = Number(item.dataset.line);
                item.classList.toggle("pin", at >= pin[0] && at <= pin[1]);
              }
              updateCite();
            }
          }, "num", n);
          b.tabIndex = -1;
          return b;
        };
        if (diff) line.append(number(row.old, true));
        line.append(number(row.next, false), element("span", "sign", row.kind === "add" ? "+" : row.kind === "del" ? "−" : ""));
        line.dataset.line = row.next;
        const cell = element("span", "value");
        if (row.kind) cell.textContent = row.text || " ";
        else addCode(cell, row.text);
        if (diff && row.missing) cell.append(element("span", "end-note", "末尾无换行"));
        if (pin && row.next >= pin[0] && row.next <= pin[1]) line.classList.add("pin");
        line.append(cell);
        chunk.append(line);
      }
      source.replaceChildren(chunk);
    }
    scrollPreview = draw;
    draw();
    if (pin) {
      contents.scrollTop = Math.max(0, (pin[0] - 1) * height - contents.clientHeight / 3);
      draw();
    }
  }
  contents.addEventListener("scroll", () => scrollPreview?.());
  new ResizeObserver(() => scrollPreview?.()).observe(contents);

  function valid(files, report = notify) {
    if (files.some(file => file.size > maxBytes)) {
      report("单个文件不能超过 1 MiB");
      return false;
    }
    if (files.length > 64 || files.reduce((total, file) => total + file.size, 0) > 8 * maxBytes) {
      report("每次最多添加 64 个文件，合计 8 MiB。");
      return false;
    }
    return true;
  }
  function prepare(sharing) {
    const plan = room.selection.prepare(sharing);
    return valid(plan.items) ? {...plan, selection: room.selection} : null;
  }
  function published(turn, saved, append) {
    for (const file of saved) remember(file);
    if (turn.id > room.syncedTurn) room.receipts.set(turn.id, {saved, append});
  }
  function inheritedIds() {
    const {syncedIds, receipts, catalog} = room;
    if (!receipts.size) return syncedIds;
    // Saves and shares can finish in either order. Replay them by turn, keeping
    // unknown IDs distinct until the catalog supplies their paths.
    const ids = new Map(syncedIds.map(id => [catalog.get(id)?.path ?? id, id]));
    for (const id of [...receipts.keys()].sort((a, b) => a - b)) {
      const {saved, append} = receipts.get(id);
      if (!append) ids.clear();
      for (const file of saved) ids.set(file.path, file.id);
    }
    return [...ids.values()];
  }
  function startEditing(file, original) {
    const {selection} = room, {edits} = selection, id = file.id;
    const draft = edits.get(id) || new FileDraft(original);
    const footer = $("#foot");
    const cancel = button("取消编辑", () => {
      edits.delete(id);
      if (file.local) drawRefs();
      openFile(file, {view: "full", origin: occurrence});
    }, "", "取消");
    const save = button(file.local ? "更新附件" : "保存新版本", async () => {
      if (file.local) {
        const copy = selection.attachment(file);
        if (!stage(copy)) return;
        edits.delete(id);
        openFile(copy);
        return;
      }
      const text = draft.content;
      if (new TextEncoder().encode(text).length > maxBytes) return notify("单个文件不能超过 1 MiB");
      // Navigating away and back rebuilds the room and editor while this POST
      // may still be running. Match the revision, not the old DOM or file object.
      const editing = () => room.selection === selection && current?.id === id && mode === "edit";
      draft.request ||= crypto.randomUUID();
      draft.saving = true;
      update();
      try {
        const result = await post(apiRoot + "/rooms/" + file.room_id + "/turns", {
          note: true, message: "保存了新版本。", request_id: draft.request,
          add_files: [{path: file.path, content: text, parent_id: file.id}]
        });
        edits.delete(id);
        if (file.room_id !== room.id) return;
        const revision = result.messages[0].files[0];
        published(result, [revision], true);
        drawRefs();
        if (editing() && !pane.hidden) openFile(revision);
        else {
          if (editing()) current = revision;
          showList();
          notify("已保存 " + label(revision));
        }
      } catch (error) {
        if (file.room_id === room.id) notify(error.message);
      } finally {
        draft.saving = false;
        if (!pane.hidden && editing()) {
          if (save.isConnected) update();
          else openFile(current, {view: "edit", origin: occurrence});
        }
      }
    }, "save-revision", file.local ? "更新附件" : "保存新版本");
    function update() {
      editor.disabled = cancel.disabled = Boolean(draft.saving);
      save.disabled = draft.saving || !draft.changed;
    }
    editor.value = draft.value;
    editor.oninput = () => {
      const priorSource = file.local && excerptSource(file);
      draft.update(editor.value);
      if (draft.changed) edits.set(id, draft);
      else edits.delete(id);
      if (file.local && excerptSource(file) !== priorSource) drawRefs();
      update();
    };
    footer.replaceChildren(element("span", "info", file.local ? file.path : "基于 " + version(file) + " 编辑"), cancel, save);
    update();
    editor.focus({preventScroll: true});
  }

  function drawRefs() {
    const refs = $("#refs");
    refs.replaceChildren();
    const {selection} = room, inputIds = inheritedIds();
    if (selection.notice) {
      notify(selection.notice);
      selection.notice = "";
    }
    const inherited = inputIds.map(id => room.catalog.get(id)).filter(Boolean);
    const files = selection.files(inherited);
    const count = selection.inherits ? inputIds.length : files.length;
    const waiting = files.length < count;
    const grouped = waiting || count > (selection.inherits ? 1 : 3);
    if (!grouped) room.expanded = false;
    function remove(items, all) {
      if (all) selection.clear();
      else selection.remove(items[0], inherited);
      if (current?.local && items.includes(current)) {
        const next = latest(current.path) || heads()[0];
        current = null;
        if (!pane.hidden) {
          if (next) openFile(next);
          else close(false);
        }
      }
      drawRefs();
      showList();
      input.focus();
    }
    function chip(content, title, items, all = false) {
      const wrap = element("span", "attachment");
      const clear = button(title, () => remove(items, all), "icon-button");
      clear.append(icon("x"));
      wrap.append(content, clear);
      refs.append(wrap);
    }
    if (!count && !selection.inherits && inputIds.length) {
      refs.append(element("span", "selection-note", "本轮不带文件"), button("恢复沿用文件", () => {
        selection.kept = null;
        drawRefs();
      }, "restore-files", "恢复沿用"));
    } else if (grouped) {
      const caption = (selection.inherits ? "沿用 " : "已选 ") + count + " 个文件";
      const expand = button(caption, () => {
        room.expanded = !room.expanded;
        drawRefs();
        refs.querySelector("[aria-expanded]")?.focus({preventScroll: true});
      }, "ref file-group", caption);
      expand.disabled = waiting;
      expand.setAttribute("aria-expanded", String(!waiting && Boolean(room.expanded)));
      expand.append(icon("down"));
      chip(expand, "移除全部引用", files, true);
    }
    if (!grouped || (!waiting && room.expanded)) {
      for (const file of files) {
        const pill = fileRef(file, false);
        if (selection.inherits && !grouped) pill.prepend(element("small", "", "沿用"));
        chip(pill, "移除引用 " + label(file), [file]);
      }
    }
    updateInput();
    positionMenus();
  }
  function stage(item, selection = room.selection, report = notify) {
    const previous = selection.staged.get(item.path);
    if (previous && previous.id !== item.id) {
      report("已附上 " + label(previous) + "，同一路径一次只能发送一个版本。");
      return false;
    }
    if (!selection.stage(item, files => valid(files, report))) return false;
    if (selection !== room.selection) return true;
    drawRefs();
    showList();
    showError("");
    return true;
  }
  async function readFiles(files) {
    // A sidebar visit can hide this draft while the browser is reading it.
    // Finish against its own selection and never repaint another room.
    const state = room, {selection} = state;
    if (!room.enabled || !files.length || selection.reading) return;
    function report(message) {
      if (selection === room.selection) notify(message);
      else selection.notice = message;
    }
    selection.reading = true;
    updateInput();
    let last;
    try {
      for (const file of files) {
        const path = file.name.normalize("NFC");
        try {
          if (file.size > maxBytes) throw new Error("文件超过 1 MiB");
          const bytes = await file.arrayBuffer();
          const text = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(bytes);
          if (text.includes("\x00")) throw new Error("请选择 UTF-8 文本文件");
          const previous = latest(path, selection === room.selection ? room : state);
          const same = previous && previous.size === file.size && await content(previous) === text;
          const item = {local: true, id: crypto.randomUUID(), path, size: file.size, actor: "you",
            parent_id: previous?.id, parentContent: same ? text : undefined, content: text};
          if (stage(item, selection, report)) last = item;
        } catch (error) {
          report(path + " · " + (error instanceof TypeError ? "请选择 UTF-8 文本文件" : error.message));
        }
      }
      if (last && room.selection === selection && (!compact.matches || !pane.hidden)) openFile(last);
    } finally {
      selection.reading = false;
      if (selection === room.selection) updateInput();
    }
  }
  function sent(source, turn, plan) {
    const {selection} = plan;
    const saved = turn.messages[0].files || [];
    selection.sent(plan, saved);
    if (room.selection !== selection || (!plan.fields.files && !plan.fields.note)) return;
    if (turn.room_id === source) published(turn, saved, plan.fields.note);
    drawRefs();
    if (turn.room_id !== source) return;
    if (current?.local && !selection.staged.has(current.path)) {
      const published = saved.find(f => f.path === current.path);
      if (!pane.hidden) openFile(published, {manual: false});
      else current = published;
    }
    showList();
  }

  toggle.onclick = () => {
    if (!pane.hidden) { close(); return; }
    const files = heads();
    openFile(current || files.find(f => baseOf(f)) || files[0], {origin: occurrence});
  };
  $("#dismiss").onclick = () => close();
  $("#edit").onclick = () => openFile(displayed(), {view: "edit", origin: occurrence});
  $("#cite").onclick = () => {
    const file = displayed();
    if (!stage(file)) return;
    if (pin) {
      const ref = file.path + ":" + pin[0] + (pin[1] > pin[0] ? "-" + pin[1] : "");
      const prefix = input.selectionStart && !/\s/.test(input.value[input.selectionStart - 1]) ? " " : "";
      input.setRangeText(prefix + ref + " ", input.selectionStart, input.selectionEnd, "end");
      updateInput();
    }
    if (compact.matches) close(false);
    input.focus();
  };
  $("#download").onclick = async () => {
    const file = displayed();
    try {
      const text = await content(file);
      if (displayed() !== file || pane.hidden) return;
      const link = element("a");
      link.href = URL.createObjectURL(new Blob([text], {type: "text/plain;charset=utf-8"}));
      link.download = file.path.split("/").at(-1);
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch (error) { notify(error.message); }
  };
  $("#attach").onclick = $("#add").onclick = $("#pick-files").onclick = () => upload.click();
  upload.onchange = () => {
    const files = [...upload.files];
    upload.value = "";
    readFiles(files);
  };
  document.addEventListener("dragover", event => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    if (room.enabled) $("#drop").hidden = false;
  });
  document.addEventListener("dragleave", event => { if (!event.relatedTarget) $("#drop").hidden = true; });
  document.addEventListener("drop", event => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    $("#drop").hidden = true;
    readFiles([...event.dataTransfer.files]);
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !event.defaultPrevented && !pane.hidden && !document.body.classList.contains("nav-open")) {
      event.preventDefault();
      close();
    }
  });
  compact.addEventListener("change", () => {
    if (!room.enabled) return;
    if (compact.matches && !pane.hidden && mode !== "edit") display(false);
    else if (!compact.matches && pane.hidden && !room.dismissed && heads().length) openFile(current || heads()[0], {origin: occurrence});
    $("#chat").inert = !pane.hidden && compact.matches;
  });
  return {enter, resume, sync, decorate, turnNotices, sent, prepare, enabled: () => room.enabled, reading: () => room.selection.reading,
          hasFiles: () => room.selection.staged.size > 0};
}
