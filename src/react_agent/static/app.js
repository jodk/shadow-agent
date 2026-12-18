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
const sessionId = localStorage.getItem("react-agent-session") || crypto.randomUUID();
localStorage.setItem("react-agent-session", sessionId);

let controller = null;
let activeSessionId = sessionId;
let streamingAssistant = null;
let renderTimer = null;
const emptyUsage = {
  prompt_tokens: 0,
  completion_tokens: 0,
  total_tokens: 0,
  estimated: false,
};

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

function resetMessages() {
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
  if (controller) return;
  if (!window.confirm("确定删除这个会话吗？删除后无法恢复。")) return;

  try {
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

async function loadHistory() {
  const response = await fetch(`/api/sessions/${encodeURIComponent(activeSessionId)}`);
  if (!response.ok) throw new Error(`Failed to load session: ${response.status}`);
  const data = await response.json();
  resetMessages();
  data.messages.forEach((message) => appendMessage(message.role, message.content));
  resetTurnUsage();
  updateUsage(data.usage, "session");
  conversationTitle.textContent = data.messages.length
    ? (data.messages.find((message) => message.role === "user")?.content || "新会话")
    : "新会话";
}

async function selectSession(nextSessionId) {
  if (controller) return;
  sessionToggle.setAttribute("aria-expanded", "false");
  if (nextSessionId === activeSessionId) return;
  activeSessionId = nextSessionId;
  localStorage.setItem("react-agent-session", activeSessionId);
  try {
    await loadHistory();
    await loadSessions();
  } catch (error) {
    appendMessage("assistant", `加载会话失败：${error.message}`);
  }
}

async function createSession() {
  if (controller) return;
  sessionToggle.setAttribute("aria-expanded", "false");
  activeSessionId = crypto.randomUUID();
  localStorage.setItem("react-agent-session", activeSessionId);
  conversationTitle.textContent = "新会话";
  resetMessages();
  resetTurnUsage();
  updateUsage(emptyUsage, "session");
  await loadSessions();
  input.focus();
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = input.value.trim();
  if (!message || controller) return;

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
      body: JSON.stringify({ session_id: activeSessionId, message }),
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`Request failed: ${response.status}`);
    if (!response.headers.get("content-type")?.includes("text/event-stream")) {
      throw new Error("服务端没有返回 SSE 事件流");
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    const handleEvent = async (eventData) => {
      if (!eventData || eventData.type === "connected") return;
      if (eventData.type === "tool_started") appendTool(eventData.data);
      if (eventData.type === "tool_finished") appendTool(eventData.data, true);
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
        await loadSessions();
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
    if (error.name !== "AbortError") appendMessage("assistant", `请求失败：${error.message}`);
  } finally {
    streamingAssistant = null;
    controller = null;
    sendButton.disabled = false;
    stopButton.hidden = true;
    input.focus();
  }
});

stopButton.addEventListener("click", () => controller?.abort());

clearButton.addEventListener("click", async () => {
  controller?.abort();
  await fetch(`/api/sessions/${encodeURIComponent(activeSessionId)}`, { method: "DELETE" });
  conversationTitle.textContent = "新会话";
  resetMessages();
  resetTurnUsage();
  updateUsage(emptyUsage, "session");
  await loadSessions();
});

// “使用 Agent”只聚焦编辑框，不新建会话，也不覆盖已输入的内容。
document.querySelector("#use-agent").addEventListener("click", () => input.focus());
sessionToggle.addEventListener("click", () => {
  const expanded = sessionToggle.getAttribute("aria-expanded") === "true";
  sessionToggle.setAttribute("aria-expanded", String(!expanded));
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
  } catch (error) {
    appendMessage("assistant", `加载会话失败：${error.message}`);
  }
}

initialize();
