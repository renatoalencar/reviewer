"use strict";

const TOKEN = new URLSearchParams(location.hash.slice(1)).get("t") || "";
const BIG_FILE_ROWS = 1500;

let S = null;                   // server state: {target, repo, model, files, review}
const fileEls = new Map();      // path -> <section>
const threadEls = new Map();    // thread id -> element
const busy = new Set();         // thread ids with a question in flight
let selection = null;           // {path, rows: [tr], anchor: tr}
let composerEl = null;

const QUICK_LINES = [
  "What does this do, step by step?",
  "Is this correct? Look for bugs and unhandled edge cases.",
  "Do the functions/APIs it calls exist with these signatures? Check.",
  "Why might it have been written this way? Is there a simpler way?",
];
const QUICK_FILE = [
  "Explain what changed in this file and why it matters.",
  "What in this file deserves the closest look?",
  "Are the tests here meaningful, or do they only exercise mocks?",
];
const QUICK_GENERAL = [
  "Summarize what this change does and how the pieces fit together.",
  "Where should I focus my review? What is riskiest?",
  "Is anything out of scope, unfinished, or left as a stub?",
  "Does this duplicate code that already exists in the repo?",
];

// ------------------------------------------------------------------ utilities

const $ = (sel, root = document) => root.querySelector(sel);

// DOM replaceChildren() would print null as the text "null"; skip empty children.
const _replace = Element.prototype.replaceChildren;
Element.prototype.replaceChildren = function (...kids) {
  return _replace.apply(this, kids.flat().filter((k) => k != null && k !== false));
};

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "html") el.innerHTML = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

function esc(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: { "X-Reviewer-Token": TOKEN, "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).error || msg; } catch {}
    throw new Error(msg);
  }
  return res;
}
const getJSON = async (p) => (await api("GET", p)).json();
const postJSON = async (p, b) => (await api("POST", p, b || {})).json();

let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), 2500);
}

function when(ts) {
  const d = new Date(ts * 1000);
  const today = new Date().toDateString() === d.toDateString();
  return today ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
               : d.toLocaleDateString([], { month: "short", day: "numeric" });
}

const fileIndex = (path) => S.files.findIndex((f) => f.path === path);
const threadsFor = (pred) => S.review.threads.filter(pred);
const findThread = (id) => S.review.threads.find((t) => t.id === id);

// ------------------------------------------------------------------ markdown

const REF_RE = /(?<![\w/])((?:[\w.-]+\/)*[\w.-]+\.[A-Za-z0-9]+):(\d+)(?:-(\d+))?/g;

function linkRefs(htmlText) {
  return htmlText.replace(REF_RE, (m, p, a, b) =>
    `<span class="ref" data-path="${p}" data-line="${a}" title="Jump to ${p}:${a}">${m}</span>`);
}

function inline(src) {
  const parts = src.split(/(`+[^`]*?`+)/g);
  return parts.map((part, i) => {
    if (i % 2 === 1) {
      const code = part.replace(/^`+|`+$/g, "");
      return `<code>${linkRefs(esc(code))}</code>`;
    }
    let s = esc(part);
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>");
    s = s.replace(/(^|[\s(])_([^_\s][^_]*)_(?=[\s).,;:!?]|$)/g, "$1<em>$2</em>");
    return linkRefs(s);
  }).join("");
}

function markdown(src) {
  const lines = src.replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let i = 0;
  const isBlockStart = (l) => /^(```|#{1,6}\s|>\s?|\s*([-*+]|\d+[.)])\s)/.test(l);
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(/^(\s*)(```+|~~~+)\s*([\w+-]*)/);
    if (fence) {
      const close = fence[2];
      const body = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith(close)) body.push(lines[i++]);
      i++;
      out.push(`<pre><code${fence[3] ? ` data-lang="${esc(fence[3])}"` : ""}>${esc(body.join("\n"))}</code></pre>`);
      continue;
    }
    const hd = line.match(/^(#{1,6})\s+(.*)$/);
    if (hd) { out.push(`<h${hd[1].length}>${inline(hd[2])}</h${hd[1].length}>`); i++; continue; }
    if (/^>\s?/.test(line)) {
      const body = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) body.push(lines[i++].replace(/^>\s?/, ""));
      out.push(`<blockquote>${markdown(body.join("\n"))}</blockquote>`);
      continue;
    }
    const li = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (li) {
      const ordered = /\d/.test(li[2]);
      const items = [];
      while (i < lines.length) {
        const m = lines[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
        if (m) { items.push({ indent: m[1].length, text: m[3] }); i++; continue; }
        if (lines[i].trim() && /^\s{2,}/.test(lines[i]) && items.length) {
          items[items.length - 1].text += " " + lines[i].trim(); i++; continue;
        }
        break;
      }
      const tag = ordered ? "ol" : "ul";
      out.push(`<${tag}>${items.map((it) =>
        `<li${it.indent ? ` style="margin-left:${it.indent * 8}px"` : ""}>${inline(it.text)}</li>`).join("")}</${tag}>`);
      continue;
    }
    if (!line.trim()) { i++; continue; }
    const para = [];
    while (i < lines.length && lines[i].trim() && !(para.length && isBlockStart(lines[i]))) para.push(lines[i++]);
    out.push(`<p>${inline(para.join("\n")).replace(/\n/g, "<br>")}</p>`);
  }
  return out.join("");
}

// ------------------------------------------------------------------ top-level render

async function load() {
  if (!TOKEN) {
    document.body.innerHTML = "<p style='padding:20px'>Missing access token. Open the URL printed by <code>reviewer</code> in your terminal.</p>";
    return;
  }
  S = await getJSON("/api/state");
  renderAll();
}

function renderAll() {
  $("#target").textContent = `${S.target} · ${S.model}`;
  document.title = `reviewer · ${S.target}`;
  fileEls.clear();
  threadEls.clear();
  selection = null;
  composerEl = null;
  const main = $("#main");
  main.replaceChildren(renderOverview(), ...S.files.map(renderFile));
  renderSidebar();
  renderProgress();
  loadOutlines();
}

function renderProgress() {
  const n = S.files.length;
  const done = S.files.filter((f) => S.review.reviewed[f.path]).length;
  $("#progress-text").textContent = `${done}/${n} files reviewed`;
  $("#progress-bar").style.width = n ? `${(100 * done) / n}%` : "0";
}

function renderSidebar() {
  const side = $("#sidebar");
  const open = (pred) => threadsFor((t) => pred(t) && t.status === "open").length;
  const items = [h("div", { class: "section" }, "Change"),
    h("a", { href: "#overview", onclick: (e) => { e.preventDefault(); $("#overview").scrollIntoView(); } },
      h("span", { class: "st" }, "◎"), h("span", { class: "name", style: "direction:ltr" }, "Overview"),
      badge(open((t) => t.scope === "general"))),
    S.review.brief && S.review.brief.text
      ? h("a", { href: "#brief", onclick: (e) => { e.preventDefault(); $("#brief").scrollIntoView(); } },
          h("span", { class: "st" }, "✎"), h("span", { class: "name", style: "direction:ltr" }, "Author's brief"))
      : null,
    h("div", { class: "section" }, `Files (${S.files.length})`)];
  for (const f of S.files) {
    const reviewed = !!S.review.reviewed[f.path];
    const letter = { added: "A", deleted: "D", renamed: "R" }[f.status] || "M";
    items.push(h("a", {
      href: "#", class: reviewed ? "reviewed" : "", title: f.path,
      onclick: (e) => { e.preventDefault(); jumpToFile(f.path); },
    },
      h("span", { class: "check" }, reviewed ? "✓" : ""),
      h("span", { class: `st ${letter}` }, letter),
      h("span", { class: "name" }, h("bdi", {}, f.path)),
      badge(open((t) => t.path === f.path))));
  }
  side.replaceChildren(...items.filter(Boolean));
}

function badge(n) {
  return n ? h("span", { class: "badge open", title: `${n} open thread(s)` }, n) : null;
}

// ------------------------------------------------------------------ overview

function renderBrief() {
  const b = S.review.brief;
  if (!b || !b.text) return null;
  const body = h("div", { class: "brief-body" });
  body.innerHTML = markdown(b.text);
  highlightCodeBlocks(body);
  return h("details", { class: "panel brief", id: "brief", open: true },
    h("summary", {}, "Author's brief"),
    h("p", { class: "hint" }, "What the AI that wrote this change says it did. Claude sees it too, as claims to check."),
    body);
}

function renderOverview() {
  const list = h("div", { class: "threads", id: "general-threads" });
  for (const t of threadsFor((t) => t.scope === "general")) list.append(renderThread(t));
  const ta = h("textarea", { placeholder: "Ask Claude about the change as a whole, or jot a note for yourself…" });
  const submit = async (ask) => {
    const text = ta.value.trim();
    if (!text) return ta.focus();
    ta.value = "";
    const t = await createThread({ scope: "general" }, ask ? null : text);
    list.append(renderThread(t));
    if (ask) askThread(t.id, text);
  };
  ta.addEventListener("keydown", (e) => keySubmit(e, submit));
  return h("section", { class: "overview", id: "overview" },
    h("h2", {}, "Overview"),
    h("div", { class: "body" },
      h("p", { class: "hint" },
        "Click a line number in the diff to note or ask about it; shift-click to select a range. ",
        "Claude sees the whole diff and can read and search the repo to check what it tells you."),
      renderBrief(),
      renderWalkthrough(),
      h("div", { id: "symbol-summary" }),
      list,
      h("div", { class: "composer", style: "margin-top:10px" }, ta,
        h("div", { class: "quick" }, QUICK_GENERAL.map((q) =>
          h("button", { onclick: () => { ta.value = q; submit(true); } }, q))),
        h("div", { class: "row" },
          h("span", { class: "hint" }, h("kbd", {}, "Ctrl+Enter"), " ask · ", h("kbd", {}, "Alt+Enter"), " note"),
          h("button", { onclick: () => submit(false) }, "Add note"),
          h("button", { class: "claude", onclick: () => submit(true) }, "Ask Claude")))));
}

function keySubmit(e, submit) {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); submit(true); }
  else if (e.key === "Enter" && e.altKey) { e.preventDefault(); submit(false); }
  else if (e.key === "Escape") { e.target.blur(); }
}

// ------------------------------------------------------------------ files

function renderFile(f) {
  const reviewed = !!S.review.reviewed[f.path];
  const totalRows = f.hunks.reduce((n, hk) => n + hk.lines.length, 0);
  const sec = h("section", { class: "file", "data-path": f.path });
  const cb = h("input", { type: "checkbox", checked: reviewed });
  cb.addEventListener("change", () => setReviewed(f.path, cb.checked));
  const caret = h("span", { class: "caret", title: "Collapse/expand" }, "▾");
  caret.addEventListener("click", () => toggleCollapse(sec));
  const from = f.old_path && f.old_path !== f.path ? h("span", { class: "from" }, `${f.old_path} → `) : null;
  sec.append(h("div", { class: "fhead" },
    caret,
    h("span", { class: "path" }, from, f.path),
    h("span", { class: "stats" }, h("span", { class: "a" }, `+${f.additions}`), " ", h("span", { class: "d" }, `−${f.deletions}`)),
    f.binary ? null : h("span", { class: "views" },
      h("button", { class: "view-btn active", "data-view": "lines", title: "Line diff",
                    onclick: () => setView(sec, "lines") }, "Lines"),
      h("button", { class: "view-btn", "data-view": "structural",
                    title: S.difft ? "Syntax-aware diff by difftastic: ignores formatting-only changes"
                                   : "Needs difftastic installed",
                    onclick: () => setView(sec, "structural") }, "Structural")),
    h("button", { class: "ghost", title: "Note or question about the whole file",
                  onclick: () => openFileComposer(sec, f) }, "💬 File"),
    h("label", {}, cb, "Reviewed")));
  sec.append(h("div", { class: "outline" }));
  sec.append(h("div", { class: "fbody" }));
  fileEls.set(f.path, sec);
  const big = totalRows > BIG_FILE_ROWS;
  if (reviewed || big) {
    sec.classList.add("collapsed");
    if (big && !reviewed) {
      sec.querySelector(".fhead .path").append(h("span", { class: "from" }, `  (large diff: ${totalRows} lines, collapsed)`));
    }
  } else {
    buildFileBody(sec, f);
  }
  return sec;
}

function toggleCollapse(sec, force) {
  const collapse = force ?? !sec.classList.contains("collapsed");
  sec.classList.toggle("collapsed", collapse);
  $(".caret", sec).textContent = collapse ? "▸" : "▾";
  if (!collapse && !sec.dataset.built) buildFileBody(sec, S.files[fileIndex(sec.dataset.path)]);
}

function buildFileBody(sec, f) {
  sec.dataset.built = "1";
  const body = $(".fbody", sec);
  body.replaceChildren();
  const fthreads = h("div", { class: "fthreads" });
  body.append(fthreads);
  for (const t of threadsFor((t) => t.scope === "file" && t.path === f.path)) {
    fthreads.append(wrapSlot(renderThread(t)));
  }
  if (f.binary) { body.append(h("div", { class: "empty" }, "Binary file not shown.")); return; }
  if (!f.hunks.length) { body.append(h("div", { class: "empty" }, "No content changes (mode or rename only).")); return; }

  const table = h("table", { class: "diff" },
    h("colgroup", {}, h("col", { class: "num" }), h("col", { class: "num" }), h("col", {})));
  const tbody = h("tbody");
  table.append(tbody);
  const rows = [];
  f.hunks.forEach((hk, hi) => {
    tbody.append(h("tr", { class: "hunk" }, h("td", { colspan: 3 }, hk.header)));
    for (const ln of hk.lines) {
      const kind = ln.kind === "+" ? "add" : ln.kind === "-" ? "del" : "ctx";
      const tr = h("tr", { class: kind, "data-hunk": hi },
        h("td", { class: "num old" }, ln.old ?? ""),
        h("td", { class: "num new" }, ln.new ?? ""),
        h("td", { class: "code", "data-sign": ln.kind === " " ? " " : ln.kind }, ln.text));
      tr._line = ln;
      tr.addEventListener("click", (e) => { if (e.target.classList.contains("num")) onLineClick(e, sec, tr); });
      tbody.append(tr);
      rows.push(tr);
    }
  });
  sec._rows = rows;
  body.append(table);
  applyHighlight(sec);

  for (const t of threadsFor((t) => t.scope === "lines" && t.path === f.path)) placeLineThread(sec, t);
}

function rowFor(sec, side, n) {
  return (sec._rows || []).find((r) => (side === "old" ? r._line.old : r._line.new) === n
    && (side === "old" ? r._line.kind !== "+" : r._line.kind !== "-"));
}

function snippetOf(rows) {
  return rows.map((r) => r._line.kind + r._line.text).join("\n");
}

function rangeRows(sec, t) {
  const a = rowFor(sec, t.side, t.start), b = rowFor(sec, t.side, t.end);
  if (!a || !b) return null;
  const i = sec._rows.indexOf(a), j = sec._rows.indexOf(b);
  return sec._rows.slice(Math.min(i, j), Math.max(i, j) + 1);
}

function slotAfter(tr) {
  let next = tr.nextElementSibling;
  if (next && next.classList.contains("slot")) return $("td", next);
  const slot = h("tr", { class: "slot" }, h("td", { colspan: 3 }));
  tr.after(slot);
  return $("td", slot);
}

function wrapSlot(el) {
  return h("div", { style: "padding:8px 10px;background:var(--panel-2);border-bottom:1px solid var(--border)" }, el);
}

function placeLineThread(sec, t) {
  const rows = rangeRows(sec, t);
  if (!rows) {
    // The anchored lines are gone from the current diff: show the thread at the top.
    $(".fthreads", sec).append(wrapSlot(renderThread(t, "lines no longer in the diff")));
    return;
  }
  rows.forEach((r) => r.classList.add("has-thread"));
  const changed = t.snippet && snippetOf(rows) !== t.snippet ? "code changed since" : null;
  slotAfter(rows[rows.length - 1]).append(renderThread(t, changed));
}

// ------------------------------------------------------------------ selection & composer

function onLineClick(e, sec, tr) {
  const path = sec.dataset.path;
  if (e.shiftKey && selection && selection.path === path && selection.anchor.dataset.hunk === tr.dataset.hunk) {
    const i = sec._rows.indexOf(selection.anchor), j = sec._rows.indexOf(tr);
    setSelection(sec, selection.anchor, sec._rows.slice(Math.min(i, j), Math.max(i, j) + 1));
  } else {
    setSelection(sec, tr, [tr]);
  }
  openLineComposer(sec);
}

function setSelection(sec, anchor, rows) {
  clearSelection();
  selection = { path: sec.dataset.path, anchor, rows, sec };
  rows.forEach((r) => r.classList.add("sel"));
}

function clearSelection() {
  if (selection) selection.rows.forEach((r) => r.classList.remove("sel"));
  selection = null;
}

function closeComposer() {
  if (composerEl) {
    const slot = composerEl.closest("tr.slot");
    composerEl.remove();
    if (slot && !$("td", slot).children.length) slot.remove();
    composerEl = null;
  }
}

function selectionAnchor() {
  const lines = selection.rows.map((r) => r._line);
  const news = lines.filter((l) => l.kind !== "-").map((l) => l.new);
  if (news.length) return { side: "new", start: Math.min(...news), end: Math.max(...news) };
  const olds = lines.map((l) => l.old);
  return { side: "old", start: Math.min(...olds), end: Math.max(...olds) };
}

function anchorLabel(path, a) {
  const span = a.start === a.end ? `${a.start}` : `${a.start}-${a.end}`;
  return `${path}:${span}${a.side === "old" ? " (old)" : ""}`;
}

function buildComposer({ label, quick, onSubmit, onCancel }) {
  const ta = h("textarea", { placeholder: "Write a note, or ask Claude a question…" });
  const submit = (ask) => {
    const text = ta.value.trim();
    if (!text) return ta.focus();
    onSubmit(text, ask);
  };
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.preventDefault(); onCancel(); return; }
    keySubmit(e, submit);
  });
  const el = h("div", { class: "composer" },
    h("div", { class: "label" }, label),
    ta,
    h("div", { class: "quick" }, quick.map((q) => h("button", { onclick: () => onSubmit(q, true) }, q))),
    h("div", { class: "row" },
      h("span", { class: "hint" }, h("kbd", {}, "Ctrl+Enter"), " ask · ", h("kbd", {}, "Alt+Enter"), " note · ", h("kbd", {}, "Esc"), " cancel"),
      h("button", { class: "ghost", onclick: onCancel }, "Cancel"),
      h("button", { onclick: () => submit(false) }, "Add note"),
      h("button", { class: "claude", onclick: () => submit(true) }, "Ask Claude")));
  setTimeout(() => ta.focus(), 0);
  return el;
}

function openLineComposer(sec) {
  closeComposer();
  const a = selectionAnchor();
  const path = selection.path;
  const rows = selection.rows;
  const snippet = snippetOf(rows);
  composerEl = buildComposer({
    label: anchorLabel(path, a),
    quick: QUICK_LINES,
    onCancel: () => { closeComposer(); clearSelection(); },
    onSubmit: async (text, ask) => {
      closeComposer();
      clearSelection();
      const t = await createThread({ scope: "lines", path, ...a, snippet }, ask ? null : text);
      placeLineThread(sec, t);
      renderSidebar();
      if (ask) askThread(t.id, text);
    },
  });
  const slot = slotAfter(rows[rows.length - 1]);
  slot.prepend(composerEl);
}

function openFileComposer(sec, f) {
  closeComposer();
  clearSelection();
  toggleCollapse(sec, false);
  composerEl = buildComposer({
    label: `${f.path} (whole file)`,
    quick: QUICK_FILE,
    onCancel: closeComposer,
    onSubmit: async (text, ask) => {
      closeComposer();
      const t = await createThread({ scope: "file", path: f.path }, ask ? null : text);
      $(".fthreads", sec).append(wrapSlot(renderThread(t)));
      renderSidebar();
      if (ask) askThread(t.id, text);
    },
  });
  const wrap = wrapSlot(composerEl);
  $(".fthreads", sec).append(wrap);
  // closeComposer removes only the composer; drop the wrapper with it.
  const origRemove = composerEl.remove.bind(composerEl);
  composerEl.remove = () => { origRemove(); wrap.remove(); };
}

// ------------------------------------------------------------------ threads

async function createThread(anchor, note) {
  const t = await postJSON("/api/threads", { ...anchor, note });
  S.review.threads.push(t);
  return t;
}

function threadAnchorText(t) {
  if (t.scope === "general") return "whole change";
  if (t.scope === "file") return `${t.path} (file)`;
  return anchorLabel(t.path, t);
}

function renderThread(t, warning) {
  const resolved = t.status === "resolved";
  const el = h("div", { class: `thread${resolved ? " resolved" : ""}`, "data-id": t.id });
  if (warning) el.dataset.warning = warning;
  warning = warning || el.dataset.warning;
  const isBusy = busy.has(t.id);
  el.append(h("div", { class: "thead" },
    h("span", { class: "anchor" }, threadAnchorText(t)),
    warning ? h("span", { class: "outdated", title: "The diff changed after this thread was started" }, `⚠ ${warning}`) : null,
    resolved ? h("button", { class: "ghost", onclick: () => el.classList.toggle("open-anyway") }, "show") : null,
    h("button", { class: "ghost", disabled: isBusy, onclick: () => setStatus(t, resolved ? "open" : "resolved") },
      resolved ? "Reopen" : "Resolve"),
    h("button", { class: "ghost", disabled: isBusy, title: "Delete thread", onclick: () => deleteThread(t) }, "✕")));

  const entries = h("div", { class: "entries" });
  for (const e of t.entries) entries.append(renderEntry(t, e));
  el.append(entries);

  const ta = h("textarea", { placeholder: "Follow up, or add a note…", rows: 2, style: "min-height:40px" });
  const submit = async (ask) => {
    const text = ta.value.trim();
    if (!text || busy.has(t.id)) return;
    ta.value = "";
    if (ask) askThread(t.id, text);
    else replaceThread(await postJSON(`/api/threads/${t.id}/note`, { text }));
  };
  ta.addEventListener("keydown", (e) => keySubmit(e, submit));
  el.append(h("div", { class: "reply" }, ta,
    h("div", { class: "row" },
      h("span", { class: "hint" }),
      h("button", { disabled: isBusy, onclick: () => submit(false) }, "Add note"),
      h("button", { class: "claude", disabled: isBusy, onclick: () => submit(true) }, "Ask Claude"))));

  const old = threadEls.get(t.id);
  if (old && old.isConnected) old.replaceWith(el);
  threadEls.set(t.id, el);
  return el;
}

function renderEntry(t, e) {
  const labels = { note: "Note", question: "You asked", answer: "Claude", error: "Error" };
  const acts = [];
  if (e.kind === "note") {
    acts.push(h("button", { class: "ghost", onclick: () => editNote(t, e) }, "edit"));
  }
  if (e.kind === "note" || e.kind === "error") {
    acts.push(h("button", { class: "ghost", onclick: () => deleteEntry(t, e) }, "delete"));
  }
  const text = h("div", { class: "text" });
  if (e.kind === "answer") { text.innerHTML = markdown(e.text || "_(no text)_"); highlightCodeBlocks(text); }
  else text.innerHTML = inline(e.text).replace(/\n/g, "<br>");
  const el = h("div", { class: `entry ${e.kind}`, "data-id": e.id },
    h("div", { class: "who" }, labels[e.kind] || e.kind, h("span", { class: "when" }, when(e.ts)),
      e.edited ? h("span", { class: "when" }, "(edited)") : null,
      h("span", { class: "acts" }, acts)),
    text);
  if (e.tools && e.tools.length) {
    el.append(h("details", { class: "tools" },
      h("summary", {}, `Checked ${e.tools.length} thing${e.tools.length > 1 ? "s" : ""} in the repo`),
      h("ul", {}, e.tools.map((x) => h("li", {}, x)))));
  }
  if (e.usage) {
    const u = e.usage;
    el.append(h("div", { class: "usage" },
      `${(u.input + u.cache_read + u.cache_write).toLocaleString()} in (${u.cache_read.toLocaleString()} cached) · ${u.output.toLocaleString()} out tokens`));
  }
  return el;
}

function replaceThread(t) {
  const i = S.review.threads.findIndex((x) => x.id === t.id);
  if (i >= 0) S.review.threads[i] = t; else S.review.threads.push(t);
  renderThread(t);
  renderSidebar();
}

async function setStatus(t, status) {
  replaceThread(await postJSON(`/api/threads/${t.id}/status`, { status }));
}

async function deleteThread(t) {
  const hasContent = t.entries.some((e) => e.kind !== "error");
  if (hasContent && !confirm("Delete this thread and everything in it?")) return;
  await postJSON(`/api/threads/${t.id}/delete`);
  S.review.threads = S.review.threads.filter((x) => x.id !== t.id);
  const el = threadEls.get(t.id);
  if (el) {
    const slotRow = el.closest("tr.slot");
    const wrap = el.parentElement && el.parentElement.parentElement?.classList.contains("fthreads") ? el.parentElement : null;
    el.remove();
    if (wrap) wrap.remove();
    if (slotRow && !$("td", slotRow).children.length) slotRow.remove();
  }
  threadEls.delete(t.id);
  // Re-mark which lines still have threads.
  const sec = t.path && fileEls.get(t.path);
  if (sec && sec._rows) {
    sec._rows.forEach((r) => r.classList.remove("has-thread"));
    for (const o of threadsFor((o) => o.scope === "lines" && o.path === t.path)) {
      (rangeRows(sec, o) || []).forEach((r) => r.classList.add("has-thread"));
    }
  }
  renderSidebar();
}

async function editNote(t, e) {
  const text = prompt("Edit note", e.text);
  if (text == null || !text.trim()) return;
  replaceThread(await postJSON(`/api/threads/${t.id}/edit`, { entry: e.id, text: text.trim() }));
}

async function deleteEntry(t, e) {
  replaceThread(await postJSON(`/api/threads/${t.id}/delete-entry`, { entry: e.id }));
}

// ------------------------------------------------------------------ asking Claude

async function askThread(id, question) {
  const t = findThread(id);
  if (!t || busy.has(id)) return;
  busy.add(id);
  t.entries.push({ id: "tmp", role: "you", kind: "question", text: question, ts: Date.now() / 1000 });
  const el = renderThread(t);
  const textEl = h("div", { class: "text cursor" });
  const toolsEl = h("div", { class: "live-tools" });
  const pending = h("div", { class: "entry pending" },
    h("div", { class: "who" }, "Claude", h("span", { class: "when" }, "thinking…")), toolsEl, textEl);
  $(".entries", el).append(pending);
  pending.scrollIntoView({ block: "nearest" });

  let buf = "";
  let raf = 0;
  const paint = () => { raf = 0; textEl.innerHTML = markdown(buf); };

  try {
    const res = await api("POST", `/api/threads/${id}/ask`, { question });
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let pendingData = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      pendingData += dec.decode(value, { stream: true });
      let k;
      while ((k = pendingData.indexOf("\n\n")) >= 0) {
        const chunk = pendingData.slice(0, k);
        pendingData = pendingData.slice(k + 2);
        if (!chunk.startsWith("data: ")) continue;
        const ev = JSON.parse(chunk.slice(6));
        if (ev.type === "text") {
          buf += ev.data;
          $(".when", pending).textContent = "answering…";
          if (!raf) raf = requestAnimationFrame(paint);
        } else if (ev.type === "tool") {
          toolsEl.append(h("div", {}, ev.data));
          $(".when", pending).textContent = "checking the repo…";
        } else if (ev.type === "notice") {
          toolsEl.append(h("div", {}, ev.data));
        } else if (ev.type === "done" || ev.type === "error") {
          t.entries = t.entries.filter((e) => e.id !== "tmp");
          // Server saved the question too; refetch the thread to stay in sync.
          await syncThread(id);
          if (ev.type === "error") toast(ev.data.text);
        }
      }
    }
  } catch (err) {
    toast(`Request failed: ${err.message}`);
    await syncThread(id).catch(() => {});
  } finally {
    busy.delete(id);
    const cur = findThread(id);
    if (cur) renderThread(cur);
    renderSidebar();
  }
}

async function syncThread(id) {
  const st = await getJSON("/api/state");
  S.review = st.review;
  const t = findThread(id);
  if (t) renderThread(t);
}

// ------------------------------------------------------------------ actions

async function setReviewed(path, reviewed) {
  await postJSON("/api/reviewed", { path, reviewed });
  if (reviewed) S.review.reviewed[path] = Date.now() / 1000; else delete S.review.reviewed[path];
  const sec = fileEls.get(path);
  $(".fhead input[type=checkbox]", sec).checked = reviewed;
  if (reviewed) {
    toggleCollapse(sec, true);
    // Move on to the next unreviewed file.
    const next = S.files.find((f, i) => i > fileIndex(path) && !S.review.reviewed[f.path]);
    if (next) jumpToFile(next.path); else sec.scrollIntoView({ block: "start" });
  }
  renderSidebar();
  renderProgress();
}

function jumpToFile(path) {
  const sec = fileEls.get(path);
  if (!sec) return;
  sec.scrollIntoView({ block: "start" });
  document.querySelectorAll("aside a.active").forEach((a) => a.classList.remove("active"));
}

function findFile(path) {
  return S.files.find((f) => f.path === path) || S.files.find((f) => f.path.endsWith("/" + path));
}

function jumpToRange(path, side, start, end) {
  const f = findFile(path);
  if (!f) { toast(`${path} is not part of this diff`); return; }
  const sec = fileEls.get(f.path);
  toggleCollapse(sec, false);
  if (sec.classList.contains("view-structural")) setView(sec, "lines");
  const rows = rangeRows(sec, { side, start, end: end ?? start })
    || [rowFor(sec, side, start) || rowFor(sec, side === "new" ? "old" : "new", start)].filter(Boolean);
  if (!rows.length) { toast(`${f.path}:${start} is outside the diff hunks`); sec.scrollIntoView(); return; }
  rows[0].scrollIntoView({ block: "center" });
  rows.forEach((r) => r.classList.add("flash"));
  setTimeout(() => rows.forEach((r) => r.classList.remove("flash")), 1800);
}

function jumpToLine(path, line) {
  // Accept paths Claude shortened or prefixed differently.
  const f = S.files.find((f) => f.path === path) || S.files.find((f) => f.path.endsWith("/" + path));
  if (!f) { toast(`${path} is not part of this diff`); return; }
  const sec = fileEls.get(f.path);
  toggleCollapse(sec, false);
  const tr = rowFor(sec, "new", line) || rowFor(sec, "old", line);
  if (!tr) { toast(`Line ${line} of ${f.path} is outside the diff hunks`); sec.scrollIntoView(); return; }
  tr.scrollIntoView({ block: "center" });
  tr.classList.add("sel");
  setTimeout(() => { if (!selection || !selection.rows.includes(tr)) tr.classList.remove("sel"); }, 1500);
}

function currentFile() {
  const top = $("#main").getBoundingClientRect().top + 40;
  let cur = null;
  for (const [path, sec] of fileEls) {
    if (sec.getBoundingClientRect().top <= top) cur = path; else break;
  }
  return cur;
}

document.addEventListener("click", (e) => {
  const ref = e.target.closest(".ref");
  if (ref) jumpToLine(ref.dataset.path, Number(ref.dataset.line));
});

document.addEventListener("keydown", (e) => {
  if (e.target.closest("textarea, input") || e.ctrlKey || e.metaKey || e.altKey) return;
  const paths = S ? S.files.map((f) => f.path) : [];
  const cur = currentFile();
  const i = cur ? paths.indexOf(cur) : -1;
  if (e.key === "j" && i < paths.length - 1) jumpToFile(paths[i + 1]);
  else if (e.key === "k" && i > 0) jumpToFile(paths[i - 1]);
  else if (e.key === "v" && cur) setReviewed(cur, !S.review.reviewed[cur]);
  else if (e.key === "r") $("#btn-refresh").click();
  else if (e.key === "Escape") { closeComposer(); clearSelection(); }
});

$("#btn-refresh").addEventListener("click", async () => {
  if (busy.size) return toast("Wait for Claude to finish first");
  S = await postJSON("/api/refresh");
  renderAll();
  toast("Diff refreshed");
});

$("#btn-export").addEventListener("click", async () => {
  const md = await (await api("GET", "/api/export")).text();
  const a = h("a", { href: URL.createObjectURL(new Blob([md], { type: "text/markdown" })), download: "review.md" });
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
});

$("#hide-resolved").addEventListener("change", (e) => {
  document.body.classList.toggle("hide-resolved", e.target.checked);
});

// ------------------------------------------------------------------ syntax highlighting

async function applyHighlight(sec) {
  let hl;
  try {
    hl = await getJSON(`/api/highlight?path=${encodeURIComponent(sec.dataset.path)}`);
  } catch {
    return; // plain text is fine
  }
  for (const tr of sec._rows || []) {
    const ln = tr._line;
    const html = ln.kind === "-" ? hl.old?.[ln.old] : hl.new?.[ln.new];
    if (html == null) continue;
    const td = tr.lastElementChild;
    // Only swap in the highlighted version if it is the same text we rendered.
    const tmp = document.createElement("span");
    tmp.innerHTML = html;
    if (tmp.textContent === ln.text) td.innerHTML = html;
  }
}

const snippetCache = new Map();

async function highlightCodeBlocks(root) {
  for (const code of root.querySelectorAll("pre code[data-lang]")) {
    const key = code.dataset.lang + "\0" + code.textContent;
    let html = snippetCache.get(key);
    if (html === undefined) {
      try {
        html = (await postJSON("/api/highlight-snippet", { lang: code.dataset.lang, code: code.textContent })).html;
      } catch { html = null; }
      snippetCache.set(key, html);
    }
    if (html != null && code.isConnected) code.innerHTML = html;
  }
}

// ------------------------------------------------------------------ semantic: symbol outline

const SYM_ICON = { added: "+", removed: "−", modified: "~", renamed: "↪", whitespace: "≈" };
const SYM_LABEL = { added: "added", removed: "removed", modified: "modified", renamed: "renamed",
                    whitespace: "whitespace only" };
let OUTLINES = {};

async function loadOutlines() {
  try {
    OUTLINES = await getJSON("/api/symbols");
  } catch (err) {
    return; // the outline is a nicety; the diff works without it
  }
  for (const [path, sec] of fileEls) renderOutline(sec, OUTLINES[path]);
  renderSymbolSummary();
}

function symChip(path, c) {
  const removed = c.status === "removed";
  const line = removed ? c.old_start : c.new_start;
  const name = c.status === "renamed" ? `${c.renamed_from} → ${c.qualname}` : c.qualname;
  return h("button", {
    class: `sym ${c.status}`,
    title: `${c.kind} ${SYM_LABEL[c.status]} · ${removed ? "old " : ""}line ${line}`,
    style: c.depth ? `margin-left:${c.depth * 10}px` : null,
    onclick: () => jumpToRange(path, removed ? "old" : "new", line, removed ? c.old_end : c.new_end),
  }, h("span", { class: "icon" }, SYM_ICON[c.status]), " ", h("span", { class: "kind" }, c.kind), " ", name);
}

function renderOutline(sec, o) {
  const box = $(".outline", sec);
  if (!box) return;
  if (!o || !o.changes.length) {
    box.replaceChildren();
    if (o && o.language && !o.note) {
      box.append(h("div", { class: "outline-note" }, "No functions, classes or methods changed (top-level code only)."));
    }
    return;
  }
  const counts = {};
  for (const c of o.changes) counts[c.status] = (counts[c.status] || 0) + 1;
  box.replaceChildren(
    h("div", { class: "outline-head" }, "Symbols",
      Object.entries(counts).map(([k, n]) => h("span", { class: `sym-count ${k}` }, `${n} ${SYM_LABEL[k]}`))),
    h("div", { class: "outline-chips" }, o.changes.map((c) => symChip(sec.dataset.path, c))));
}

function renderSymbolSummary() {
  const box = $("#symbol-summary");
  if (!box) return;
  const rows = [];
  let total = 0;
  for (const f of S.files) {
    const o = OUTLINES[f.path];
    if (!o || !o.changes.length) continue;
    total += o.changes.length;
    rows.push(h("div", { class: "sum-file" },
      h("div", { class: "sum-path" }, f.path),
      h("div", { class: "outline-chips" }, o.changes.map((c) => symChip(f.path, c)))));
  }
  if (!total) { box.replaceChildren(); return; }
  box.replaceChildren(h("details", { class: "panel" },
    h("summary", {}, `Changed symbols (${total})`), rows));
}

// ------------------------------------------------------------------ semantic: structural view

function setView(sec, view) {
  toggleCollapse(sec, false);
  sec.classList.toggle("view-structural", view === "structural");
  sec.querySelectorAll(".view-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  if (view !== "structural") return;
  closeComposer();
  clearSelection();
  let box = $(".fstruct", sec);
  if (box && box.dataset.loaded) return;
  if (!box) { box = h("div", { class: "fstruct" }); $(".fbody", sec).append(box); }
  box.replaceChildren(h("div", { class: "empty" }, "Running difftastic…"));
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const width = Math.max(80, Math.floor((sec.clientWidth - 24) / 7.6));
  getJSON(`/api/structural?path=${encodeURIComponent(sec.dataset.path)}&width=${width}&bg=${dark ? "dark" : "light"}`)
    .then((r) => {
      if (r.error) { box.replaceChildren(h("div", { class: "empty" }, r.error)); return; }
      box.dataset.loaded = "1";
      const pre = h("pre", { class: "difft" });
      pre.innerHTML = r.html;
      box.replaceChildren(
        r.note ? h("div", { class: "struct-note" }, r.note) : null,
        h("div", { class: "struct-hint" }, "Structural view (difftastic). Switch to Lines to comment on specific lines."),
        pre);
    })
    .catch((err) => box.replaceChildren(h("div", { class: "empty" }, `Failed: ${err.message}`)));
}

// ------------------------------------------------------------------ semantic: walkthrough

let walkthroughBusy = false;

function renderWalkthrough() {
  const box = h("div", { id: "walkthrough", class: "panel walkthrough" });
  paintWalkthrough(box);
  return box;
}

function rangeLabel(r) {
  const span = r.start === r.end ? r.start : `${r.start}-${r.end}`;
  return `${r.path}:${span}${r.side === "old" ? " (old)" : ""}`;
}

function rangeChip(r) {
  return h("button", { class: "range", onclick: () => jumpToRange(r.path, r.side, r.start, r.end) }, rangeLabel(r));
}

function paintWalkthrough(box = $("#walkthrough")) {
  if (!box) return;
  const w = S.review.walkthrough;
  const gen = h("button", { class: "claude", disabled: walkthroughBusy, onclick: generateWalkthrough },
    walkthroughBusy ? "Generating…" : w ? "Regenerate" : "Generate walkthrough");
  if (!w) {
    box.replaceChildren(h("div", { class: "wt-head" },
      h("strong", {}, "Walkthrough"),
      h("span", { class: "hint" }, "Claude splits the change into logical steps, in a sensible reading order."),
      gen));
    return;
  }
  const done = w.steps.filter((s) => s.done).length;
  const stale = w.diff_hash !== S.diff_hash;
  box.replaceChildren(
    h("div", { class: "wt-head" },
      h("strong", {}, "Walkthrough"),
      h("span", { class: "hint" }, `${done}/${w.steps.length} steps read · by ${w.by || "Claude"}`),
      gen),
    stale ? h("div", { class: "struct-note" }, "The diff changed since this walkthrough was written; regenerate it to match.") : null,
    w.overview ? h("p", { class: "wt-overview", html: inline(w.overview) }) : null,
    h("ol", { class: "wt-steps" }, w.steps.map((st) => {
      const cb = h("input", { type: "checkbox", checked: st.done, title: "Mark as read" });
      cb.addEventListener("change", async () => {
        st.done = cb.checked;
        await postJSON("/api/walkthrough/step", { id: st.id, done: st.done });
        paintWalkthrough();
      });
      const summary = h("div", { class: "wt-summary" });
      summary.innerHTML = inline(st.summary);
      return h("li", { class: `wt-step${st.done ? " done" : ""}` },
        h("div", { class: "wt-title" }, cb, h("span", {}, st.title),
          h("span", { class: `risk ${st.risk}`, title: st.risk_reason || "" }, `${st.risk} risk`),
          h("button", { class: "ghost", title: "Open a thread about this step", onclick: () => askAboutStep(st) }, "Ask")),
        summary,
        st.risk_reason ? h("div", { class: "wt-risk" }, st.risk_reason) : null,
        h("div", { class: "wt-ranges" }, st.ranges.map(rangeChip)));
    })),
    w.uncovered && w.uncovered.length
      ? h("div", { class: "wt-uncovered" },
          h("strong", {}, "Not covered by any step: "), "review these yourself. ",
          h("div", { class: "wt-ranges" }, w.uncovered.map(rangeChip)))
      : null);
}

async function askAboutStep(st) {
  const ranges = st.ranges.map(rangeLabel).join(", ");
  const q = `About walkthrough step "${st.title}" (${ranges}): explain it in more detail, and check it for problems.`;
  const t = await createThread({ scope: "general" }, null);
  const list = $("#general-threads");
  const el = renderThread(t);
  list.append(el);
  el.scrollIntoView({ block: "nearest" });
  askThread(t.id, q);
}

async function generateWalkthrough() {
  if (walkthroughBusy) return;
  walkthroughBusy = true;
  paintWalkthrough();
  const box = $("#walkthrough");
  const log = h("div", { class: "live-tools" }, h("div", {}, "asking Claude…"));
  box.append(log);
  try {
    const res = await api("POST", "/api/walkthrough");
    await readSSE(res, (ev) => {
      if (ev.type === "tool" || ev.type === "notice") log.append(h("div", {}, ev.data));
      else if (ev.type === "progress") log.lastChild.textContent = `writing… (${ev.data} chars)`;
      else if (ev.type === "done") S.review.walkthrough = ev.data;
      else if (ev.type === "error") toast(typeof ev.data === "string" ? ev.data : ev.data.text);
    });
  } catch (err) {
    toast(`Walkthrough failed: ${err.message}`);
  } finally {
    walkthroughBusy = false;
    paintWalkthrough();
  }
}

async function readSSE(res, onEvent) {
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let k;
    while ((k = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, k);
      buf = buf.slice(k + 2);
      if (chunk.startsWith("data: ")) onEvent(JSON.parse(chunk.slice(6)));
    }
  }
}

load().catch((err) => {
  document.body.innerHTML = `<p style="padding:20px">Failed to load: ${esc(err.message)}</p>`;
});
