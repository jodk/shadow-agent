# Learning ReAct Agent

一个基于 LangGraph 的 Python Agent，提供命令行、FastAPI 和浏览器流式聊天。模型通过兼容 `/chat/completions` 的接口请求工具；Runtime 管理工具、Skill、会话记忆及可恢复的长任务。

## 本机启动

在 macOS / Linux 项目根目录执行，需要 Python 3.10+（推荐 3.12）、Bash 和 curl：

```bash
scripts/agent.sh install
scripts/agent.sh init      # 仅首次创建 config.yaml，已有配置不会被覆盖
scripts/agent.sh check
scripts/agent.sh start
```

另开终端执行 `scripts/agent.sh health`，然后打开 [Agent 工作区](http://127.0.0.1:8000/)。示例使用占位密钥，启动和检查无需真实模型。首次聊天前，点「模型」进入管理台，按下方步骤配置服务地址、模型名称和 API 密钥。推荐填写 `${OPENAI_API_KEY}` 引用；请确保运行服务的进程已有该环境变量，若在启动后才设置，请重启服务。不要提交密钥。

[部署与排错](DEPLOYMENT.md) · [完整配置](config.example.yaml) · [Runtime 设计](docs/runtime-upgrade.md) · [Harness 对比与需求](docs/harness-comparison.md)

## 使用 Agent

- **首页直接聊天**：在 [Agent 工作区](http://127.0.0.1:8000/) 点「使用 Agent」定位到输入框，或直接输入消息并发送。Enter 发送，Shift + Enter 换行。「新建会话」可另开对话，手机上点「历史会话」切换会话。顶部「权限」菜单可按当前会话选择 `Full access` 或 `Ask for approval`。后者会在每次工具调用前显示批准卡片。
- **管理台内试用**：登录后选「使用 Agent」，在独立会话中验证配置。消息会保存到服务端历史记录，但不会切换首页当前会话。两个入口都使用**已生效的配置**，未保存的草稿不生效。要测试修改，请先「保存并应用」，确认成功后再发送新消息。

## 本机管理台

在启动服务的机器上，另开终端进入项目目录，使用与启动时相同的 `AGENT_CONFIG`，执行 `scripts/agent.sh admin-token show`。从首页点「管理台」或下表中的快捷配置链接，在 [本机管理台](http://127.0.0.1:8000/admin) 登录页粘贴令牌。首次 `start` 自动创建令牌，以后复用。只在可信终端查看，避免将令牌放进聊天、网址、截图或日志。

| 页面 | 常用操作 |
| --- | --- |
| [模型](http://127.0.0.1:8000/admin#models) | 编辑已有预设或点「新增预设」，填写服务地址、模型名称和密钥引用，点「设为当前」。配置使用 `models.active` 与 `models.presets`。 |
| [提示词](http://127.0.0.1:8000/admin#prompts) | 修改系统提示词，或「添加段落」。预览内容。分段按 `order` 升序排列，同序按 `name` 排列。 |
| [技能（Skill）](http://127.0.0.1:8000/admin#skills) | 点「新增技能」手写正文，或「上传技能」从 Markdown 或 ZIP 包生成文本草稿。移除外部目录引用会保留原文件。 |
| [MCP](http://127.0.0.1:8000/admin#mcp) | 点「新增 MCP」，填写服务名称、本地命令或远端地址，设置认证和超时并启用。首次启用前运行 `scripts/agent.sh install mcp` 并重启。 |
| [插件](http://127.0.0.1:8000/admin#plugins) | 点「添加模块」旁的「插件开发文档」，复制并离线验证 `greet.py`，再添加模块、查看贡献并逐项启停。 |
| 长任务 | 按会话和状态查找任务，核对证据、投递状态和需人工处理的原因。执行取消、恢复或补偿前确认远端影响。 |

五类配置一起「保存并应用」。核对风险并确认后，检查顶部版本和当前模型，在管理台点「使用 Agent」验证，或返回首页继续原会话。未提交的编辑可点「放弃修改」。应用失败时先核对字段、依赖或版本提示，已保存的配置可按[停机回退步骤](DEPLOYMENT.md#回退上一次配置)恢复。

**仅给可信本机管理员授权。** 管理员能让服务执行 Python 插件、启动 stdio 进程、将消息和凭据发往新地址并产生费用。请保持单进程、回环监听，避免通过代理或公网暴露。无需管理台时设置 `admin.enabled: false` 并重启。详见[授权与令牌管理](DEPLOYMENT.md#管理台与授权)及[管理台契约](docs/admin-design.md)。

### 导入文本技能

1. 将「提炼三点，保留原意。」保存为 `brief.md`。点「上传技能」，每次选择一个 UTF-8 `.md` 文件，整份文件最多 **256 KiB**，包括 BOM、可选的 YAML 头和换行。
2. 也可以选择一个最多 **1.5 MiB** 的 ZIP 包。ZIP 内必须包含恰好一个 UTF-8 `.md` 技能文件，可以放在子目录中。包内的辅助文件只用于完整性检查，不会写入配置，也不会执行其中的代码。
3. 文件名和内容会发送到本机管理服务做只读预览，不保存原文件，也不加载其中声明的 Python 模块或工具。成功后只追加一张可编辑的草稿卡。未在文件头指定 `name` 时，`brief.md` 预填 `brief`，`SKILL.md` 需手填名称。
4. 文本会影响模型，请核对来源、正文及调用权限。选择未占用的名称，勾选「启用」和「允许用户 /名称 调用」；如只允许用户显式调用，再勾选「禁止模型调用」。确认「保存并应用」后，检查「当前已加载技能」，用 `/brief 测试` 验证。重名不会覆盖已有技能。

## 使用与扩展

- **对话**：`POST /api/chat/stream` 接收 `{"session_id":"demo","message":"你好","permission_mode":"ask_for_approval"}`，返回 SSE。也可以使用 `GET /api/sessions/{session_id}/permissions` 读取当前会话权限，并用 `PUT` 传入 `{"permission_mode":"full_access"}` 或 `{"permission_mode":"ask_for_approval"}` 修改。`GET /api/sessions` 列出会话。SQLite 保存原始消息并提供 FTS5 检索；示例关闭向量和跨会话记忆。
- **插件**：打开[本机插件开发文档](http://127.0.0.1:8000/static/plugin-guide.html)，将 `greet.py` 保存到启动配置所在目录。添加 `./greet.py`，插件名筛选留空或包含 `welcome`，应用后核对工具 `greet`。只用项目内可信代码：导入即执行，按名称筛选不能阻止导入，停用模块才会跳过。另见[用 YAML 离线验证 Prompt、Tool、Hook](docs/runtime-upgrade.md#插件实操)。
- **工具与 Skill**：`GET /api/tools` 查看已注册工具。按需设置 `tools.rest.files`、`tools.mcp_servers` 和 `skills.directories`，参考 [REST 示例](examples/rest_tools.yaml)、[计算器 Skill](examples/skills/calculator) 和 [MCP 与 Skill 的按需加载边界](docs/runtime-upgrade.md#mcp-与-skill-的按需加载边界)。
- **Agent 策略**：每轮请求根据用户意图自动选择模式。简单问答和单次工具调用使用 ReAct，调研、比较、规划及多步骤执行任务使用 Plan-and-Execute。`agent.max_plan_steps` 只限制自动规划的最大步骤数。计划模式会产生 `plan_created`、`plan_step_started`、`plan_step_completed` 事件，最后仍通过 `assistant_completed` 返回答案。
- **Agent checkpoint**：普通图状态写入独立的 `agent.checkpoint_db`，默认是 `./data/agent_checkpoints.db`。新请求会返回 `checkpoint_thread_id`，客户端断流或进程重启后可在同一会话携带 `checkpoint_thread_id` 和 `checkpoint_resume: true` 显式续跑。新消息默认创建新运行，不会自动复用上一轮图状态。
- **异步长任务**：工具通过 `_meta["io.mcp.longtask"]` 声明任务，符合纳管条件后由 WATCH 轮询并校验终态证据。WAKEUP 默认只写回原会话，`long_tasks.wakeup.invoke_model` 显式开启后才由投递适配器调用模型解读。`GET /api/tasks` 查看任务列表。可运行[离线 MCP 长任务演示](examples/long_task_demo/README.md)，无需真实模型。

默认虚拟环境也可直接运行 CLI，以下命令分别用于列出工具、单次对话和查询任务：

```bash
.venv/bin/python -m react_agent --config config.yaml tools
.venv/bin/python -m react_agent --config config.yaml chat '12 乘以 8 是多少？'
.venv/bin/python -m react_agent --config config.yaml tasks
```

## 阅读代码与测试

如果你是 Python 初学者，建议先阅读[初学者代码阅读与学习指南](docs/learning-guide.md)，
其中按“运行入口 → 配置 → Runtime → Agent 图 → 工具 → API → 记忆 → 长任务”的顺序，
说明了每一步应该看哪些文件、理解哪些概念以及可以做哪些练习。

1. **入口与管理台**：[api.py](src/react_agent/api.py) 提供 `create_app()`、聊天和会话接口。[admin/routes.py](src/react_agent/admin/routes.py) 注册管理路由，[admin/service.py](src/react_agent/admin/service.py) 负责配置应用与运行时切换。
2. **装配与宿主**：[factory.py](src/react_agent/factory.py) 的 `assemble_runtime()` 构建 `RuntimeAssembly`，[runtime/manager.py](src/react_agent/runtime/manager.py) 中的 `AgentManager` 按配置复用实例，[runtime/lifecycle.py](src/react_agent/runtime/lifecycle.py) 管理资源启停。刷新与重建的区别见[运行架构](docs/runtime-upgrade.md#运行架构)。
3. **对话图与工具**：[agent/engine.py](src/react_agent/agent/engine.py) 执行单轮对话。运行时根据用户意图在 ReAct 图和 Plan-and-Execute 图之间选择。前者跟踪 `prepare → call_model → execute_tools → call_model` 循环，后者跟踪 `prepare → plan → plan_step → call_model → execute_tools → ... → synthesize`，先形成有限计划再逐步执行。工具注册与调用见 [tools/](src/react_agent/tools/)，流式输出见[模型替身测试](tests/test_langgraph_agent.py)和[计划执行测试](tests/test_plan_execute_agent.py)。
4. **会话与长任务**：[memory/](src/react_agent/memory/) 负责会话存储和检索。[nominator/](src/react_agent/long_tasks/nominator/) 解析声明，[manager/](src/react_agent/long_tasks/manager/) 在对话图外调度监听与投递，[store/](src/react_agent/long_tasks/store/) 管理 SQLite 租约和终态锁。见[长任务步骤与测试](docs/runtime-upgrade.md#专利长任务步骤与测试映射)。

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
```
