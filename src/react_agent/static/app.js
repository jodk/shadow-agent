const form = document.querySelector("#chat-form");
const input = document.querySelector("#message-input");
const messages = document.querySelector("#messages");
// 保留欢迎区节点，切换、清空和新建会话时复用同一套内容与交互。
const welcome = document.querySelector(".welcome-state");
const sessionToggle = document.querySelector("#session-toggle");
const sendButton = document.querySelector("#send-button");
const stopButton = document.querySelector("#stop-button");
const clearButton = document.querySelector("#clear-button");
const newSessionButton = document.querySelector("#new-session-button");
const sessionList = document.querySelector("#session-list");
const sessionCount = document.querySelector("#session-count");
const conversationTitle = document.querySelector("#conversation-title");
const turnInputTokens = document.querySelector("#turn-input-tokens");
const turnOutputTokens = document.querySelector("#turn-output-tokens");
const turnTotalTokens = document.querySelector("#turn-total-tokens");
const sessionTotalTokens = document.querySelector("#session-total-tokens");
const usageSource = document.querySelector("#usage-source");
const permissionButton = document.querySelector("#permission-button");
const permissionMenu = document.querySelector("#permission-menu");
const sessionId = localStorage.getItem("react-agent-session") || crypto.randomUUID();
localStorage.setItem("react-agent-session", sessionId);

let controller = null;
let activeSessionId = sessionId;
let streamingAssistant = null;
let renderTimer = null;
let requestSequence = 0;
let viewSequence = 0;
let permissionMode = "full_access";
const approvalCards = new Map();
const emptyUsage = {
  prompt_tokens: 0,
  completion_tokens: 0,
  total_tokens: 0,
  estimated: false,
};

function cancelAssistantRender() {
  if (renderTimer !== null) {
    window.cancelAnimationFrame(renderTimer);
    renderTimer = null;
  }
}

function invalidateActiveRequest() {
  // 先使请求失效，再 abort。某些浏览器或代理会在 abort 后仍交付
  // 已经排队的 SSE 帧，旧帧不能再修改新会话的界面。
  requestSequence += 1;
  const currentController = controller;
  controller = null;
  currentController?.abort();
  cancelAssistantRender();
  streamingAssistant = null;
  sendButton.disabled = false;
  stopButton.hidden = true;
}

function isCurrentRequest(sequence, requestSessionId) {
  return (
    sequence === requestSequence &&
    requestSessionId === activeSessionId
  );
}

function updateUsage(usage, target) {
  const value = { ...emptyUsage, ...(usage || {}) };
  if (target === "turn") {
    turnInputTokens.textContent = value.prompt_tokens.toLocaleString();
    turnOutputTokens.textContent = value.completion_tokens.toLocaleString();
    turnTotalTokens.textContent = value.total_tokens.toLocaleString();
  } else {
    sessionTotalTokens.textContent = value.total_tokens.toLocaleString();
  }
  usageSource.textContent = value.estimated
    ? "Token 为估算值，模型服务未返回 usage"
    : "Token 来自模型 API usage";
}

function permissionLabel(mode) {
  return mode === "ask_for_approval" ? "Ask for approval" : "Full access";
}

function updatePermissionControl() {
  permissionButton.textContent = `权限：${permissionLabel(permissionMode)}`;
  permissionButton.setAttribute("aria-expanded", String(!permissionMenu.hidden));
  permissionMenu.querySelectorAll("[data-permission-mode]").forEach((button) => {
    button.classList.toggle(
      "selected",
      button.dataset.permissionMode === permissionMode,
    );
  });
}

async function loadPermissions(
  sessionIdForLoad = activeSessionId,
  sequence = viewSequence,
) {
  const response = await fetch(
    `/api/sessions/${encodeURIComponent(sessionIdForLoad)}/permissions`,
  );
  if (!response.ok) throw new Error(`Failed to load permissions: ${response.status}`);
  const data = await response.json();
  if (sequence !== viewSequence || sessionIdForLoad !== activeSessionId) return;
  permissionMode = data.permission_mode || "full_access";
  updatePermissionControl();
}

async function changePermissionMode(mode) {
  if (mode !== "full_access" && mode !== "ask_for_approval") return;
  const sessionIdForChange = activeSessionId;
  const sequence = viewSequence;
  const response = await fetch(
    `/api/sessions/${encodeURIComponent(sessionIdForChange)}/permissions`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ permission_mode: mode }),
    },
  );
  if (!response.ok) throw new Error(`Failed to change permissions: ${response.status}`);
  const data = await response.json();
  if (sequence !== viewSequence || sessionIdForChange !== activeSessionId) return;
  permissionMode = data.permission_mode || mode;
  permissionMenu.hidden = true;
  updatePermissionControl();
}

function clearEmptyState() {
  welcome.remove();
}

function normalizeAssistantMarkdown(source) {
  // 模型有时会把 LaTeX 定界符写成 JSON/文本转义后的形式，例如 "\["。
  // 这里只处理明确的公式定界符，不对普通反斜杠做全局替换，避免破坏代码路径。
  let text = String(source ?? "")
    .replace(/\\\r?\n/g, "\n")
    .replace(/\\\\\[/g, "\\[")
    .replace(/\\\\\]/g, "\\]")
    .replace(/\\\\\(/g, "\\(")
    .replace(/\\\\\)/g, "\\)");

  // 有些模型会输出单独的 [ ... ] 公式块。只有内容包含常见数学命令/
  // 运算符时才转换，普通说明文字仍然保持 Markdown 方括号。
  text = text.replace(
    /(^|\n)\[\s*([\s\S]*?)\s*\](?=\n|$)/g,
    (match, prefix, body) => {
      if (!/[=+\-*/^_]|\\(?:frac|boxed|sum|int|in|text|begin|left|right)/.test(body)) {
        return match;
      }
      return `${prefix}$$\n${body.trim()}\n$$`;
    },
  );
  return text;
}

function renderMarkdown(source) {
  const normalized = normalizeAssistantMarkdown(source);
  if (!window.marked || !window.DOMPurify) {
    return escapeHtml(normalized).replace(/\n/g, "<br>");
  }

  marked.setOptions({
    gfm: true,
    breaks: true,
  });
  const rawHtml = marked.parse(normalized);
  return DOMPurify.sanitize(rawHtml, {
    USE_PROFILES: { html: true },
    ADD_ATTR: ["target", "rel"],
  });
}

function renderMath(element) {
  if (!window.renderMathInElement) return;
  renderMathInElement(element, {
    delimiters: [
      { left: "$$", right: "$$", display: true },
      { left: "$", right: "$", display: false },
      { left: "\\(", right: "\\)", display: false },
      { left: "\\[", right: "\\]", display: true },
    ],
    throwOnError: false,
    strict: "ignore",
  });
}

function escapeHtml(value) {
  const element = document.createElement("div");
  element.textContent = value;
  return element.innerHTML;
}

function renderAssistantMessage(element, content) {
  element.dataset.rawContent = content;
  element.innerHTML = renderMarkdown(content);
  renderMath(element);
}

function scheduleAssistantRender() {
  if (!streamingAssistant || renderTimer !== null) return;
  // 流式输出可能每秒收到很多片段，使用 requestAnimationFrame 合并同一帧内
  // 的更新，既保持实时感，又避免每个 token 都触发完整 Markdown 解析。
  renderTimer = window.requestAnimationFrame(() => {
    renderTimer = null;
    if (streamingAssistant) {
      renderAssistantMessage(
        streamingAssistant,
        streamingAssistant.dataset.rawContent || "",
      );
      messages.scrollTop = messages.scrollHeight;
    }
  });
}

function appendMessage(role, content) {
  clearEmptyState();
  const row = document.createElement("div");
  row.className = `message-row ${role}`;
  const element = document.createElement("div");
  element.className = `message ${role}`;
  if (role === "assistant") {
    renderAssistantMessage(element, content);
  } else {
    element.textContent = content;
  }
  row.appendChild(element);
  messages.appendChild(row);
  messages.scrollTop = messages.scrollHeight;
  return element;
}

function appendAssistantDelta(content) {
  clearEmptyState();
  if (!streamingAssistant) {
    streamingAssistant = appendMessage("assistant", "");
  }
  streamingAssistant.dataset.rawContent =
    (streamingAssistant.dataset.rawContent || "") + content;
  scheduleAssistantRender();
  messages.scrollTop = messages.scrollHeight;
}

function appendTool(data, finished = false) {
  clearEmptyState();
  const row = document.createElement("div");
  row.className = "message-row tool";
  const element = document.createElement("details");
  element.className = "tool-event";
  element.open = !finished;
  const summary = document.createElement("summary");
  summary.textContent = `${finished ? "工具完成" : "调用工具"} · ${data.name}`;
  const body = document.createElement("pre");
  body.textContent = JSON.stringify(data, null, 2);
  element.append(summary, body);
  row.appendChild(element);
  messages.appendChild(row);
  messages.scrollTop = messages.scrollHeight;
}

function appendPlan(data) {
  clearEmptyState();
  const row = document.createElement("div");
  row.className = "message-row plan";
  const element = document.createElement("details");
  element.className = "tool-event";
  element.open = true;
  const summary = document.createElement("summary");
  const steps = Array.isArray(data?.steps) ? data.steps : [];
  summary.textContent = `执行计划 · ${steps.length} 步`;
  const list = document.createElement("ol");
  for (const step of steps) {
    const item = document.createElement("li");
    item.textContent = step;
    list.appendChild(item);
  }
  element.append(summary, list);
  row.appendChild(element);
  messages.appendChild(row);
  messages.scrollTop = messages.scrollHeight;
}

function appendApproval(data, ownerSessionId = activeSessionId) {
  clearEmptyState();
  const approvalId = data.approval_id;
  if (!approvalId || approvalCards.has(approvalId)) return;

  const row = document.createElement("div");
  row.className = "message-row approval-row";
  row.dataset.approvalId = approvalId;
  const card = document.createElement("div");
  card.className = "approval-card";

  const title = document.createElement("strong");
  title.textContent = `等待批准：${data.tool_name || "工具调用"}`;
  const detail = document.createElement("p");
  detail.textContent = "Agent 请求执行下面的工具调用。请确认参数后再决定。";
  const argumentsView = document.createElement("pre");
  argumentsView.textContent = JSON.stringify(data.arguments || {}, null, 2);

  const actions = document.createElement("div");
  actions.className = "approval-actions";
  const approveButton = document.createElement("button");
  approveButton.type = "button";
  approveButton.className = "approval-approve";
  approveButton.textContent = "批准";
  const rejectButton = document.createElement("button");
  rejectButton.type = "button";
  rejectButton.className = "approval-reject";
  rejectButton.textContent = "拒绝";
  actions.append(approveButton, rejectButton);

  card.append(title, detail, argumentsView, actions);
  row.appendChild(card);
  messages.appendChild(row);
  messages.scrollTop = messages.scrollHeight;
  approvalCards.set(approvalId, {
    row,
    card,
    title,
    actions,
    approveButton,
    rejectButton,
  });

  const decide = async (decision) => {
    approveButton.disabled = true;
    rejectButton.disabled = true;
    try {
      const response = await fetch(
        `/api/chat/approvals/${encodeURIComponent(approvalId)}/${decision}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: ownerSessionId }),
        },
      );
      if (!response.ok) {
        const message = await response.text();
        throw new Error(`${response.status} ${message}`);
      }
      resolveApproval(await response.json());
    } catch (error) {
      approveButton.disabled = false;
      rejectButton.disabled = false;
      detail.textContent = `审批失败：${error.message}`;
    }
  };
  approveButton.addEventListener("click", () => decide("approve"));
  rejectButton.addEventListener("click", () => decide("reject"));
}

function resolveApproval(data) {
  const item = approvalCards.get(data.approval_id);
  if (!item) return;
  item.title.textContent = `${data.status === "approved" ? "已批准" : "已拒绝"}：${data.tool_name || "工具调用"}`;
  item.card.classList.add(`approval-${data.status || "resolved"}`);
  item.actions.replaceChildren();
  messages.scrollTop = messages.scrollHeight;
}

function resetMessages() {
  approvalCards.clear();
  messages.replaceChildren(welcome);
  messages.scrollTop = 0;
}

function resetTurnUsage() {
  updateUsage(emptyUsage, "turn");
  usageSource.textContent = "等待第一轮对话";
}

function renderSessionList(sessions) {
  sessionList.replaceChildren();
  sessionCount.textContent = sessions.length.toLocaleString();
  if (!sessions.length) {
    const empty = document.createElement("div");
    empty.className = "session-empty";
    empty.textContent = "暂无会话";
    sessionList.appendChild(empty);
    return;
  }
  sessions.forEach((session) => {
    const item = document.createElement("div");
    item.className = `session-item${session.session_id === activeSessionId ? " active" : ""}`;
    item.dataset.sessionId = session.session_id;
    const selectButton = document.createElement("button");
    selectButton.type = "button";
    selectButton.className = "session-select";
    const title = document.createElement("strong");
    title.textContent = session.title || "新会话";
    const preview = document.createElement("span");
    preview.textContent = session.preview || "暂无消息";
    const total = document.createElement("small");
    total.textContent = `${session.usage.total_tokens.toLocaleString()} tokens`;
    selectButton.append(title, preview, total);
    selectButton.addEventListener("click", () => selectSession(session.session_id));

    const deleteButton = document.createElement("button");
    deleteButton.type = "button";
    deleteButton.className = "session-delete";
    deleteButton.title = "删除会话";
    deleteButton.setAttribute("aria-label", `删除会话：${session.title || "新会话"}`);
    deleteButton.textContent = "×";
    deleteButton.addEventListener("click", (event) => {
      event.stopPropagation();
      deleteSession(session.session_id);
    });

    item.append(selectButton, deleteButton);
    sessionList.appendChild(item);
    if (session.session_id === activeSessionId) {
      conversationTitle.textContent = session.title || "新会话";
    }
  });
}

async function deleteSession(sessionToDelete) {
  if (!window.confirm("确定删除这个会话吗？删除后无法恢复。")) return;

  try {
    if (sessionToDelete === activeSessionId) {
      invalidateActiveRequest();
      viewSequence += 1;
    }
    const response = await fetch(
      `/api/sessions/${encodeURIComponent(sessionToDelete)}`,
      { method: "DELETE" },
    );
    if (!response.ok) throw new Error(`删除失败：${response.status}`);

    if (sessionToDelete === activeSessionId) {
      activeSessionId = crypto.randomUUID();
      localStorage.setItem("react-agent-session", activeSessionId);
      conversationTitle.textContent = "新会话";
      resetMessages();
      resetTurnUsage();
      updateUsage(emptyUsage, "session");
    }
    await loadSessions();
    await loadPermissions(activeSessionId, viewSequence);
    input.focus();
  } catch (error) {
    appendMessage("assistant", `删除会话失败：${error.message}`);
  }
}

async function loadSessions() {
  const response = await fetch("/api/sessions");
  if (!response.ok) throw new Error(`Failed to load sessions: ${response.status}`);
  renderSessionList(await response.json());
}

async function loadHistory(
  sessionIdForLoad = activeSessionId,
  sequence = viewSequence,
) {
  const response = await fetch(`/api/sessions/${encodeURIComponent(sessionIdForLoad)}`);
  if (!response.ok) throw new Error(`Failed to load session: ${response.status}`);
  const data = await response.json();
  if (sequence !== viewSequence || sessionIdForLoad !== activeSessionId) return;
  resetMessages();
  data.messages.forEach((message) => appendMessage(message.role, message.content));
  resetTurnUsage();
  updateUsage(data.usage, "session");
  conversationTitle.textContent = data.messages.length
    ? (data.messages.find((message) => message.role === "user")?.content || "新会话")
    : "新会话";
}

async function selectSession(nextSessionId) {
  sessionToggle.setAttribute("aria-expanded", "false");
  if (nextSessionId === activeSessionId) return;
  invalidateActiveRequest();
  viewSequence += 1;
  const sequence = viewSequence;
  activeSessionId = nextSessionId;
  localStorage.setItem("react-agent-session", activeSessionId);
  try {
    await loadHistory(activeSessionId, sequence);
    await loadPermissions(activeSessionId, sequence);
    await loadSessions();
  } catch (error) {
    appendMessage("assistant", `加载会话失败：${error.message}`);
  }
}

async function createSession() {
  sessionToggle.setAttribute("aria-expanded", "false");
  invalidateActiveRequest();
  viewSequence += 1;
  activeSessionId = crypto.randomUUID();
  localStorage.setItem("react-agent-session", activeSessionId);
  conversationTitle.textContent = "新会话";
  resetMessages();
  resetTurnUsage();
  updateUsage(emptyUsage, "session");
  await loadPermissions(activeSessionId, viewSequence);
  await loadSessions();
  input.focus();
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = input.value.trim();
  if (!message || controller) return;

  const requestSessionId = activeSessionId;
  const requestId = ++requestSequence;
  appendMessage("user", message);
  streamingAssistant = null;
  if (conversationTitle.textContent === "新会话") {
    conversationTitle.textContent = message.slice(0, 60);
  }
  input.value = "";
  input.style.height = "auto";
  updateUsage(emptyUsage, "turn");
  controller = new AbortController();
  sendButton.disabled = true;
  stopButton.hidden = false;

  try {
    const response = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: requestSessionId,
        message,
        permission_mode: permissionMode,
      }),
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`Request failed: ${response.status}`);
    if (!response.headers.get("content-type")?.includes("text/event-stream")) {
      throw new Error("服务端没有返回 SSE 事件流");
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    const handleEvent = async (eventData) => {
      if (!eventData) return;
      if (!isCurrentRequest(requestId, requestSessionId)) return;
      const eventSessionId = eventData.data?.session_id;
      if (eventSessionId && eventSessionId !== requestSessionId) return;
      if (eventData.type === "connected") {
        if (eventData.data?.permission_mode) {
          permissionMode = eventData.data.permission_mode;
          updatePermissionControl();
        }
        return;
      }
      if (eventData.type === "tool_started") appendTool(eventData.data);
      if (eventData.type === "tool_finished") appendTool(eventData.data, true);
      if (eventData.type === "plan_created") appendPlan(eventData.data);
      if (eventData.type === "approval_required") {
        appendApproval(eventData.data, requestSessionId);
      }
      if (eventData.type === "approval_resolved") resolveApproval(eventData.data);
      if (eventData.type === "assistant_delta") {
        appendAssistantDelta(eventData.data.content || "");
      }
      if (eventData.type === "assistant_completed") {
        // 流式 delta 已经显示过时，只做最终内容校正，避免重复追加。
        if (streamingAssistant) {
          if (renderTimer !== null) {
            window.cancelAnimationFrame(renderTimer);
            renderTimer = null;
          }
          renderAssistantMessage(
            streamingAssistant,
            eventData.data.content || streamingAssistant.dataset.rawContent || "",
          );
        } else {
          appendMessage("assistant", eventData.data.content);
        }
      }
      if (eventData.type === "model_usage") {
        // Agent 每调用一次模型就会发送一次，实时显示当前 run 的累计值。
        updateUsage(eventData.data, "turn");
      }
      if (eventData.type === "done") {
        updateUsage(eventData.data.usage, "turn");
        updateUsage(eventData.data.session_usage, "session");
        if (isCurrentRequest(requestId, requestSessionId)) {
          await loadSessions();
        }
      }
      if (eventData.type === "error") {
        appendMessage("assistant", `错误：${eventData.data.message}`);
      }
    };
    const sseParser = createSseParser(handleEvent);
    while (true) {
      const { value, done } = await reader.read();
      if (value) {
        await sseParser.push(decoder.decode(value, { stream: true }));
      }
      if (done) {
        await sseParser.push(decoder.decode());
        break;
      }
    }
    await sseParser.finish();
  } catch (error) {
    if (
      error.name !== "AbortError" &&
      isCurrentRequest(requestId, requestSessionId)
    ) {
      appendMessage("assistant", `请求失败：${error.message}`);
    }
  } finally {
    if (isCurrentRequest(requestId, requestSessionId)) {
      streamingAssistant = null;
      controller = null;
      sendButton.disabled = false;
      stopButton.hidden = true;
      input.focus();
    }
  }
});

stopButton.addEventListener("click", () => {
  if (!controller) return;
  invalidateActiveRequest();
  input.focus();
});

clearButton.addEventListener("click", async () => {
  invalidateActiveRequest();
  viewSequence += 1;
  const sessionIdToClear = activeSessionId;
  await fetch(`/api/sessions/${encodeURIComponent(sessionIdToClear)}`, {
    method: "DELETE",
  });
  conversationTitle.textContent = "新会话";
  resetMessages();
  resetTurnUsage();
  updateUsage(emptyUsage, "session");
  await loadSessions();
  await loadPermissions(activeSessionId, viewSequence);
});

// “使用 Agent”只聚焦编辑框，不新建会话，也不覆盖已输入的内容。
document.querySelector("#use-agent").addEventListener("click", () => input.focus());
sessionToggle.addEventListener("click", () => {
  const expanded = sessionToggle.getAttribute("aria-expanded") === "true";
  sessionToggle.setAttribute("aria-expanded", String(!expanded));
});

permissionButton.addEventListener("click", () => {
  permissionMenu.hidden = !permissionMenu.hidden;
  updatePermissionControl();
});

permissionMenu.querySelectorAll("[data-permission-mode]").forEach((button) => {
  button.addEventListener("click", async () => {
    try {
      await changePermissionMode(button.dataset.permissionMode);
    } catch (error) {
      appendMessage("assistant", `权限切换失败：${error.message}`);
    }
  });
});

document.addEventListener("click", (event) => {
  if (!event.target.closest(".permission-control")) {
    permissionMenu.hidden = true;
    updatePermissionControl();
  }
});

newSessionButton.addEventListener("click", createSession);

document.addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "n") {
    event.preventDefault();
    createSession();
  }
});

input.addEventListener("input", () => {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
});

input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
});

async function initialize() {
  try {
    await loadSessions();
    await loadHistory();
    await loadPermissions();
    updatePermissionControl();
  } catch (error) {
    appendMessage("assistant", `加载会话失败：${error.message}`);
  }
}

initialize();
