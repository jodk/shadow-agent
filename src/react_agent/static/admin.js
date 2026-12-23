"use strict";

// 整页只维护一个已应用快照和一份草稿。表单切页不提交，也不在浏览器落盘。
(() => {
  const $ = selector => document.querySelector(selector);
  const page = $("#page");
  const dialog = $("#dialog");
  const agentPanel = $("#agent-panel");
  const agentModel = $("#agent-model");
  const agentDraft = $("#agent-draft");
  const messages = $("#agent-messages");
  const welcome = $("#agent-welcome");
  const form = $("#agent-form");
  const input = $("#agent-input");
  const send = $("#agent-send");
  const stop = $("#agent-stop");
  const status = $("#agent-status");
  const panels = {agent, models, prompts, skills, plugins, mcp, tasks: taskPage};
  const CONFIG = "/api/admin/config";
  const TASKS = "/api/admin/tasks";
  const PLUGIN_GUIDE = "/static/plugin-guide.html";
  const MAX_SKILL_BYTES = 256 * 1024;
  const MAX_SKILL_ARCHIVE_BYTES = 1_500_000;
  const uploadedSkills = new WeakSet();
  const transportNames = {
    streamable_http: "Streamable HTTP", http: "HTTP", sse: "SSE", stdio: "本机进程 · stdio",
    streamablehttp: "Streamable HTTP（兼容）",
  };
  const actionNames = {
    cancel: ["取消任务", "停止本地监听。仅在声明且获授权时尝试远端取消，受理不代表远端已停止。"],
    resume: ["恢复监听", "确认故障已修复。只恢复未终态监听，不会重新提交作业。"],
    ack: ["记录结论", "将处理结论写入审计，不改写已锁定的终态。"],
    retry_wakeup: ["重投通知", "仅向原会话重投未确认的通知，不会重新提交作业。"],
    compensate: ["执行远端补偿", "将调用已授权的远端工具，可能撤销业务结果或产生不可逆影响。结果不明时请人工核实，切勿重复操作。"],
  };
  const failureHelp = {
    REVISION_CONFLICT: "版本已变化。请先保留所需修改，再重新加载配置。",
    RUNTIME_BUSY: "请等当前请求或任务空闲后再试。",
    TASK_DEPENDENCY: "请先处理依赖此配置的未完成任务。",
    TASK_CONFLICT: "任务已变化，请刷新任务后核对。",
    BUILD_FAILED: "新运行环境未就绪，原版本保留。",
    COMMIT_FAILED: "配置未应用，原版本保留。",
  };
  let token = "";
  let snapshot = null;
  let draft = null;
  let current = "models";
  let dirty = false;
  let busy = false;
  let tasks = null;
  let stateFilter = "";
  let conversation = "";
  let sessionId = "";
  let stream = null;
  const taskStates = {NEEDS_HUMAN: "需人工", RUNNING: "运行中", PENDING: "等待中",
    SUCCEEDED: "已成功", FAILED: "已失败", CANCELLED: "已取消", CANCELED: "已取消"};
  // 新增键在填写完整前不能放进映射（空键、重名会互相覆盖）。
  let credentials = new Map();
  let originalNames = new WeakMap();
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const nonempty = value => typeof value === "string" && !!value.trim();

  // 所有配置、插件名、任务内容都只作为文本节点插入。
  function el(tag, className = "", ...children) {
    const node = document.createElement(tag);
    node.className = className;
    node.append(...children.filter(value => value != null));
    return node;
  }

  function icon(name) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    const use = document.createElementNS(ns, "use");
    use.setAttribute("href", `#i-${name}`);
    svg.setAttribute("aria-hidden", "true");
    svg.append(use);
    return svg;
  }

  function button(text, run, style = "", glyph = "") {
    const node = el("button", style, glyph ? icon(glyph) : null, text);
    node.type = "button";
    node.onclick = run;
    return node;
  }

  const row = (...nodes) => el("div", "row", ...nodes);
  const grid = (...nodes) => el("div", "grid", ...nodes);
  const hint = text => el("p", "hint", text);
  const badge = (text, active = false) => el("span", active ? "badge good" : "badge", text);
  const empty = text => el("p", "empty", text);
  const add = (text, run) => button(text, run, "accent", "plus");
  const title = (text, ...actions) => el("div", "title", el("h2", "", text), row(...actions));
  const panel = (...nodes) => el("article", "panel", ...nodes);

  function heading(name, subtitle, ...actions) {
    const h1 = el("h1", "", name);
    h1.id = "heading";
    page.append(el("div", "heading", el("div", "", h1, el("p", "", subtitle)), row(...actions)));
  }

  function field(label, value, update, options = {}) {
    const {type = "text", placeholder = "", wide = false, lines = 0, help, path, choices} = options;
    const input = el(choices ? "select" : lines ? "textarea" : "input");
    if (choices) {
      for (const [key, name] of Object.entries(choices)) input.add(new Option(name, key));
    } else if (lines) {
      input.rows = lines;
    } else {
      input.type = type;
      if (type === "number") input.step = "any";
    }
    input.autocomplete = "off";
    input.spellcheck = false;
    input.placeholder = placeholder;
    input.value = value ?? "";
    input.disabled = !!options.disabled;
    input.setAttribute("aria-label", label);
    if (path) input.dataset.path = path;
    input.oninput = () => {
      if (input.hasAttribute("aria-invalid")) {
        input.removeAttribute("aria-invalid");
        input.removeAttribute("aria-describedby");
        input.parentElement.querySelector(".field-error")?.remove();
        notice();
      }
      update(type === "number" ? (input.value === "" ? null : input.valueAsNumber) : input.value);
      changed();
    };
    return el("label", wide ? "field wide" : "field", label, input, help && hint(help));
  }

  function bind(obj, key, label, options = {}) {
    return field(label, obj[key], value => { obj[key] = value; }, options);
  }

  function toggle(label, checked, run) {
    const box = el("input");
    box.type = "checkbox";
    box.checked = checked;
    box.onchange = () => { run(box.checked); changed(); };
    return el("label", "toggle", box, label);
  }

  function notice(message = "", error = false, scroll = true) {
    const bar = $("#notice");
    bar.className = error ? "error" : "";
    bar.hidden = !message;
    bar.textContent = message;
    if (message && scroll) bar.scrollIntoView({block: "nearest"});
  }

  // 原生模态框限制焦点，Esc 和取消都不执行操作。
  function ask(name, content, action, execute, danger = false) {
    $("#dialog-title").textContent = name;
    $("#details").replaceChildren(...content);
    const accept = $("#accept");
    accept.textContent = action;
    accept.className = danger ? "danger primary" : "primary";
    accept.onclick = () => {
      const reason = $("#reason");
      if (reason && !reason.value.trim()) {
        reason.setCustomValidity("请填写处理原因");
        reason.reportValidity();
        return;
      }
      dialog.close();
      execute(reason?.value.trim());
    };
    dialog.onclose = () => {
      if (dialog.open) return;
      accept.onclick = null;
      $("#details").replaceChildren();
    };
    dialog.showModal();
  }
  $("#cancel").onclick = () => dialog.close();

  function guard(action, run) {
    if (!dirty) return run();
    ask("有未保存的修改", [el("p", "", "此操作会丢弃所有页面的草稿，包括本次输入的凭据。")], action, run, true);
  }

  async function api(url, method = "GET", body) {
    const headers = {Authorization: `Bearer ${token}`};
    if (body) headers["Content-Type"] = "application/json";
    const res = await fetch(url, {
      method, headers, body: JSON.stringify(body), cache: "no-store", redirect: "error",
      credentials: "omit", mode: "same-origin",
    });
    const result = await res.json().catch(() => null);
    if (!res.ok || result?.code !== "OK") {
      const fallback = res.status === 403 ? "仅允许可信本机同源访问，请检查服务地址和权限。" : "请求失败，请核对服务状态。";
      throw {status: res.status, info: result?.message || fallback, code: result?.code, field: result?.data?.field};
    }
    return result.data;
  }

  // 请求串行，防止连点或在写入期间编辑。失败保留草稿，不自动重放写请求。
  async function request(run) {
    if (busy) return;
    busy = true;
    $("#workspace").inert = true;
    $("#login button").disabled = true;
    $("#login button").textContent = "正在验证…";
    $("#workspace").setAttribute("aria-busy", "true");
    $("#login-error").textContent = "";
    notice();
    try {
      return await run();
    } catch (error) {
      let message = [error.info || "请求未完成，请检查连接并重新核对服务状态。", failureHelp[error.code]].filter(Boolean).join(" ");
      if (error.status === 401 || !$("#gate").hidden) {
        token = "";
        clearSession();
        $("#gate").hidden = false;
        $("#workspace").hidden = true;
        $("#forget").hidden = !dirty;
        if (error.status === 401) message = "令牌无效，请重新登录。" + (dirty ? "未保存草稿仍在本页。" : "");
        $("#login-error").textContent = message;
        $("#token").focus();
      } else {
        $("#workspace").inert = false;
        validationError(error.field, message);
      }
    } finally {
      busy = false;
      $("#workspace").inert = false;
      $("#login button").disabled = false;
      $("#login button").textContent = "进入管理台";
      $("#workspace").setAttribute("aria-busy", "false");
    }
  }

  function reset(data) {
    snapshot = data;
    draft = structuredClone(data.config);
    originalNames = new WeakMap();
    credentials = new Map();
    for (const preset of draft.models.presets) originalNames.set(preset, preset.id);
    for (const server of draft.tools.mcp_servers) {
      originalNames.set(server, server.name);
      credentials.set(server, credentialRows(server));
    }
    agentModel.textContent = $("#model").textContent = $("#model").title = data.runtime.model;
    $("#revision").textContent = data.revision.slice(0, 10);
    $("#revision").title = data.revision;
    render();
  }

  function changed() {
    dirty = !!draft && (!same(draft, snapshot.config) || draft.tools.mcp_servers.some(server =>
      !same(credentials.get(server), credentialRows(server))));
    $("#save").disabled = $("#discard").disabled = !dirty;
    $("#dirty").hidden = agentDraft.hidden = !dirty;
  }

  function logout() {
    token = "";
    clearSession();
    agentModel.textContent = "";
    draft = snapshot = tasks = null;
    credentials.clear();
    stateFilter = conversation = "";
    current = "models";
    if (dialog.open) dialog.close();
    page.replaceChildren();
    $("#model").textContent = $("#model").title = $("#revision").textContent = $("#revision").title = "";
    $("#login").reset();
    $("#login-error").textContent = "";
    $("#forget").hidden = $("#workspace").hidden = true;
    $("#gate").hidden = false;
    notice();
    changed();
  }

  $("#login").onsubmit = event => {
    event.preventDefault();
    if (busy) return;
    token = $("#token").value.trim();
    $("#token").value = "";
    request(async () => {
      const data = await api(CONFIG);
      const retain = dirty;
      current = route();
      if (!retain) reset(data);
      else render();
      $("#gate").hidden = true;
      $("#workspace").hidden = false;
      if (current === "tasks") await loadTasks();
      if (retain) notice(data.revision === snapshot.revision ? "已重新登录，草稿保留。" : failureHelp.REVISION_CONFLICT, true);
    });
  };
  $("#logout").onclick = $("#forget").onclick = () => guard("放弃并退出", logout);
  $("#reload").onclick = () => guard("放弃并重新加载", () => request(async () => {
    reset(await api(CONFIG));
    notice("已重新加载配置。");
  }));
  $("#discard").onclick = () => guard("放弃修改", () => { reset(snapshot); notice("已放弃修改。"); });
  window.addEventListener("beforeunload", event => {
    if (!dirty && !busy) return;
    event.preventDefault();
    event.returnValue = true;
  });
  // 防止通过浏览器后退缓存重新看到已授权内容。
  window.addEventListener("pagehide", logout);
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });

  function render() {
    document.querySelectorAll("nav button").forEach(node => {
      node.setAttribute("aria-current", node.dataset.page === current ? "page" : "false");
    });
    page.replaceChildren();
    page.classList.toggle("agent-page", current === "agent");
    panels[current]();
    changed();
  }

  // 仅接受已知页面名，登录前不加载配置，也不将片段内容用作选择器。
  function route() {
    const key = location.hash.slice(1);
    return Object.hasOwn(panels, key) ? key : "models";
  }

  function switchPage(key, navigate = true) {
    if (navigate && location.hash !== `#${key}`) history.pushState(null, "", `#${key}`);
    current = key;
    notice();
    render();
    window.scrollTo(0, 0);
    if (key === "tasks") refreshTasks();
  }
  document.querySelectorAll("nav button").forEach(node => {
    node.onclick = () => switchPage(node.dataset.page);
  });
  window.addEventListener("hashchange", () => {
    if (!$("#workspace").hidden && current !== route()) switchPage(route(), false);
  });

  function agent() {
    heading("使用 Agent", "独立会话，服务端保留记录。", add("新会话", () => {
      clearSession();
      input.focus();
    }));
    agentPanel.hidden = false;
    page.append(agentPanel);
    messages.scrollTop = messages.scrollHeight;
  }

  function streamState(text = "") {
    status.textContent = text;
    stop.hidden = !stream;
    send.hidden = !!stream;
    send.disabled = !!stream || !input.value.trim();
  }

  function stopStream() {
    stream?.abort();
    stream = null;
  }

  function clearSession() {
    stopStream();
    sessionId = "";
    input.value = "";
    welcome.hidden = false;
    messages.replaceChildren(welcome);
    streamState();
  }

  stop.onclick = () => {
    if (!stream) return;
    stopStream();
    messages.lastElementChild.append(hint("已停止"));
    messages.scrollTop = messages.scrollHeight;
    streamState();
    input.focus();
  };
  input.oninput = () => { send.disabled = !!stream || !input.value.trim(); };
  input.onkeydown = event => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    form.requestSubmit();
  };

  // 此处不能复用携带管理令牌的 api()。请求体只包含随机会话 ID 和用户输入。
  form.onsubmit = async event => {
    event.preventDefault();
    const message = input.value.trim();
    if (!message || stream || busy || current !== "agent" || $("#workspace").hidden) return;
    sessionId ||= crypto.randomUUID();
    const controller = new AbortController();
    stream = controller;
    welcome.hidden = true;
    const reply = document.createTextNode("");
    const answer = el("div", "agent-answer", el("b", "", "Agent"), el("div", "", reply));
    messages.append(el("div", "agent-question", message), answer);
    messages.scrollTop = messages.scrollHeight;
    input.value = "";
    input.focus();
    streamState("正在思考…");
    let completed = false;
    try {
      const parser = createSseParser(({type, data}) => {
        // 旧请求中尚未分发的事件不能写入新会话，也不能覆盖手动停止的状态。
        if (stream !== controller) return;
        if (type === "error") throw new Error();
        if (type === "tool_started") status.textContent = "正在调用工具…";
        if (type === "tool_finished") status.textContent = "正在思考…";
        if (type === "assistant_delta") {
          if (typeof data?.content === "string") reply.appendData(data.content);
          status.textContent = "正在回复…";
        } else if (type === "assistant_completed" || type === "done") {
          // 完整消息用于校正增量，不能再次追加。
          if (nonempty(data?.content)) reply.data = data.content;
          completed = !!reply.length;
        }
      });
      const response = await fetch("/api/chat/stream", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({session_id: sessionId, message}),
        signal: controller.signal, credentials: "omit", mode: "same-origin",
        cache: "no-store", redirect: "error", referrerPolicy: "no-referrer",
      });
      if (!response.ok || !response.body || !response.headers.get("content-type")?.includes("text/event-stream")) {
        throw new Error();
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      while (stream === controller) {
        const {done, value} = await reader.read();
        if (stream !== controller) return;
        const follow = messages.scrollHeight - messages.clientHeight - messages.scrollTop < 48;
        await parser.push(decoder.decode(value, {stream: !done}));
        if (done) await parser.finish();
        if (follow) messages.scrollTop = messages.scrollHeight;
        if (done) break;
      }
      if (!completed) throw new Error();
    } catch {
      if (stream !== controller) return;
      controller.abort();
      answer.append(el("p", "error", "回复失败或连接中断，请检查服务后重试。"));
      messages.scrollTop = messages.scrollHeight;
    } finally {
      if (stream === controller) {
        stream = null;
        streamState();
      }
    }
  };

  function appendItem(list, item) {
    list.push(item);
    render();
    const cards = page.querySelectorAll(".editor");
    const card = cards[cards.length - 1];
    card?.querySelector("input:not([type=checkbox]),textarea")?.focus();
    card?.scrollIntoView({block: "nearest"});
  }

  function removeItem(list, item, label, after = () => {}) {
    const node = button("删除", () => {
      ask(`删除${label}？`, [el("p", "", "仅从草稿移除，保存并应用后生效。")], "确认删除", () => {
        list.splice(list.indexOf(item), 1);
        after();
        render();
      }, true);
    }, "danger");
    return node;
  }

  function modelKeyType(value) {
    return /^\$\{[A-Za-z_][A-Za-z0-9_]*\}$/.test(value) ? "text" : "password";
  }

  function models() {
    const {presets} = draft.models;
    heading("模型预设", "选择一个预设供新请求使用。保存并应用后切换模型。", add("新增预设", () => {
      let n = presets.length + 1;
      while (presets.some(item => item.id === `model-${n}`)) n++;
      appendItem(presets, {id: `model-${n}`, name: "", model: "", base_url: "", temperature: 0.2, timeout_seconds: 60, keyConfigured: false});
    }));
    presets.forEach((model, i) => {
      const selected = model.id === draft.models.active;
      const hiddenAddress = model.keyConfigured && !model.base_url;
      const path = `models.presets.${i}`;
      const remove = removeItem(presets, model, "此预设");
      remove.disabled = selected;
      if (selected) remove.title = "请先选择另一个预设";
      const choose = selected ? badge("已选用", true) : button("设为当前", () => {
        draft.models.active = model.id;
        render();
      });
      // 展示引用不是重填凭据；只有实际输入才写入 api_key，null 仍表示显式清除。
      const keyValue = model.api_key === undefined ? model.keyReference : model.api_key;
      const key = field("API 密钥", keyValue, value => {
        key.querySelector("input").type = modelKeyType(value);
        if (value) model.api_key = value;
        else delete model.api_key;
      }, {path: `${path}.api_key`, type: modelKeyType(keyValue), disabled: model.api_key === null,
        placeholder: model.api_key === null ? "将清除" : model.keyConfigured ? "已配置 · 留空保留" : "明文或 ${MODEL_KEY}"});
      const card = panel(title(model.name || `预设 ${i + 1}`, choose, remove), grid(
        bind(model, "name", "显示名称", {path: `${path}.name`, placeholder: "例如：日常对话"}),
        field("预设 ID", model.id, value => {
          if (selected) draft.models.active = value;
          model.id = value;
        }, {path: `${path}.id`, placeholder: "唯一标识，不含空格"}),
        bind(model, "model", "模型名称", {path: `${path}.model`, placeholder: "服务提供方的模型标识"}),
        bind(model, "base_url", "服务地址", {path: `${path}.base_url`, type: "url",
          placeholder: hiddenAddress ? "原地址已隐藏 · 留空保留" : "https://example.com/v1"}),
        bind(model, "temperature", "温度", {path: `${path}.temperature`, type: "number"}),
        bind(model, "timeout_seconds", "超时（秒）", {path: `${path}.timeout_seconds`, type: "number"}),
        key, el("div", "secret-note", hint("完整引用如 ${MODEL_KEY} 可见，其他密钥只写。更换 ID 或地址须重填。"),
          model.keyConfigured ? toggle("清除密钥", model.api_key === null, clear => {
            if (clear) model.api_key = null;
            else delete model.api_key;
            render();
          }) : null),
      ));
      card.classList.add("editor");
      if (selected) card.classList.add("selected");
      card.querySelector("input").addEventListener("input", () => {
        card.querySelector("h2").textContent = model.name || `预设 ${i + 1}`;
      });
      page.append(card);
    });
  }

  function contributions(key) {
    const items = snapshot.runtime.plugins.flatMap(plugin => plugin[key].map(name =>
      el("li", "item", el("b", "", name), badge(`插件 · ${plugin.name}`))));
    if (items.length) page.append(panel(title("当前插件贡献", button("管理来源插件", () => switchPage("plugins"))), el("ul", "", ...items)));
  }

  function prompts() {
    const sections = draft.harness.prompt_sections;
    const preview = el("pre", "preview");
    function sorted() {
      return [...sections].sort((a, b) => a.order - b.order || (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
    }
    function update() {
      preview.textContent = [draft.agent.system_prompt, ...sorted().map(item => item.content)].filter(Boolean).join("\n\n");
    }
    heading("提示词编排", "按顺序值升序排列，相同顺序按名称排序。预览只包含自定义文本。", add("添加段落", () => {
      appendItem(sections, {name: "", order: Math.max(0, ...sections.map(item => item.order)) + 10, content: ""});
    }));
    page.append(panel(field("系统提示词", draft.agent.system_prompt, value => {
      draft.agent.system_prompt = value;
      update();
    }, {lines: 7, path: "agent.system_prompt"})));
    sorted().forEach((section, index) => {
      const path = `harness.prompt_sections.${sections.indexOf(section)}`;
      function move(text, step) {
        const node = button(text, () => {
          const list = sorted();
          const start = list.indexOf(section);
          const target = start + step;
          if (target < 0 || target >= list.length) return;
          [list[start], list[target]] = [list[target], list[start]];
          list.forEach((item, i) => { item.order = (i + 1) * 10; });
          sections.splice(0, sections.length, ...list);
          render();
        });
        node.disabled = index + step < 0 || index + step >= sections.length;
        return node;
      }
      const card = panel(title(`段落 ${index + 1}`, move("上移", -1), move("下移", 1), removeItem(sections, section, "段落")), grid(
        bind(section, "name", "段落名称", {path: `${path}.name`, placeholder: "例如：回答格式"}),
        bind(section, "order", "顺序值", {type: "number", path: `${path}.order`}),
        bind(section, "content", "段落内容", {wide: true, lines: 4, path: `${path}.content`}),
      ));
      card.classList.add("editor");
      card.oninput = update;
      page.append(card);
    });
    update();
    page.append(panel(title("组合预览"), preview));
    contributions("prompts");
  }

  async function uploadSkill(file) {
    const target = draft;
    const data = await request(async () => {
      const archive = /\.zip$/i.test(file.name);
      if (file.webkitRelativePath || !/^.+\.(md|zip)$/i.test(file.name)) {
        throw {info: "请选择单个 .md 文件或 ZIP 技能包，不支持目录或其他格式。"};
      }
      const limit = archive ? MAX_SKILL_ARCHIVE_BYTES : MAX_SKILL_BYTES;
      if (file.size > limit) {
        throw {
          info: archive
            ? "技能 ZIP 包不能超过 1.5 MiB。"
            : "技能文件不能超过 256 KiB（含文件头）。",
        };
      }
      let bytes;
      try {
        bytes = await file.arrayBuffer();
      } catch {
        throw {info: "无法读取文件，请检查文件和访问权限后重试。"};
      }
      if (archive) {
        // ZIP 是二进制内容，使用 base64 保持现有 JSON 预览接口和鉴权边界。
        let binary = "";
        const view = new Uint8Array(bytes);
        const chunkSize = 0x8000;
        for (let offset = 0; offset < view.length; offset += chunkSize) {
          binary += String.fromCharCode(...view.subarray(offset, offset + chunkSize));
        }
        return api("/api/admin/skills/preview", "POST", {
          filename: file.name,
          content_base64: btoa(binary),
        });
      }
      let content;
      try {
        // 保留 BOM 和换行，由服务端按原始 UTF-8 字节数校验整份文件。
        content = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(bytes);
      } catch {
        throw {info: "文件不是有效的 UTF-8 文本，请转换编码后重试。"};
      }
      return api("/api/admin/skills/preview", "POST", {filename: file.name, content});
    });
    // 等 request 解除 inert 后再聚焦新卡片；审核提示不写入配置。
    if (!data || draft !== target) return;
    uploadedSkills.add(data);
    appendItem(draft.skills.inline, data);
  }

  function skills() {
    const {inline, directories} = draft.skills;
    const picker = el("input");
    picker.type = "file";
    picker.accept = ".md,.zip";
    picker.hidden = true;
    picker.onchange = () => {
      const files = Array.from(picker.files);
      picker.value = "";
      if (!files.length) return;
      if (files.length !== 1) return notice("每次只能上传一个 .md 文件或 ZIP 技能包。", true);
      uploadSkill(files[0]);
    };
    const upload = button("上传技能", () => picker.click(), "skill-upload", "send");
    const help = el(
      "span",
      "",
      "支持单个 UTF-8 .md 文件（最多 256 KiB）或包含一个 .md 技能文件的 ZIP 包（最多 1.5 MiB），将发送至本机预览，确认应用后才生效。",
    );
    help.id = "skill-upload-help";
    upload.setAttribute("aria-describedby", help.id);
    heading("技能 · Skill", help, picker, upload, add("新增技能", () => {
      appendItem(inline, {name: "", description: "", body: "", keywords: [], enabled: true, user_invocable: true, disable_model_invocation: false});
    }));
    page.append(panel(title("目录引用"), field("项目内技能目录", directories.join("\n"), value => {
      draft.skills.directories = splitLines(value);
    }, {path: "skills.directories", lines: 2, placeholder: "./examples/skills", help: "每行一个目录，相对启动配置解析。移除引用不会删除源文件。"})));
    inline.forEach((skill, i) => {
      const path = `skills.inline.${i}`;
      const card = panel(title(`文本技能 ${i + 1}`, toggle("启用", skill.enabled, on => { skill.enabled = on; }), removeItem(inline, skill, "文本技能")), grid(
        bind(skill, "name", "技能名称", {path: `${path}.name`, placeholder: "例如：brief"}),
        field("关键词", skill.keywords.join("，"), value => {
          skill.keywords = value.split(/[,，]/).map(word => word.trim()).filter(Boolean);
        }, {placeholder: "用逗号分隔", path: `${path}.keywords`}),
        bind(skill, "description", "摘要", {wide: true, path: `${path}.description`, placeholder: "简述技能用途和适用场景"}),
        bind(skill, "body", "技能正文", {wide: true, lines: 6, path: `${path}.body`, placeholder: "说明执行步骤、约束和输出格式"}),
      ), row(toggle("允许用户 /名称 调用", skill.user_invocable, on => { skill.user_invocable = on; }),
        toggle("禁止模型调用", skill.disable_model_invocation, on => { skill.disable_model_invocation = on; })));
      card.classList.add("editor");
      if (uploadedSkills.has(skill)) {
        const review = el("p", "skill-review", "已加入草稿。请核对来源、正文及「启用」「允许用户调用」「禁止模型调用」三个开关。");
        review.id = `skill-review-${i}`;
        card.querySelector(".title").after(review);
        card.querySelector('[data-path$=".name"]').setAttribute("aria-describedby", review.id);
      }
      page.append(card);
    });
    const loaded = snapshot.runtime.skills.map(skill => el("li", "item",
      el("div", "", el("b", "", skill.name), hint(skill.description || "暂无摘要")),
      row(badge(skill.source === "inline" ? "文本技能" : skill.source),
        badge(skill.user_invocable ? "允许 / 调用" : "禁止 / 调用"),
        badge(skill.disable_model_invocation ? "禁止模型调用" : "允许模型调用"))));
    page.append(panel(title("当前已加载技能", button("管理来源插件", () => switchPage("plugins"))),
      loaded.length ? el("ul", "", ...loaded) : empty("尚未加载技能")));
  }

  function splitLines(text) {
    return text.split("\n").map(part => part.trim()).filter(Boolean);
  }

  function plugins() {
    const h = draft.harness;
    const modules = h.plugin_modules;
    const link = el("a", "", "在新标签页打开");
    link.href = PLUGIN_GUIDE;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const guide = el("section", "plugin-guide", title("插件开发文档", link));
    guide.id = "plugin-guide";
    guide.hidden = true;
    const toggleGuide = button("插件开发文档", () => {
      guide.hidden = !guide.hidden;
      toggleGuide.setAttribute("aria-expanded", String(!guide.hidden));
      if (!guide.hidden && !guide.querySelector("iframe")) {
        const frame = el("iframe");
        frame.title = "插件开发文档";
        frame.src = PLUGIN_GUIDE;
        guide.append(frame);
      }
    }, "guide-toggle", "prompts");
    toggleGuide.setAttribute("aria-controls", guide.id);
    toggleGuide.setAttribute("aria-expanded", "false");
    heading("插件模块", "只导入项目内可信模块。停用模块会跳过导入，不会移除引用。",
      toggleGuide, add("添加模块", () => appendItem(modules, "")));
    page.append(guide);
    const all = on => { h.disabled_modules = on ? [] : [...modules]; render(); };
    const block = panel(title("模块装配", button("全部启用", () => all(true)), button("全部停用", () => all(false))));
    modules.forEach((name, i) => {
      const enabled = !h.disabled_modules.includes(name);
      const input = field(`模块 ${i + 1}`, name, value => {
        const previous = modules[i];
        modules[i] = value;
        if (!enabled) h.disabled_modules = h.disabled_modules.map(item => item === previous ? value : item);
      }, {path: `harness.plugin_modules.${i}`, placeholder: "例如：extensions.greet 或 ./greet.py"});
      block.append(el("div", "item editor", input, row(toggle("启用", enabled, on => {
        h.disabled_modules = h.disabled_modules.filter(item => item !== modules[i]);
        if (!on) h.disabled_modules.push(modules[i]);
        render();
      }), button("移除", () => {
        modules.splice(i, 1);
        h.disabled_modules = h.disabled_modules.filter(item => modules.includes(item));
        render();
      }, "danger"))));
    });
    if (!modules.length) block.append(empty("暂无模块，添加后可逐项启停。"));
    block.append(field("插件名筛选", h.enabled_plugins.join("\n"), value => {
      h.enabled_plugins = splitLines(value);
    }, {path: "harness.enabled_plugins", lines: 2, placeholder: "留空启用所有已导入的插件", help: "每行一个插件名，不要填写模块路径。若要全部停用，请使用上方的「全部停用」。"}));
    page.append(block);
    const groups = {prompts: "提示词", tools: "工具", skills: "技能", hooks: "Hook", mcp: "MCP"};
    const list = snapshot.runtime.plugins.map(plugin => el("li", "plugin",
      row(el("b", "", plugin.name), badge(plugin.enabled ? "已启用" : "已停用", plugin.enabled)),
      ...Object.entries(groups).map(([key, label]) => pair(label, plugin[key].join("、") || "—"))));
    page.append(panel(title("当前插件与贡献"), list.length ? el("ul", "", ...list) : empty("当前没有已加载的插件")));
  }

  function credentialRows(server) {
    const rows = keys => (keys || []).map(key => ({key, value: "", existing: true}));
    return {headers: rows(server.headerKeys), env: rows(server.envKeys)};
  }

  function credentialGroup(entries, name, path) {
    const block = el("div", "credentials", title(name, add(`添加${name}`, () => {
      entries.push({key: "", value: "", existing: false});
      render();
      page.querySelector(`[data-path="${path}.${entries.length - 1}.key"]`)?.focus();
    })));
    entries.forEach((entry, i) => {
      const clear = entry.value === null;
      const replace = entry.existing ? button(clear ? "撤销清除" : "清除", () => {
        entry.value = clear ? "" : null;
        render();
      }, "danger") : button("移除", () => { entries.splice(i, 1); render(); }, "danger");
      block.append(el("div", "credential-row",
        bind(entry, "key", `${name}名称`, {disabled: entry.existing, path: `${path}.${i}.key`}),
        bind(entry, "value", `${name}值`, {type: "password", disabled: clear, path: `${path}.${i}.value`,
          placeholder: clear ? "将清除" : entry.existing ? "已配置 · 留空保留" : "明文或 ${ENV_NAME}"}), replace));
    });
    return block;
  }

  function mcp() {
    const servers = draft.tools.mcp_servers;
    heading("MCP 连接", "只连接启用项。按需加载延迟工具公开，不会跨请求授权。", add("新增 MCP", () => {
      const server = {name: "", enabled: true, url: "", command: "", args: [], transport: "streamable_http",
        namespace_tools: true, lazy_tools: false, call_timeout_seconds: 60, headerKeys: [], envKeys: [], argsConfigured: false};
      credentials.set(server, credentialRows(server));
      appendItem(servers, server);
    }));
    if (!servers.length) page.append(panel(empty("暂无直连服务，可添加 HTTP、SSE 或本机 stdio 连接。")));
    servers.forEach((server, i) => {
      const path = `tools.mcp_servers.${i}`;
      const values = credentials.get(server);
      const stdio = server.transport === "stdio";
      const args = field("启动参数", server.args.join("\n"), value => {
        server.args = value.split("\n").filter(line => line.length);
      }, {lines: 3, wide: true, path: `${path}.args`, placeholder: "每行一个参数，不拼接 Shell 命令",
        help: server.argsConfigured ? "已配置隐藏参数，留空保留，填写则整体替换。请勿在参数中包含凭据。" : "请勿在参数中包含凭据。"});
      const card = panel(title(`连接 ${i + 1}`, toggle("启用", server.enabled, value => { server.enabled = value; }),
        removeItem(servers, server, "此连接", () => credentials.delete(server))), grid(
        bind(server, "name", "服务名称", {path: `${path}.name`, placeholder: "例如：research"}),
        field("传输方式", server.transport, value => {
          server.transport = value;
          if (value === "stdio") server.url = "";
          else if (stdio) { server.command = ""; server.args = []; }
          render();
        }, {choices: transportNames, path: `${path}.transport`}),
        stdio ? bind(server, "command", "可执行程序", {path: `${path}.command`, placeholder: "程序路径，不含参数"})
          : bind(server, "url", "服务地址", {path: `${path}.url`, type: "url", placeholder: "https://example.com/mcp"}),
        bind(server, "call_timeout_seconds", "调用超时（秒）", {type: "number", path: `${path}.call_timeout_seconds`}),
        stdio ? args : null,
      ), row(toggle("工具命名空间", server.namespace_tools, value => { server.namespace_tools = value; }),
        toggle("按需加载", server.lazy_tools, value => { server.lazy_tools = value; })),
      hint("凭据只写，支持 ${ENV_NAME} 引用。更换服务名、地址、传输、命令或参数后，原凭据必须重填或清除。"));
      if (!stdio || values.headers.length) card.append(credentialGroup(values.headers, "请求头", `${path}.headers`));
      if (stdio || values.env.length) card.append(credentialGroup(values.env, "环境变量", `${path}.env`));
      card.classList.add("editor");
      page.append(card);
    });
    contributions("mcp");
    page.append(panel(title("当前运行能力"), pair("MCP", snapshot.runtime.mcp.join("、") || "无"),
      pair("已注册工具", snapshot.runtime.tools.join("、") || "无"), hint("工具已注册不等于当前请求有权调用。")));
  }

  function pair(label, value) {
    return el("div", "pair", el("small", "", label), el("span", "", value ?? "—"));
  }

  function taskPage() {
    heading("长任务", "按会话和状态核对任务。查询不会触发调度。", button("刷新任务", refreshTasks, "accent", "refresh"));
    const states = new Set((tasks || []).map(task => task.state));
    if (stateFilter) states.add(stateFilter);
    const choices = Object.fromEntries([["", "全部状态"], ...[...states].map(key => [key, taskStates[key] || key])]);
    const list = el("div", "task-list");
    const count = badge("");
    function filter() {
      const items = (tasks || []).filter(task => (!stateFilter || stateFilter === task.state) &&
        String(task.conversationId).includes(conversation.trim()));
      count.textContent = `${items.length} 项`;
      list.replaceChildren(...items.map(taskCard));
      if (!items.length) list.append(empty(tasks ? "没有匹配的任务。" : "请刷新任务获取当前状态。"));
    }
    page.append(panel(row(field("会话 ID", conversation, value => { conversation = value; filter(); }, {placeholder: "输入会话 ID 筛选"}),
      field("任务状态", stateFilter, value => { stateFilter = value; filter(); }, {choices}), count)), list);
    filter();
  }

  function taskCard(task) {
    const actions = task.actions.filter(action => Object.hasOwn(actionNames, action)).map(action =>
      button(actionNames[action][0], () => intervene(task, action), ["cancel", "compensate"].includes(action) ? "danger" : "accent"));
    const info = el("details", "evidence", el("summary", "", "证据、证明链与人工处置"));
    for (const [name, value] of [["证据", task.evidence], ["证明链", task.proofChain], ["人工处置记录", task.intervention]]) {
      info.append(el("h3", "", name), el("pre", "", value == null ? "暂无" : JSON.stringify(value, null, 2)));
    }
    const describe = value => typeof value === "object" && value !== null ? JSON.stringify(value, null, 2) : value;
    const state = badge(taskStates[task.state] || task.state, task.state === "SUCCEEDED");
    if (["NEEDS_HUMAN", "FAILED"].includes(task.state)) state.classList.add("warning");
    return panel(title(`${task.kind} · ${task.id}`, state), grid(
      pair("用户", task.userId), pair("会话", task.conversationId), pair("状态版本", task.stateVersion),
      pair("进度", typeof task.progress === "number" ? `${task.progress}%` : describe(task.progress)),
      pair("重试次数", task.retryCount), pair("终态", task.terminalState), pair("通知投递", task.wakeupState), pair("补偿工具", task.compensateTool)),
    task.lastError ? el("pre", "error", describe(task.lastError)) : null, info,
    actions.length ? row(...actions) : hint("当前无可用操作。"));
  }

  async function loadTasks() {
    tasks = await api(TASKS);
    render();
  }
  function refreshTasks() { request(loadTasks); }

  function intervene(task, action) {
    const [label, copy] = actionNames[action];
    const reason = el("textarea");
    reason.id = "reason";
    reason.rows = 3;
    reason.required = true;
    reason.oninput = () => reason.setCustomValidity("");
    const content = [el("p", "", copy), pair("任务", task.id), pair("用户 / 会话", `${task.userId} / ${task.conversationId}`)];
    if (action === "compensate") content.push(pair("补偿工具", task.compensateTool));
    content.push(el("label", "field", "处理原因（必填，写入审计，请勿填写密钥）", reason));
    ask(label, content, `确认${label}`, value => request(async () => {
      // 请求超时也可能已在远端产生副作用；丢弃旧操作入口，必须重新查询。
      tasks = null;
      render();
      await api(`${TASKS}/${encodeURIComponent(task.id)}/intervention`, "POST", {
        action, reason: value, confirm: true, expectedStateVersion: task.stateVersion,
        userId: task.userId, conversationId: task.conversationId,
      });
      await loadTasks();
      notice("处置已提交，请核对最新任务状态和记录。");
    }), action === "cancel" || action === "compensate");
  }

  // 客户端提前定位常见输入错误。权限、路径、凭据绑定和版本仍由服务端独立校验。
  function validationError(path, message) {
    if (!path) return notice(message, true);
    const key = String(path).replace(/^changes\./, "").replace(/\[(\d+)\]/g, ".$1");
    const group = key.startsWith("tools.") ? "mcp" : key.startsWith("harness.prompt") || key.startsWith("agent.") ? "prompts"
      : key.startsWith("harness.") ? "plugins" : key.split(".")[0];
    if (["mcp", "plugins", "skills", "models", "prompts"].includes(group) && current !== group) {
      switchPage(group);
    }
    const target = Array.from(page.querySelectorAll("[data-path]")).find(input => input.dataset.path === key);
    if (!target) return notice(message, true);
    // 顶部通知不抢滚动位置；长表单的错误在输入框下方也能看到。
    notice(message, true, false);
    page.querySelector(".field-error")?.remove();
    const help = el("span", "field-error", message);
    help.id = "field-error";
    target.after(help);
    target.setAttribute("aria-invalid", "true");
    target.setAttribute("aria-describedby", help.id);
    target.scrollIntoView({block: "center"});
    target.focus({preventScroll: true});
  }

  function requireValue(ok, field, info) {
    if (!ok) throw {field, info};
  }

  function requireAddress(value, previous, path) {
    // 旧配置中不可公开的地址会以空串返回，未替换时允许保留。
    if (value === "" && previous === "") return;
    requireValue(/^https?:\/\/[^\s\\?#]+$/i.test(value) && !/^https?:\/\/[^/]*@/i.test(value),
      path, "请填写 HTTP(S) 地址，不含凭据、查询串或片段。");
  }

  function prepareChanges() {
    const changes = structuredClone(draft);
    const {presets} = changes.models;
    const oldModels = snapshot.config.models.presets;
    requireValue(nonempty(changes.agent.system_prompt), "agent.system_prompt", "系统提示词不能为空。");
    changes.harness.prompt_sections.forEach((item, i) => {
      const path = `harness.prompt_sections.${i}`;
      requireValue(nonempty(item.name), `${path}.name`, "请填写段落名称。");
      requireValue(changes.harness.prompt_sections.findIndex(row => row.name === item.name) === i,
        `${path}.name`, "段落名称不能重复。");
      requireValue(Number.isInteger(item.order), `${path}.order`, "段落顺序值必须是整数。");
      requireValue(nonempty(item.content), `${path}.content`, "请填写段落内容。");
    });
    changes.skills.inline.forEach((item, i) => {
      const path = `skills.inline.${i}`;
      requireValue(/^[^\s/<>"\\]+$/.test(item.name), `${path}.name`, "请填写技能名称，不含空格、斜杠、引号或尖括号。");
      requireValue(changes.skills.inline.findIndex(row => row.name === item.name) === i,
        `${path}.name`, "文本技能名称不能重复。");
      requireValue(nonempty(item.body), `${path}.body`, "请填写技能正文。");
    });
    changes.harness.plugin_modules.forEach((name, i) => {
      requireValue(nonempty(name), `harness.plugin_modules.${i}`, "请填写插件模块名或路径。");
    });
    for (const [i, model] of presets.entries()) {
      const path = `models.presets.${i}`;
      const old = oldModels.find(item => item.id === model.id);
      requireValue(/^\S+$/.test(model.id) && presets.findIndex(item => item.id === model.id) === i,
        `${path}.id`, "预设 ID 不能为空、含空格或重复。");
      requireValue(nonempty(model.name), `${path}.name`, "请填写预设显示名称。");
      requireValue(nonempty(model.model), `${path}.model`, "请填写模型名称。");
      requireAddress(model.base_url, old?.base_url, `${path}.base_url`);
      requireValue(model.timeout_seconds > 0, `${path}.timeout_seconds`, "模型超时必须大于零。");
      requireValue(Number.isFinite(model.temperature), `${path}.temperature`, "请填写有效温度。");
      const identityChanged = originalNames.get(draft.models.presets[i]) !== model.id;
      if (identityChanged || old?.base_url !== model.base_url) {
        requireValue(nonempty(model.api_key) || model.api_key === null, `${path}.api_key`,
          "新增预设、更换 ID 或地址时须重填密钥，不会转发旧凭据。");
      }
    }
    const servers = changes.tools.mcp_servers;
    servers.forEach((server, i) => {
      const source = draft.tools.mcp_servers[i];
      const old = snapshot.config.tools.mcp_servers.find(item => item.name === server.name);
      const moved = originalNames.get(source) !== server.name || !old ||
        ["url", "command", "transport", "args"].some(key => !same(old[key], server[key]));
      const path = `tools.mcp_servers.${i}`;
      requireValue(nonempty(server.name) && servers.findIndex(item => item.name === server.name) === i,
        `${path}.name`, "MCP 服务名称不能为空或重复。");
      if (server.transport === "stdio") {
        requireValue(nonempty(server.command) || (old?.transport === "stdio" && !old.command),
          `${path}.command`, "请填写本机可执行程序路径。");
      } else {
        requireAddress(server.url, old?.transport === "stdio" ? undefined : old?.url, `${path}.url`);
      }
      requireValue(server.call_timeout_seconds > 0, `${path}.call_timeout_seconds`, "MCP 调用超时必须大于零。");
      for (const [kind, entries] of Object.entries(credentials.get(source))) {
        const values = Object.create(null);
        entries.forEach(({key, value, existing}, j) => {
          const target = `${path}.${kind}.${j}`;
          requireValue(nonempty(key) && !Object.hasOwn(values, key), `${target}.key`, "凭据名称不能为空或重复。");
          if (existing && !value && value !== null) {
            requireValue(!moved, `${target}.value`, "连接目标已更改，必须重填或清除原请求头和环境变量。");
          } else {
            requireValue(value === null || nonempty(value), `${target}.value`, "请填写新增凭据值或移除空行。");
          }
          values[key] = value;
        });
        const edits = Object.entries(values).filter(([, value]) => value !== "");
        // 改名或删除后重建可能复用了另一个旧条目的名称，不按列表位置继承。
        const oldKeys = kind === "headers" ? old?.headerKeys : old?.envKeys;
        if (moved && oldKeys?.some(key => !Object.hasOwn(values, key))) {
          throw {field: `${path}.name`, info: "此名称已有不同的凭据绑定，请选用新名称或先在原连接中清除凭据。"};
        }
        if (edits.length) server[kind] = Object.fromEntries(edits);
      }
    });
    return changes;
  }

  function save() {
    if (!dirty || busy) return;
    let changes;
    try { changes = prepareChanges(); }
    catch (error) {
      validationError(error.field, error.info || "请检查配置。");
      return;
    }
    const {harness, tools, models} = changes;
    const changedGroups = {models: "模型", agent: "系统提示词", harness: "段落与插件", skills: "技能", tools: "MCP"};
    const groups = Object.keys(changedGroups).filter(key => !same(changes[key], snapshot.config[key]));
    const risks = ["模型和 MCP 可能向外部发送数据并产生费用，请核对目标。",
      "明文凭据会写入本机配置，建议使用环境变量引用。删除与清除操作将一并生效。"];
    if (tools.mcp_servers.some(item => item.enabled && item.transport === "stdio")) risks.push("启用的 stdio 将执行本机程序，请核对可执行文件和参数。");
    if (harness.plugin_modules.some(name => !harness.disabled_modules.includes(name))) risks.push("插件导入会执行项目内代码，请核对模块来源。");
    if (models.presets.some(item => item.api_key === null) || tools.mcp_servers.some(server =>
      [server.headers, server.env].some(group => Object.values(group || {}).includes(null)))) {
      risks.push("本次包含凭据清除操作，依赖它的调用可能失败。");
    }
    risks.push("即使应用失败，外部服务或本机程序已产生的副作用也无法自动撤销。");
    ask("确认保存并应用？", [pair("修改范围", groups.map(key => changedGroups[key]).join("、")),
      pair("选用预设", models.active), el("ul", "risks", ...risks.map(text => el("li", "", text)))],
    "确认应用", () => request(async () => {
      const data = await api(CONFIG, "PATCH", {baseRevision: snapshot.revision, changes, confirm: true});
      reset(data);
      notice("配置已应用，新请求将使用新版本。");
    }));
  }
  $("#save").onclick = save;
})();
