"use strict";

const transcript = document.getElementById("transcript");
const input = document.getElementById("input");
const sendBtn = document.getElementById("send-btn");
const connEl = document.getElementById("conn");
const cwdEl = document.getElementById("cwd");
const modelSelect = document.getElementById("model-select");
const thinkingSelect = document.getElementById("thinking-select");
const toolsEl = document.getElementById("tools");
const toolsBtn = document.getElementById("tools-btn");
const toolsPanel = document.getElementById("tools-panel");
const toolsFilter = document.getElementById("tools-filter");
const toolsCount = document.getElementById("tools-count");
const meterFill = document.getElementById("meter-fill");
const meterText = document.getElementById("meter-text");
const queuedEl = document.getElementById("queued");
const hintEl = document.getElementById("hint");
const stopBtn = document.getElementById("stop-btn");
const attachBtn = document.getElementById("attach-btn");
const fileInput = document.getElementById("file-input");
const attachmentsEl = document.getElementById("attachments");
const sessionsBtn = document.getElementById("sessions-btn");
const sessionsPanel = document.getElementById("sessions-panel");
const sessionsEl = document.getElementById("sessions");
const statsEl = document.getElementById("stats");

const state = {
  messages: [],
  nodes: new Map(),
  toolNodes: new Map(),
  callsById: new Map(),
  streaming: null,
  streamNode: null,
  running: false,
  lastEventId: null,
  meta: null,
};

let pinnedToBottom = true;
let pendingAttachments = [];
let commandsCache = null;
let completeItems = [];
let completeSelected = 0;
let completeOpen = false;

// ---------------------------------------------------------------- markdown

const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) => ESCAPES[c]);
}

function safeUrl(url) {
  const trimmed = String(url).trim();
  if (/^(https?:|mailto:|#|\/)/i.test(trimmed)) return trimmed;
  if (/^[\w.-]+(\.[a-z]{2,})(\/|$|:)/i.test(trimmed)) return "https://" + trimmed;
  return "#";
}

function linkUrl(url) {
  return escapeHtml(safeUrl(url));
}

function inline(text) {
  const codes = [];
  let out = escapeHtml(text).replace(/`([^`]+)`/g, (_, code) => {
    codes.push(code);
    return `\u0000${codes.length - 1}\u0000`;
  });
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => `<a href="${linkUrl(url)}" target="_blank" rel="noreferrer">${label}</a>`);
  out = out.replace(/(^|\s)(https?:\/\/[^\s<]+)/g, (_, before, url) => `${before}<a href="${linkUrl(url)}" target="_blank" rel="noreferrer">${url}</a>`);
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/__([^_]+)__/g, "<strong>$1</strong>");
  out = out.replace(/(^|[^\w*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
  out = out.replace(/\u0000(\d+)\u0000/g, (_, index) => `<code>${codes[Number(index)]}</code>`);
  return out;
}

function isBlockStart(line) {
  return /^```/.test(line) || /^#{1,6}\s/.test(line) || /^\s*>\s?/.test(line) || /^\s*([-*+]|\d+\.)\s+/.test(line);
}

function renderList(lines, start) {
  const items = [];
  let index = start;
  let indent = (lines[index].match(/^\s*/)[0]).length;
  while (index < lines.length) {
    const line = lines[index];
    const currentIndent = (line.match(/^\s*/)[0]).length;
    const match = line.match(/^\s*([-*+]|\d+\.)\s+(.*)$/);
    if (!match || currentIndent < indent) break;
    if (currentIndent > indent) {
      const nested = renderList(lines, index);
      if (items.length && nested.lines.length) {
        items[items.length - 1].html += nested.html;
        index = nested.next;
        continue;
      }
      index = nested.next;
      continue;
    }
    index += 1;
    let html = inline(match[2]);
    while (index < lines.length && lines[index].trim() && !isBlockStart(lines[index]) && (lines[index].match(/^\s*/)[0]).length > indent) {
      html += "<br>" + inline(lines[index].trim());
      index += 1;
    }
    items.push({ html });
    if (index < lines.length && !/^\s*([-*+]|\d+\.)\s+/.test(lines[index]) && lines[index].trim() && (lines[index].match(/^\s*/)[0]).length >= indent) {
      // continuation lines that sit at the same indent belong to the previous item
      if (!isBlockStart(lines[index])) {
        items[items.length - 1].html += "<br>" + inline(lines[index].trim());
        index += 1;
      }
    }
  }
  const ordered = /^\s*\d+\./.test(lines[start]);
  const tag = ordered ? "ol" : "ul";
  return { html: `<${tag}>${items.map((item) => `<li>${item.html}</li>`).join("")}</${tag}>`, next: index };
}

function renderMarkdown(source) {
  const lines = String(source ?? "").split("\n");
  let html = "";
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }
    let match;
    if ((match = line.match(/^```(\S*)\s*$/))) {
      const buffer = [];
      index += 1;
      while (index < lines.length && !/^```\s*$/.test(lines[index])) {
        buffer.push(lines[index]);
        index += 1;
      }
      index += 1;
      const language = match[1] ? ` class="language-${escapeHtml(match[1])}"` : "";
      html += `<pre class="code"><code${language}>${escapeHtml(buffer.join("\n"))}</code></pre>`;
      continue;
    }
    if ((match = line.match(/^(#{1,6})\s+(.*)$/))) {
      const level = match[1].length;
      html += `<h${level}>${inline(match[2])}</h${level}>`;
      index += 1;
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      const buffer = [];
      while (index < lines.length && /^\s*>\s?/.test(lines[index])) {
        buffer.push(lines[index].replace(/^\s*>\s?/, ""));
        index += 1;
      }
      html += `<blockquote>${renderMarkdown(buffer.join("\n"))}</blockquote>`;
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line) && index + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[index + 1])) {
      const rows = [line, lines[index + 1].replace(/[^|-\s:]/g, "")];
      index += 2;
      while (index < lines.length && /^\s*\|.*\|\s*$/.test(lines[index])) {
        rows.push(lines[index]);
        index += 1;
      }
      const cells = (row) => row.replace(/^\s*\||\|\s*$/g, "").split("|").map((cell) => inline(cell.trim()));
      const [head, , ...body] = rows.map(cells);
      html += `<table><thead><tr>${head.map((c) => `<th>${c}</th>`).join("")}</tr></thead><tbody>${body
        .map((row) => `<tr>${row.map((c) => `<td>${c}</td>`).join("")}</tr>`)
        .join("")}</tbody></table>`;
      continue;
    }
    if (/^\s*([-*+]|\d+\.)\s+/.test(line)) {
      const list = renderList(lines, index);
      html += list.html;
      index = list.next;
      continue;
    }
    const buffer = [];
    while (index < lines.length && lines[index].trim() && !isBlockStart(lines[index])) {
      buffer.push(lines[index]);
      index += 1;
    }
    html += `<p>${inline(buffer.join("\n")).replace(/\n/g, "<br>")}</p>`;
  }
  return html;
}

// ---------------------------------------------------------------- helpers

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function contentBlocks(content) {
  if (content === undefined || content === null) return [];
  if (typeof content === "string") return [{ type: "text", text: content }];
  return Array.isArray(content) ? content : [content];
}

function blocksText(blocks) {
  return blocks
    .map((block) => (block.type === "text" ? block.text : block.type === "thinking" ? block.thinking : ""))
    .filter(Boolean)
    .join("\n");
}

function toolTarget(name, args) {
  const candidates = ["path", "file_path", "filePath", "pattern", "command", "query", "target", "url"];
  for (const key of candidates) {
    if (args && typeof args[key] === "string" && args[key]) return args[key];
  }
  if (args && typeof args === "object") {
    const first = Object.values(args).find((value) => typeof value === "string" && value);
    if (first) return first;
  }
  return "";
}

function formatJson(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function scrollIfPinned() {
  if (pinnedToBottom) transcript.scrollTop = transcript.scrollHeight;
}

transcript.addEventListener("scroll", () => {
  const distance = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight;
  pinnedToBottom = distance < 60;
});

// ---------------------------------------------------------------- rendering

function renderThinking(text, active) {
  const details = el("details", active ? "thinking active" : "thinking");
  details.appendChild(el("summary", null, "thinking"));
  const body = el("div");
  body.textContent = text;
  details.appendChild(body);
  return details;
}

function highlightIn(root) {
  if (!window.hljs) return;
  for (const code of root.querySelectorAll("pre.code code")) {
    if (code.dataset.hljs) continue;
    code.dataset.hljs = "1";
    try {
      window.hljs.highlightElement(code);
    } catch {
      /* leave the block plain */
    }
  }
}

function renderImage(block) {
  const image = el("img", "attach");
  image.src = `data:${block.mimeType || "image/png"};base64,${block.data}`;
  image.alt = "image";
  return image;
}

function toolPane(label, text) {
  const pane = el("div");
  pane.appendChild(el("div", "label", label));
  const pre = el("pre", "result-text");
  pre.textContent = text;
  pane.appendChild(pre);
  return pane;
}

let toolTimer = null;

function toolElapsed(call) {
  if (call.startedAt === undefined) return "…";
  return `${((performance.now() - call.startedAt) / 1000).toFixed(1)}s`;
}

function startToolTimer() {
  if (toolTimer) return;
  toolTimer = setInterval(() => {
    let any = false;
    for (const [id, call] of state.callsById) {
      if (!call.running) continue;
      any = true;
      const node = state.toolNodes.get(id);
      const status = node && node.querySelector(".status");
      if (status) status.textContent = toolElapsed(call);
    }
    if (!any && toolTimer) {
      clearInterval(toolTimer);
      toolTimer = null;
    }
  }, 100);
}
function refreshToolNode(node, call) {
  const status = node.querySelector(".status");
  const pane = node.querySelector(".pane");
  pane.replaceChildren();
  if (call.arguments !== undefined && call.arguments !== null) {
    pane.appendChild(toolPane("arguments", formatJson(call.arguments)));
  }
  if (call.partialText) pane.appendChild(toolPane("partial", call.partialText));
  if (call.resultText !== undefined) {
    pane.appendChild(toolPane(call.isError ? "error" : "result", call.resultText));
  }
  node.classList.toggle("running", Boolean(call.running));
  node.classList.toggle("failed", Boolean(call.isError));
  if (call.running && call.startedAt === undefined) {
    call.startedAt = performance.now();
    startToolTimer();
  }
  if (status) {
    status.textContent = call.running ? toolElapsed(call) : call.isError ? "failed" : call.durationMs ? `${call.durationMs} ms` : "done";
    status.classList.toggle("pulse", Boolean(call.running));
  }
  const preview = node.querySelector(".preview");
  if (preview) {
    preview.replaceChildren();
    for (const block of (call.images || []).slice(0, 3)) {
      const thumb = el("img");
      thumb.src = `data:${block.mimeType || "image/png"};base64,${block.data}`;
      thumb.alt = "attachment";
      preview.appendChild(thumb);
    }
  }
  if (call.images && call.images.length) {
    for (const block of call.images) pane.appendChild(renderImage(block));
  }
}

function renderToolCall(call) {
  const node = el("details", "tool");
  node.dataset.callId = call.id || "";
  const summary = el("summary");
  summary.appendChild(el("span", "name", call.name || "tool"));
  const target = toolTarget(call.name, call.arguments);
  if (target) summary.appendChild(el("span", "target", target));
  summary.appendChild(el("span", "preview"));
  summary.appendChild(el("span", "status", ""));
  node.appendChild(summary);
  node.appendChild(el("div", "pane"));
  state.toolNodes.set(call.id, node);
  refreshToolNode(node, call);
  return node;
}

function messageKey(message, index) {
  return `${message.role}:${message.timestamp || 0}:${index}`;
}

function renderMessage(message, index) {
  const role = message.role;
  const node = el("div", `msg ${role}`);
  node.dataset.key = messageKey(message, index);
  const blocks = contentBlocks(message.content);

  if (role === "toolResult") {
    const call = state.callsById.get(message.toolCallId);
    if (call) {
      call.resultText = blocksText(blocks);
      call.isError = Boolean(message.isError);
      call.durationMs = message.durationMs;
      call.images = blocks.filter((block) => block.type === "image");
      const toolNode = state.toolNodes.get(message.toolCallId);
      if (toolNode) {
        refreshToolNode(toolNode, call);
        return null;
      }
    }
    node.appendChild(toolPane(message.isError ? "error" : "result", blocksText(blocks)));
    return node;
  }


  const body = el("div", "body");
  for (const block of blocks) {
    if (block.type === "text") {
      const div = el("div");
      div.innerHTML = renderMarkdown(block.text);
      body.appendChild(div);
    } else if (block.type === "thinking") {
      if (block.thinking) body.appendChild(renderThinking(block.thinking));
    } else if (block.type === "image") {
      body.appendChild(renderImage(block));
    } else if (block.type === "toolCall") {
      state.callsById.set(block.id, { id: block.id, name: block.name, arguments: block.arguments });
      body.appendChild(renderToolCall(state.callsById.get(block.id)));
    }
  }
  if (role === "assistant" && message.errorMessage) {
    node.classList.add("error");
    const div = el("div");
    div.textContent = message.errorMessage;
    body.appendChild(div);
  }
  node.appendChild(body);
  highlightIn(node);
  return node;
}

function rebuildTranscript(messages) {
  transcript.replaceChildren();
  state.nodes.clear();
  state.toolNodes.clear();
  state.callsById.clear();
  messages.forEach((message, index) => {
    const node = renderMessage(message, index);
    if (node) {
      transcript.appendChild(node);
      state.nodes.set(messageKey(message, index), node);
    }
  });
  if (state.streaming) renderStreaming();
  scrollIfPinned();
}

function appendMessage(message, index) {
  const node = renderMessage(message, index);
  if (!node) return;
  const key = messageKey(message, index);
  if (state.nodes.has(key)) state.nodes.get(key).replaceWith(node);
  else transcript.appendChild(node);
  state.nodes.set(key, node);
  scrollIfPinned();
}

function renderStreaming() {
  const message = state.streaming;
  if (!message) {
    if (state.streamNode) state.streamNode.remove();
    state.streamNode = null;
    return;
  }
  const blocks = contentBlocks(message.content);
  let html = "";
  for (const [blockIndex, block] of blocks.entries()) {
    if (block.type === "text") html += renderMarkdown(block.text);
    else if (block.type === "thinking" && block.thinking) html += renderThinking(block.thinking, blockIndex === blocks.length - 1).outerHTML;
    else if (block.type === "image") html += renderImage(block).outerHTML;
    else if (block.type === "toolCall") {
      state.callsById.set(block.id, { id: block.id, name: block.name, arguments: block.arguments, running: true });
      html += renderToolCall(state.callsById.get(block.id)).outerHTML;
    }
  }
  if (!state.streamNode) {
    state.streamNode = el("div", "msg assistant");
    transcript.appendChild(state.streamNode);
  }
  const body = state.streamNode.querySelector(".body") || el("div", "body caret");
  body.className = "body caret";
  body.innerHTML = html;
  if (!body.parentElement) state.streamNode.appendChild(body);
  scrollIfPinned();
}

// ---------------------------------------------------------------- api

async function apiGet(path) {
  return request(path, "GET");
}

async function apiPost(path, body) {
  return request(path, "POST", body ?? {});
}

async function request(path, method, body) {
  const response = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: method === "GET" ? undefined : JSON.stringify(body ?? {}),
  });
  const payload = await response.json().catch(() => ({ ok: false, error: "bad response" }));
  if (!response.ok && payload && payload.error) throw new Error(payload.error);
  return payload;
}

async function loadState() {
  const snapshot = await apiGet("/api/state");
  state.meta = snapshot;
  state.messages = snapshot.messages || [];
  state.running = Boolean(snapshot.running);
  state.streaming = snapshot.streaming || null;
  rebuildTranscript(state.messages);
  renderMeta(snapshot);
  renderQueued(snapshot.queued || []);
  renderRunning();
  if (state.running) startProgressTimer();
  else stopProgressTimer();
}

function renderMeta(snapshot) {
  cwdEl.textContent = snapshot.cwd || "";
  cwdEl.title = snapshot.sessionFile ? `${snapshot.cwd}\n${snapshot.sessionFile}` : snapshot.cwd || "";
  const dirSegments = (snapshot.cwd || "").split("/").filter(Boolean);
  document.title = dirSegments.length ? `τ · ${dirSegments[dirSegments.length - 1]}` : "τ";

  const models = snapshot.models || [];
  modelSelect.replaceChildren();
  const current = snapshot.model;
  const seen = new Set();
  for (const entry of models) {
    if (seen.has(entry.label)) continue;
    seen.add(entry.label);
    const option = el("option", null, entry.label);
    option.value = entry.label;
    modelSelect.appendChild(option);
  }
  if (current && !seen.has(current.label)) {
    const option = el("option", null, current.label);
    option.value = current.label;
    modelSelect.insertBefore(option, modelSelect.firstChild);
  }
  if (current) modelSelect.value = current.label;

  const thinking = snapshot.thinking || { current: "off", levels: ["off"] };
  thinkingSelect.replaceChildren();
  for (const level of thinking.levels) {
    const option = el("option", null, level);
    option.value = level;
    thinkingSelect.appendChild(option);
  }
  thinkingSelect.value = thinking.current;
  const knownLevels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];
  input.dataset.thinking = knownLevels.includes(thinking.current) ? thinking.current : "off";

  renderTools(snapshot.tools || { active: [], available: [] });

  const context = snapshot.context || {};
  const tokens = context.tokens || 0;
  const window_ = context.contextWindow || 0;
  meterText.textContent = window_ ? `${Math.round(tokens / 1000)}k / ${Math.round(window_ / 1000)}k` : `${tokens} tok`;
  meterFill.style.width = window_ ? `${Math.min(100, (tokens / window_) * 100)}%` : "0%";
}

function renderTools(tools) {
  const active = new Set(tools.active || []);
  const filter = toolsFilter.value.trim().toLowerCase();
  toolsEl.replaceChildren();
  for (const name of tools.available || []) {
    if (filter && !name.toLowerCase().includes(filter)) continue;
    const chip = el("button", "chip" + (active.has(name) ? " on" : ""), name);
    chip.addEventListener("click", () => toggleTool(name));
    toolsEl.appendChild(chip);
  }
  toolsCount.textContent = `${active.size}/${(tools.available || []).length}`;
}

function renderQueued(queued) {
  if (!queued.length) {
    queuedEl.classList.add("hidden");
    queuedEl.replaceChildren();
    return;
  }
  queuedEl.classList.remove("hidden");
  queuedEl.replaceChildren();
  for (const item of queued) {
    const line = el("div");
    line.appendChild(el("b", null, `${item.kind}: `));
    line.appendChild(document.createTextNode(item.text));
    queuedEl.appendChild(line);
  }
}

function renderRunning() {
  sendBtn.textContent = state.running ? "queue" : "send";
  stopBtn.disabled = !state.running;
  hintEl.textContent = state.running
    ? "running — Enter queues a steering message, stop or Esc interrupts"
    : "/new, /compact, /abort, /reload and /help work here too";
}



// ---------------------------------------------------------------- attachments

function renderAttachments() {
  if (!pendingAttachments.length) {
    attachmentsEl.classList.add("hidden");
    attachmentsEl.replaceChildren();
    return;
  }
  attachmentsEl.classList.remove("hidden");
  attachmentsEl.replaceChildren();
  pendingAttachments.forEach((attachment, index) => {
    const chip = el("div", "attachment");
    const image = el("img");
    image.src = `data:${attachment.mimeType};base64,${attachment.data}`;
    image.alt = attachment.name || "image";
    chip.appendChild(image);
    chip.appendChild(el("span", "name", attachment.name || "image"));
    const remove = el("button", "remove", "×");
    remove.title = "Remove attachment";
    remove.addEventListener("click", () => {
      pendingAttachments.splice(index, 1);
      renderAttachments();
    });
    chip.appendChild(remove);
    attachmentsEl.appendChild(chip);
  });
}

function addImageFiles(files) {
  const images = Array.from(files || []).filter((file) => file.type.startsWith("image/"));
  if (!images.length) {
    hintEl.textContent = "only image files can be attached";
    return;
  }
  for (const file of images) {
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = String(reader.result || "");
      const comma = dataUrl.indexOf(",");
      if (comma < 0) return;
      pendingAttachments.push({ name: file.name || "image", mimeType: file.type, data: dataUrl.slice(comma + 1) });
      renderAttachments();
    };
    reader.readAsDataURL(file);
  }
}

function clearAttachments() {
  pendingAttachments = [];
  renderAttachments();
}

// ---------------------------------------------------------------- sessions

function setSessionsPanel(open) {
  sessionsPanel.classList.toggle("hidden", !open);
  if (open) loadSessions();
}

async function loadSessions() {
  let payload;
  try {
    payload = await apiGet("/api/sessions");
  } catch (error) {
    hintEl.textContent = String(error.message || error);
    return;
  }
  renderSessions(payload);
}

function formatWhen(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const days = Math.floor((Date.now() - date.getTime()) / 86400000);
  if (days <= 0) return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (days === 1) return "yesterday";
  if (days < 7) return `${days} days ago`;
  return date.toLocaleDateString();
}

function renderSessions(payload) {
  sessionsEl.replaceChildren();
  const fresh = el("button", "session-row new", "+ new session");
  fresh.addEventListener("click", () => switchSession(null));
  sessionsEl.appendChild(fresh);
  for (const item of payload.sessions || []) {
    const row = el("button", "session-row" + (item.path === payload.current ? " current" : ""));
    const title = el("div", "title", item.name || item.firstMessage || "(untitled)");
    const meta = el("div", "meta", [formatWhen(item.modified), `${item.messageCount} msgs`].filter(Boolean).join(" · "));
    row.appendChild(title);
    row.appendChild(meta);
    row.addEventListener("click", () => switchSession(item.path));
    sessionsEl.appendChild(row);
  }
}

async function switchSession(path) {
  setSessionsPanel(false);
  hintEl.textContent = "switching session…";
  try {
    await apiPost("/api/session", { path });
    commandsCache = null;
    await loadState();
    hintEl.textContent = "";
  } catch (error) {
    hintEl.textContent = String(error.message || error);
  }
}
// ---------------------------------------------------------------- completion

const completeEl = document.getElementById("complete");

let completeRequest = 0;

function closeComplete() {
  completeRequest += 1;
  completeOpen = false;
  completeItems = [];
  completeSelected = 0;
  renderCompleteMenu();
}

async function ensureCommands() {
  if (commandsCache) return commandsCache;
  try {
    const payload = await apiGet("/api/commands");
    commandsCache = payload.commands || [];
  } catch {
    commandsCache = [];
  }
  return commandsCache;
}

function completeToken() {
  const match = input.value.match(/^\/(\S*)$/);
  if (!match || match[1].includes("/")) return null;
  return match[1];
}

function pathToken() {
  const parts = input.value.split(/\s+/);
  const token = parts[parts.length - 1];
  if (!token || completeToken() !== null) return null;
  if (!token.includes("/") && !token.startsWith("~")) return null;
  return token;
}

function pathHead(token) {
  if (token === "~") return "~/";
  if (token === "." || token === "..") return `${token}/`;
  const index = token.lastIndexOf("/");
  return index < 0 ? "" : token.slice(0, index + 1);
}

function fuzzyMatches(items, token) {
  const lowered = token.toLowerCase();
  const scored = [];
  for (const item of items) {
    const hay = item.name.slice(1).toLowerCase();
    let pos = 0;
    let score = 0;
    let ok = true;
    for (const ch of lowered) {
      const idx = hay.indexOf(ch, pos);
      if (idx < 0) {
        ok = false;
        break;
      }
      score += idx - pos;
      pos = idx + 1;
    }
    if (ok) scored.push([score, item]);
  }
  scored.sort((a, b) => a[0] - b[0]);
  return scored.slice(0, 10).map((entry) => entry[1]);
}

function refreshComplete() {
  const token = completeToken();
  if (token !== null) {
    refreshCommandComplete(token);
    return;
  }
  const path = pathToken();
  if (path !== null) {
    refreshPathComplete(path);
    return;
  }
  closeComplete();
}

function refreshCommandComplete(token) {
  const sequence = ++completeRequest;
  ensureCommands().then((commands) => {
    if (sequence !== completeRequest) return;
    const candidates = commands.filter((item) => item.name.slice(1).startsWith(token));
    const matches = candidates.length ? candidates : fuzzyMatches(commands, token);
    completeItems = matches.map((item) => ({ name: item.name, description: item.description, insert: item.name }));
    completeSelected = 0;
    completeOpen = completeItems.length > 0;
    renderCompleteMenu();
  });
}

function refreshPathComplete(token) {
  const sequence = ++completeRequest;
  apiGet(`/api/complete?path=${encodeURIComponent(token)}`)
    .then((payload) => {
      if (sequence !== completeRequest) return;
      const head = pathHead(token);
      completeItems = (payload.items || []).map((item) => ({
        name: `${item.name}${item.isDir ? "/" : ""}`,
        description: item.isDir ? "directory" : "",
        insert: head + item.name + (item.isDir ? "/" : " "),
      }));
      completeSelected = 0;
      completeOpen = completeItems.length > 0;
      renderCompleteMenu();
    })
    .catch(() => {});
}

function renderCompleteMenu() {
  if (!completeOpen || !completeItems.length) {
    completeEl.classList.add("hidden");
    completeEl.replaceChildren();
    return;
  }
  completeEl.classList.remove("hidden");
  completeEl.replaceChildren();
  completeItems.forEach((item, index) => {
    const row = el("button", "complete-row" + (index === completeSelected ? " selected" : ""));
    row.appendChild(el("span", "name", item.name));
    if (item.description) row.appendChild(el("span", "desc", item.description));
    row.addEventListener("mousedown", (event) => {
      event.preventDefault();
      completeSelected = index;
      applyCompletion(false);
    });
    completeEl.appendChild(row);
  });
}

function applyCompletion(send) {
  const item = completeItems[completeSelected];
  if (!item) return;
  const suffix = item.insert.endsWith("/") ? "" : " ";
  input.value = send ? item.insert : `${item.insert.trimEnd()}${suffix}`;
  closeComplete();
  autoGrow();
  if (send) sendMessage();
  else input.focus();
}
// ---------------------------------------------------------------- run stats

let runStartedAt = null;
let progressTimer = null;
let lastProgress = {};

function formatTokens(count) {
  return count >= 1000 ? `${(count / 1000).toFixed(1)}k` : String(count);
}


function statsText() {
  const snap = lastProgress;
  const parts = [];
  if (runStartedAt !== null) parts.push(`${((performance.now() - runStartedAt) / 1000).toFixed(1)}s`);
  if (snap.phase === "requesting") parts.push("connecting");
  else if (snap.phase === "sending") parts.push("uploading");
  else if (snap.phase === "receiving") {
    if (snap.tokens) parts.push(`↓ ${formatTokens(snap.tokens)} tok @ ${Math.round(snap.tokenRate || 0)} tok/s`);
    else parts.push("waiting for first token");
  } else if (runStartedAt !== null) parts.push("working");
  return parts.join(" · ");
}

function updateStats() {
  const text = statsText();
  statsEl.classList.toggle("hidden", !text);
  statsEl.textContent = text;
}

async function tickProgress() {
  try {
    const payload = await apiGet("/api/progress");
    lastProgress = payload.progress || {};
  } catch {
    return;
  }
  updateStats();
}

function startProgressTimer() {
  if (runStartedAt === null) runStartedAt = performance.now();
  if (progressTimer) return;
  progressTimer = setInterval(tickProgress, 250);
  tickProgress();
}

function stopProgressTimer() {
  runStartedAt = null;
  lastProgress = {};
  if (progressTimer) {
    clearInterval(progressTimer);
    progressTimer = null;
  }
  updateStats();
}

// ---------------------------------------------------------------- actions

async function toggleTool(name) {
  const tools = state.meta?.tools || { active: [], available: [] };
  const active = new Set(tools.active || []);
  if (active.has(name)) active.delete(name);
  else active.add(name);
  try {
    await apiPost("/api/tools", { tools: [...active] });
    state.meta.tools = { ...(state.meta.tools || {}), active: [...active] };
    renderTools(state.meta.tools);
  } catch (error) {
    hintEl.textContent = String(error.message || error);
  }
}

async function sendMessage() {
  const text = input.value.trim();
  const attachments = pendingAttachments.slice();
  if (!text && !attachments.length) return;
  const command = !attachments.length && text.startsWith("/") ? text.slice(1).split(/\s+/) : null;
  if (command) {
    input.value = "";
    autoGrow();
    await runCommand(command[0], command.slice(1).join(" "));
    return;
  }
  input.value = "";
  autoGrow();
  closeComplete();
  clearAttachments();
  const mode = state.running ? "steer" : "prompt";
  try {
    await apiPost("/api/prompt", { text, mode, images: attachments });
    if (mode === "prompt") {
      state.running = true;
      renderRunning();
    }
  } catch (error) {
    pendingAttachments = attachments;
    renderAttachments();
    hintEl.textContent = String(error.message || error);
  }
}

async function runCommand(name, rest) {
  if (name === "abort") return apiPost("/api/abort");
  if (name === "reload") return loadState();
  if (name === "new") return switchSession(null);
  if (name === "compact") {
    await apiPost("/api/compact", { instructions: rest || undefined });
    hintEl.textContent = "compacting…";
    return undefined;
  }
  if (name === "help") {
    hintEl.textContent = "/new · /compact [instructions] · /abort · /reload";
    return undefined;
  }
  hintEl.textContent = `unknown command: /${name}`;
  return undefined;
}

function autoGrow() {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, window.innerHeight * 0.4)}px`;
}

// ---------------------------------------------------------------- events

function handleEvent(event) {
  switch (event.type) {
    case "message_start":
    case "message_end": {
      const message = event.message;
      if (!message) break;
      // The per-turn system patch is transcript bookkeeping, not something to read.
      if (message.role === "system") break;
      state.streaming = null;
      renderStreaming();
      if (event.type === "message_end") appendMessage(message, state.messages.length);
      break;
    }
    case "message_update":
      state.streaming = event.message;
      renderStreaming();
      break;
    case "tool_execution_start": {
      const call = state.callsById.get(event.toolCallId) || { id: event.toolCallId, name: event.toolName, arguments: event.args };
      call.running = true;
      call.arguments = event.args ?? call.arguments;
      state.callsById.set(event.toolCallId, call);
      const node = state.toolNodes.get(event.toolCallId);
      if (node) refreshToolNode(node, call);
      else appendToolCallNow(call);
      scrollIfPinned();
      break;
    }
    case "tool_execution_update": {
      const call = state.callsById.get(event.toolCallId);
      if (!call) break;
      call.partialText = blocksText(contentBlocks(event.partialResult?.content ?? event.partialResult ?? []));
      const node = state.toolNodes.get(event.toolCallId);
      if (node) refreshToolNode(node, call);
      break;
    }
    case "tool_execution_end": {
      const call = state.callsById.get(event.toolCallId) || { id: event.toolCallId, name: event.toolName };
      call.running = false;
      call.resultText = blocksText(contentBlocks(event.result?.content ?? []));
      call.isError = Boolean(event.isError);
      call.durationMs = event.durationMs;
      call.images = contentBlocks(event.result?.content ?? []).filter((block) => block.type === "image");
      state.callsById.set(event.toolCallId, call);
      const node = state.toolNodes.get(event.toolCallId);
      if (node) refreshToolNode(node, call);
      break;
    }
    case "agent_end":
      state.running = false;
      state.streaming = null;
      renderStreaming();
      renderRunning();
      stopProgressTimer();
      break;
    case "agent_start":
      state.running = true;
      renderRunning();
      startProgressTimer();
      break;
    case "meta":
      if (!event.meta) break;
      state.meta = event.meta;
      renderMeta(event.meta);
      renderQueued(event.meta.queued || []);
      break;
    case "queued":
      loadState();
      break;
    case "state":
      loadState();
      break;
    case "error":
      appendSystemError(event.message);
      break;
    default:
      break;
  }
}

function appendToolCallNow(call) {
  const node = renderToolCall(call);
  transcript.appendChild(node);
  scrollIfPinned();
}

function appendSystemError(message) {
  const node = el("div", "msg error");
  node.appendChild(el("div", "who", "error"));
  const body = el("div", "body");
  body.textContent = String(message);
  node.appendChild(body);
  transcript.appendChild(node);
  scrollIfPinned();
}

function setConnection(kind, text) {
  connEl.className = `conn ${kind}`;
  connEl.textContent = text;
}

function openStream() {
  const url = state.lastEventId ? `/api/events?lastEventId=${state.lastEventId}` : "/api/events";
  const source = new EventSource(url);
  source.onopen = () => setConnection("live", "live");
  source.onerror = () => {
    setConnection("down", "reconnecting…");
    source.close();
    setTimeout(openStream, 1000);
  };
  source.addEventListener("agent", (message) => {
    if (message.lastEventId) state.lastEventId = Number(message.lastEventId);
    let event;
    try {
      event = JSON.parse(message.data);
    } catch {
      return;
    }
    handleEvent(event);
  });
}

// ---------------------------------------------------------------- wiring

sendBtn.addEventListener("click", sendMessage);

input.addEventListener("keydown", (event) => {
  if (completeOpen) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const delta = event.key === "ArrowDown" ? 1 : -1;
      completeSelected = (completeSelected + delta + completeItems.length) % completeItems.length;
      renderCompleteMenu();
      return;
    }
    if (event.key === "Tab") {
      event.preventDefault();
      applyCompletion(false);
      return;
    }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      applyCompletion(true);
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeComplete();
      return;
    }
  }
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    sendMessage();
  }
});

input.addEventListener("input", () => {
  autoGrow();
  refreshComplete();
});

attachBtn.addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", () => {
  addImageFiles(fileInput.files);
  fileInput.value = "";
});

input.addEventListener("paste", (event) => {
  const files = Array.from(event.clipboardData?.files || []).filter((file) => file.type.startsWith("image/"));
  if (files.length) {
    event.preventDefault();
    addImageFiles(files);
  }
});

const composer = document.getElementById("composer");
composer.addEventListener("dragover", (event) => {
  event.preventDefault();
  composer.classList.add("dragging");
});
composer.addEventListener("dragleave", () => composer.classList.remove("dragging"));
composer.addEventListener("drop", (event) => {
  event.preventDefault();
  composer.classList.remove("dragging");
  addImageFiles(event.dataTransfer?.files || []);
});

async function stopRun() {
  stopBtn.disabled = true;
  hintEl.textContent = "stopping…";
  try {
    await apiPost("/api/abort");
  } catch (error) {
    hintEl.textContent = String(error.message || error);
  }
}

function setToolsPanel(open) {
  toolsPanel.classList.toggle("hidden", !open);
  if (open) toolsFilter.focus();
}

toolsBtn.addEventListener("click", (event) => {
  event.stopPropagation();
  setToolsPanel(toolsPanel.classList.contains("hidden"));
});

sessionsBtn.addEventListener("click", (event) => {
  event.stopPropagation();
  setSessionsPanel(sessionsPanel.classList.contains("hidden"));
});

toolsFilter.addEventListener("input", () => renderTools(state.meta?.tools || { active: [], available: [] }));

document.addEventListener("click", (event) => {
  if (!document.getElementById("toolmenu").contains(event.target)) setToolsPanel(false);
  if (!document.getElementById("sessionmenu").contains(event.target)) setSessionsPanel(false);
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if (!toolsPanel.classList.contains("hidden")) {
    setToolsPanel(false);
    return;
  }
  if (!sessionsPanel.classList.contains("hidden")) {
    setSessionsPanel(false);
    return;
  }
  if (state.running) {
    event.preventDefault();
    stopRun();
  }
});

stopBtn.addEventListener("click", stopRun);

modelSelect.addEventListener("change", async () => {
  try {
    await apiPost("/api/model", { model: modelSelect.value, thinking: thinkingSelect.value });
    await loadState();
  } catch (error) {
    hintEl.textContent = String(error.message || error);
  }
});

thinkingSelect.addEventListener("change", async () => {
  try {
    await apiPost("/api/model", { thinking: thinkingSelect.value });
    await loadState();
  } catch (error) {
    hintEl.textContent = String(error.message || error);
  }
});

document.getElementById("compact-btn").addEventListener("click", () => runCommand("compact", ""));
document.getElementById("reload-btn").addEventListener("click", () => loadState());

openStream();
loadState().catch((error) => setConnection("down", String(error.message || error)));