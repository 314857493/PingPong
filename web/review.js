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

// Published revisions are immutable. Uploads and unsaved edits stay in this tab,
// scoped to their room, until the user shares them or saves a new version.
function createRoomFiles() {
  const pane = $("#files"), toggle = $("#toggle"), viewer = $("#files .viewer");
  const contents = $("#contents"), editor = $("#editor"), upload = $("#upload");
  const compact = matchMedia("(max-width: 840px)");
  const pending = new Map(), edits = new Map(), bodies = new Map();
  const maxBytes = 1024 * 1024;
  let room, current, parent, mode, pin, timer, renderId = 0, focusOrigin, scrollPreview;
  const displayed = () => mode === "base" ? parent : current;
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
  function enter(id) {
    const staged = pending.get(id) || new Map();
    pending.set(id, staged);
    room = {id, staged, catalog: new Map(), paths: new Map(), counts: new Map(), history: new Map(), enabled: false,
            reading: false, manual: false, dismissed: false};
    current = parent = focusOrigin = null;
    toggle.hidden = $("#attach").hidden = true;
    $("#notify").textContent = "";
    display(false);
    drawRefs();
    showList();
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
  function latest(path) {
    return room.paths.get(path)?.reduce((best, item) => newer(item, best) > 0 ? item : best);
  }
  function heads() {
    const files = new Map();
    for (const path of room.paths.keys()) files.set(path, latest(path));
    for (const item of room.staged.values()) if (item.local) files.set(item.path, item);
    return [...files.values()].sort((a, b) => (room.paths.get(a.path)?.[0].id ?? Infinity) -
                                             (room.paths.get(b.path)?.[0].id ?? Infinity));
  }
  function baseOf(file) {
    if (file.parent_id) return room.catalog.get(file.parent_id);
    return room.paths.get(file.path)?.find(v => v.version === file.version - 1);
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
        openFile(best, null, null, false);
        return;
      }
    }
    showList();
    if (!pane.hidden && current && mode !== "edit") {
      if (baseOf(current) !== parent) openFile(current, mode, pin, room.manual);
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
      const first = turn.messages[0];
      if (turn.messages[1]?.input_file_ids && !first.files && !snapshot) timeline.nodes.delete(first.id);
      for (const m of turn.messages) {
        for (const file of m.files || []) changed = remember(file) || changed;
      }
    }
    if (snapshot && data) loadCatalog(room);
    else if (changed || (snapshot && !data)) refresh();
    else if (!pane.hidden && current && mode !== "edit") showFooter();
  }

  function fileRef(file, arrow = true) {
    const pill = button("查看 " + label(file), () => openFile(file), "ref");
    pill.append(icon(kind(file.path)), element("span", "", file.path), element("small", "", version(file)));
    if (arrow) pill.append(icon("out"));
    return pill;
  }
  function decorate(column, message, turn) {
    if (!room.enabled) return;
    if (message.files?.length) {
      const row = element("div", "refs");
      for (const file of message.files) row.append(fileRef(room.catalog.get(file.id) || file));
      column.append(row);
    }
    const opening = message === turn.messages[0];
    const ids = opening && !message.files ? turn.messages[1]?.input_file_ids : message.input_file_ids;
    const inputs = (ids || []).map(id => room.catalog.get(id)).filter(Boolean);
    // Older transcripts lacked input IDs. Only use files already attached to
    // this turn, so an unrelated current revision never rewrites an old link.
    if (!ids && !opening) {
      for (const prior of turn?.messages || []) {
        if (prior.id >= message.id) break;
        inputs.push(...(prior.files || []));
      }
    }
    const refs = new Map([...(message.files || []), ...inputs].map(file => [file.path, file]));
    if (!refs.size) return;
    const paths = [...refs.keys()].filter(p => message.body.includes(p)).sort((a, b) => b.length - a.length);
    if (!paths.length) return;
    const escaped = paths.map(path => path.replace(/[.*+?^$()|[\]\\]/g, "\\$&"));
    const pattern = new RegExp("(?<![\\w/.-])(" + escaped.join("|") +
      ")(?![\\w/-]|\\.[a-zA-Z])(?:\\s+v(\\d+))?(?:(?:[:：]|#L|\\s*第\\s*)(\\d+)(?:-L?(\\d+))?(?:\\s*行)?)?", "g");
    const walker = document.createTreeWalker(column.querySelector(".message-body"), NodeFilter.SHOW_TEXT);
    const texts = [];
    while (walker.nextNode()) if (!walker.currentNode.parentElement.closest("pre,a")) texts.push(walker.currentNode);
    for (const node of texts) {
      let offset = 0;
      const fragment = document.createDocumentFragment();
      for (const hit of node.data.matchAll(pattern)) {
        const file = hit[2] ? room.paths.get(hit[1])?.find(f => f.version === Number(hit[2])) : refs.get(hit[1]);
        if (!file || (!hit[3] && !hit[2] && !hit[1].includes("."))) continue;
        const line = Number(hit[3]), range = line ? [line, Number(hit[4]) || line] : null;
        const title = line ? "查看 " + file.path + " 第 " + line + " 行" : "查看 " + label(file);
        const link = button(title, () => openFile(file, line ? "full" : null, range), "anchor", hit[0]);
        fragment.append(node.data.slice(offset, hit.index), link);
        offset = hit.index + hit[0].length;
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
    const pendingFile = room.staged.get(shown.path);
    if (pendingFile?.local) versions.push(pendingFile);
    const index = versions.findIndex(v => v.id === shown.id);
    function arrow(delta) {
      const file = versions[index + delta];
      const b = button(delta < 0 ? "上一版" : "下一版", () => openFile(file, mode === "base" ? "full" : null));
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
          openFile(current, view);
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
    if (file.local) {
      info.append(icon("clip"), "待发送", " · " + file.size.toLocaleString("zh-CN") + " 字节");
      return;
    }
    info.append(avatar(file.actor), agentName(file.actor) + " 发布");
    const turn = timeline?.turns.get(file.turn_id) || room.history.get(file.turn_id);
    const next = turn?.messages.find(m => m.id > file.message_id &&
      (m.input_file_ids?.includes(file.id) || (turn.steps && !m.input_file_ids)));
    if (extra) info.append(" · " + extra);
    else if (next) {
      info.append(icon("next"), avatar(next.actor), agentName(next.actor) + " 已接收");
      if (next.files?.length) {
        const follow = button("查看下一份交付", () => openFile(next.files[0]), "follow", "下一份");
        follow.append(icon("next"));
        footer.append(follow);
      }
    } else if (turn?.steps && turn.status === "done") {
      info.append(icon("check"), "交接完成");
      const source = turn.messages[0].files?.[0];
      if (source && source.id !== file.id) {
        footer.append(button("回到原稿", () => openFile(source), "follow", "回到原稿"));
      }
    }
  }
  function updateCite() {
    const text = pin ? "引用第 " + pin[0] + (pin[1] > pin[0] ? "–" + pin[1] : "") + " 行" : "引用";
    $("#cite").title = text;
    $("#cite").setAttribute("aria-label", text);
    $("#cite").replaceChildren(icon("quote"), text);
  }
  async function openFile(file, view, range, manual = true) {
    const token = ++renderId;
    room.manual = manual;
    room.dismissed = false;
    if (pane.hidden) {
      focusOrigin = document.activeElement;
      display(true);
      if (compact.matches) $("#files h2").focus();
    }
    current = file && (room.catalog.get(file.id) || file);
    parent = current && baseOf(current);
    showList();
    if (!current) return;
    pin = range || null;
    mode = view || (edits.has(key(current)) ? "edit" : parent ? "diff" : "full");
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
      if (mode === "edit") startEditing(current, text);
      else renderPreview(text, base);
      if (mode !== "edit" && target.turn_id && !timeline?.turns.has(target.turn_id) &&
          !room.history.has(target.turn_id)) {
        const turn = await api(apiRoot + "/turns/" + target.turn_id).catch(() => null);
        if (token !== renderId || turn?.room_id !== room.id) return;
        room.history.set(turn.id, turn);
        showFooter();
      }
    } catch (error) {
      if (token !== renderId) return;
      const retry = button("重新加载文件", () => openFile(file, view, range), "load-again", "重新加载");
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
    if (!rows.length) {
      contents.append(element("p", "empty-file", "空文件"));
      return;
    }
    if (pin && pin[0] > rows.length) {
      notify("此版本共 " + rows.length + " 行");
      pin = null;
      updateCite();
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
            if (isBase) openFile(parent, "full", [n, n]);
            else if (diff || mode === "base") openFile(displayed(), "full", [n, n]);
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

  function attachment(file) {
    return edits.get(key(file))?.attachment(file) || file;
  }
  function attachments(staged = room.staged) {
    const files = [...staged.values()].map(attachment);
    if (files.some(file => file.size > maxBytes)) {
      notify("单个文件不能超过 1 MiB");
      return null;
    }
    if (files.length > 64 || files.reduce((total, file) => total + file.size, 0) > 8 * maxBytes) {
      notify("每次最多添加 64 个文件，合计 8 MiB。");
      return null;
    }
    return files;
  }
  function startEditing(file, original) {
    const id = key(file);
    const draft = edits.get(id) || new FileDraft(original);
    const footer = $("#foot");
    const cancel = button("取消编辑", () => {
      edits.delete(id);
      openFile(file, "full");
    }, "", "取消");
    const save = button(file.local ? "更新附件" : "保存新版本", async () => {
      if (file.local) {
        const copy = attachment(file);
        if (!stage(copy)) return;
        edits.delete(id);
        openFile(copy);
        return;
      }
      const text = draft.content;
      if (new TextEncoder().encode(text).length > maxBytes) return notify("单个文件不能超过 1 MiB");
      // Navigating away and back rebuilds the room and editor while this POST
      // may still be running. Match the revision, not the old DOM or file object.
      const editing = () => current && key(current) === id && mode === "edit";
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
        remember(revision);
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
          else openFile(current, "edit");
        }
      }
    }, "save-revision", file.local ? "更新附件" : "保存新版本");
    function update() {
      editor.disabled = cancel.disabled = Boolean(draft.saving);
      save.disabled = draft.saving || !draft.changed;
    }
    editor.value = draft.value;
    editor.oninput = () => {
      draft.update(editor.value);
      if (draft.changed) edits.set(id, draft);
      else edits.delete(id);
      update();
    };
    footer.replaceChildren(element("span", "info", file.local ? file.path : "基于 " + version(file) + " 编辑"), cancel, save);
    update();
    editor.focus({preventScroll: true});
  }

  function drawRefs() {
    const refs = $("#refs");
    refs.replaceChildren();
    for (const file of room.staged.values()) {
      const wrap = element("span", "attachment");
      const remove = button("移除引用 " + label(file), () => {
        room.staged.delete(file.path);
        if (file.local) {
          edits.delete(key(file));
          if (current === file) {
            current = null;
            if (!pane.hidden) {
              const next = latest(file.path) || heads()[0];
              if (next) openFile(next);
              else close(false);
            }
          }
        }
        drawRefs();
        showList();
        input.focus();
      }, "icon-button");
      remove.append(icon("x"));
      wrap.append(fileRef(file, false), remove);
      refs.append(wrap);
    }
    updateInput();
    positionMenus();
  }
  function stage(item) {
    const previous = room.staged.get(item.path);
    if (previous && previous.id !== item.id) {
      notify("已附上 " + label(previous) + "，同一路径一次只能发送一个版本。");
      return false;
    }
    if (!attachments(new Map(room.staged).set(item.path, item))) return false;
    room.staged.set(item.path, item);
    drawRefs();
    showList();
    showError("");
    return true;
  }
  async function readFiles(files) {
    if (!room.enabled || !files.length || room.reading) return;
    const state = room;
    room.reading = true;
    updateInput();
    let last;
    try {
      for (const file of files) {
        if (state !== room) return;
        const path = file.name.normalize("NFC");
        try {
          if (file.size > maxBytes) throw new Error("文件超过 1 MiB");
          const bytes = await file.arrayBuffer();
          if (state !== room) return;
          const text = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(bytes);
          if (text.includes("\x00")) throw new Error("请选择 UTF-8 文本文件");
          const previous = latest(path);
          const same = previous && previous.size === file.size && await content(previous) === text;
          if (state !== room) return;
          const item = same ? previous : {local: true, room_id: state.id, id: crypto.randomUUID(),
            path, size: file.size, actor: "you", parent_id: previous?.id, content: text};
          if (stage(item)) last = item;
        } catch (error) {
          if (state === room) notify(path + " · " + (error instanceof TypeError ? "请选择 UTF-8 文本文件" : error.message));
        }
      }
      if (last && room === state && (!compact.matches || !pane.hidden)) openFile(last);
    } finally {
      state.reading = false;
      if (state === room) updateInput();
    }
  }
  function serialize(item) {
    if (!item.local) return {id: item.id};
    const data = {path: item.path, content: item.content};
    if (item.parent_id) data.parent_id = item.parent_id;
    return data;
  }
  function sent(source, turn, items) {
    const staged = pending.get(source);
    let replacePreview = false;
    for (const item of items) {
      const file = staged?.get(item.path);
      // An edit made while the POST was in flight belongs to the next message.
      if (!file || attachment(file) !== item) continue;
      if (file.local) {
        edits.delete(key(file));
        if (current === file) replacePreview = true;
      }
      staged.delete(item.path);
    }
    if (room.id !== source || !items.length) return;
    drawRefs();
    if (turn.room_id !== source) return;
    const saved = turn.messages[0].files;
    for (const file of saved) remember(file);
    if (replacePreview) {
      const published = saved.find(f => f.path === current.path);
      if (!pane.hidden) openFile(published, null, null, false);
      else current = published;
    }
    showList();
  }

  toggle.onclick = () => {
    if (!pane.hidden) { close(); return; }
    const files = heads();
    openFile(current || files.find(f => baseOf(f)) || files[0]);
  };
  $("#dismiss").onclick = () => close();
  $("#edit").onclick = () => openFile(displayed(), "edit");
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
    else if (!compact.matches && pane.hidden && !room.dismissed && heads().length) openFile(current || heads()[0]);
    $("#chat").inert = !pane.hidden && compact.matches;
  });
  return {enter, sync, decorate, serialize, sent, enabled: () => room.enabled, reading: () => room.reading,
          hasFiles: () => room.staged.size > 0, attachments};
}
