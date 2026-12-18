# 中文管理台｜架构与并行实现契约

以 [最新版 PRD](admin-prd.md) 和主控合并决策为准，全部 P0。沿用 FastAPI、静态 HTML/CSS/JS、LangGraph、SQLite，不另造执行链。**一个 YAML 版本、一个活动 Runtime、一个调度执行权**。受管文本 Skill 直接存 `skills.inline`；外部目录只读。只在长任务库记录人工审核与处置，不建管理库。无需迁移历史业务数据，日常应用不清库。

## 1. 配置接口（T02 / T03 / T04 共用）

现有五个管理接口：配置读取与应用、技能预览，以及第 4 节的长任务查询与处置。统一 JSON 外层 `{"code":"OK","message":"操作成功","data":{},"requestId":"req_01"}`；下文成功示例均为 `data`。

**只读技能预览**：`POST /api/admin/skills/preview` 经本机同源鉴权后接收 JSON `{"filename":"brief.md","content":"提炼三点。"}`。单个 UTF-8 Markdown 文件最多 256 KiB，JSON 请求最多 2 MiB。成功时 `data` 直接返回一个与下例 `skills.inline` 条目同形的七字段草稿，不落盘、不执行、不切换运行版本。预览不传版本或 `confirm`；审核后仍须通过确认的 PATCH 应用。解析规则与错误码见[插件开发指南与技能上传增量设计](plugin-skill/design.md)。

`GET /api/admin/config` 与 `PATCH /api/admin/config` 成功均为 200，返回**同一完整结构**：

```json
{
  "revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "config":{
    "models":{"active":"fast","presets":[{"id":"fast","name":"快速","model":"demo","base_url":"https://model.example/v1","temperature":0.2,"timeout_seconds":60,"keyConfigured":true,"keyReference":"${MODEL_KEY}"}]},
    "agent":{"system_prompt":"先给结论。"},
    "harness":{"prompt_sections":[{"name":"规范","content":"列出步骤。","order":10}],"plugin_modules":["./greet.py"],"enabled_plugins":[],"disabled_modules":[]},
    "skills":{"directories":["./examples/skills"],"inline":[{"name":"brief","description":"摘要","body":"提炼三点。","keywords":["摘要"],"enabled":true,"user_invocable":true,"disable_model_invocation":false}]},
    "tools":{"mcp_servers":[{"name":"hpc","enabled":true,"url":"https://mcp.example/mcp","command":"","args":[],"transport":"streamable_http","namespace_tools":true,"lazy_tools":true,"call_timeout_seconds":60,"headerKeys":["Authorization"],"envKeys":[]}]}
  },
  "runtime":{
    "model":"demo","tools":["greet","mcp__hpc__load_tools"],
    "skills":[{"name":"brief","description":"摘要","source":"inline","user_invocable":true,"disable_model_invocation":false}],
    "plugins":[{"name":"welcome","enabled":true,"tools":["greet"],"skills":[],"mcp":[],"hooks":["tools/post-execute"],"prompts":["问候"]}],
    "mcp":["hpc"]
  }
}
```

`revision` = `sha256(原始 YAML 字节).hexdigest()`，不重新序列化后再算。`runtime.model` 是实际模型名，`tools/mcp` 和插件贡献列表为名称字符串数组，`source` 为 `inline`、目录或 `plugin:插件名`。运行快照只读，注册不等于本轮授权。空数组不省略。页面用版本、当前模型及五栏表单展示，另设长任务页；插件贡献回来源管理。

**PATCH 构造示例**（`data` 为上次响应的 `data`，`draft` 为编辑后的完整 `config`）：

```js
const changes = structuredClone(draft);
changes.models.presets[0].api_key = "${NEW_MODEL_KEY}";
changes.tools.mcp_servers[0].headers = {Authorization: "Bearer ${HPC_TOKEN}", "X-Old": null};
const body = {baseRevision: data.revision, changes, confirm: true};
```

- `changes` 必须包含上例 `config` 全部五组；列表全量替换，移除条目即删除，清空/删除须确认。无独立 Skill、插件、模型或 MCP 写接口。只读 `keyConfigured/keyReference/headerKeys/envKeys` 允许随表单原样提交，后端忽略并重算，不写 YAML。拒绝未知写字段、重复名称/ID、空必填值、无效引用、非有限数或非正超时，错误指向中文表单字段。
- 仅当模型 `api_key` 整串匹配 `\$\{[A-Za-z_][A-Za-z0-9_]*\}` 时，返回 `keyReference` 原文供明文编辑，不展开、不去空白；其他情况省略该字段，输入时遮蔽。仅用户实际填写时提交 `api_key`，回显不算重填。更换 ID 或地址须重填；显式清除仍受模型密钥必填校验。
- `api_key`、`headers`、`env` **只写**，允许明文或环境变量引用，保留原始引用。按模型 `id`、MCP `name` 匹配旧条目，不按下标。缺省/空串保留，`null` 删除；映射逐键合并，空对象保留，整项 `null` 清空，清除后仍校验必填。更换模型地址、MCP 地址/传输/命令/参数或身份时**不继承任何旧凭据**，须显式重填或确认清除；改名视为新增。禁止 URL 内嵌凭据、参数夹带密钥；旧敏感目标或参数不能安全展示时隐藏并保留原值，不能把掩码落盘。服务端按白名单输出，密钥、请求头值、环境值、连接上下文和令牌不进响应、异常、差异或日志；提示词和文本正文仅授权编辑返回，不记日志。
- `401 UNAUTHORIZED` 令牌缺失/无效；`403 FORBIDDEN` 非本机、跨站、未确认或无权；`404 NOT_FOUND` 任务不存在；`412 REVISION_CONFLICT` 提交版本过期，刷新后再提交；`409` 磁盘与运行版本漂移；`409 RUNTIME_BUSY / TASK_DEPENDENCY / TASK_CONFLICT` 分别提示空闲重试、先完成或取消依赖、刷新任务；`422 INVALID_CONFIG` 字段错误；`500 BUILD_FAILED / COMMIT_FAILED` 原版本保留。例：`{"code":"INVALID_CONFIG","message":"模型超时必须大于零","data":{"field":"models.presets.0.timeout_seconds"},"requestId":"req_02"}`。页面失败保留草稿，不自动覆盖或重放；成功以返回值重置，支持放弃、离开提醒、返回原会话。

## 2. 配置、装配与本机权限

- T01：`load_config(path)`、`check_deployment(path)` 和 `build_agent(config,base_dir,...)` 共用新格式。旧 `model` 映射为 `default`，新 `models.active` 必须唯一命中 `presets[].id`，投影到 `config.model`；首次管理保存以 `models` 为准，避免遗留第二份旧密钥。Prompt 按 `(order,name)` 排序预览并实际组合。`skills.inline` 只建纯文本能力，不解析代码、路径或 frontmatter；与独立 Markdown、`SKILL.md`、`skill.yaml` 共用路由、调用限制和预算，命中才注入。移除目录不删文件。
- `disabled_modules` 是 `plugin_modules` 的子集，先跳过禁用模块再导入，余下按插件名 `enabled_plugins` 过滤，旧空列表不筛选；全停将所有模块放入 `disabled_modules`，保留引用。候选不得修改旧插件单例。MCP `enabled` 缺省 true，停用不连接；兼容 `stdio/sse/http/streamable_http/streamablehttp`，保留现有连接高级字段；lazy 只延迟 Schema 公开，加载权限限本次请求。
- 脚本 `start` 首次以安全随机数独占创建配置目录下 `data/admin-token`（0600，拒绝符号链接），以后复用；仅显式 `scripts/agent.sh admin-token show` 本机查看。无安全令牌则关闭管理访问。每个管理请求校验 `Authorization: Bearer <token>`，常量时间比较；只接受真实回环对端及回环 Host（localhost、127.0.0.1、[::1] 与实际服务端口），关闭代理头信任，拒绝转发头、跨站 Fetch Metadata、非同源或 null Origin，不开 CORS。无 Origin 仅允许非浏览器令牌客户端；写操作要求 JSON。令牌仅内存，不放 URL、Cookie、持久存储或启动日志，响应 `no-store`。旧业务路由不获管理权限。
- 可信管理员可直接新增 HTTP(S) 目标和 stdio，无逐项 YAML 预注册。校验 URL、拒绝携凭据跨目标重定向；stdio 仅显式确认的可执行程序与参数数组，不拼 shell，不执行模型/远端返回的命令。路径相对启动配置目录解析，新增目录、`.py` 和模块名须核实真实来源在可信项目内，拒绝穿越、链接逃逸和在线代码上传。应用前二次提示外发/费用、明文落盘、插件导入、进程启动等具体风险。候选失败不能撤销外部服务或可信代码已发生的副作用。

## 3. 单进程保存并应用（T03 主持）

> **当前代码定位**：下文契约和第 5 节写集沿用设计时的名称。`admin_*` 模块现位于 [admin/](../src/react_agent/admin/)，去掉文件名前缀 `admin_`；管理路由见 [routes.py](../src/react_agent/admin/routes.py)，`RuntimeSlot` 见 [service.py](../src/react_agent/admin/service.py)。宿主与能力目录见 [runtime/](../src/react_agent/runtime/)，详见[导入路径迁移](runtime-upgrade.md#导入路径迁移)。

T02 共享接口：`admin_models.AdminError(status:int,code:str,message:str)`、`admin_security.authorize(request,config:AppConfig,path:Path)->None`。`admin_store` 提供模块函数：

```python
read_config(path:Path)->tuple[bytes,str]  # 原始 YAML 字节、SHA-256 revision
public_config(raw:bytes)->dict           # 脱敏可编辑 config
prepare_config(path:Path,raw:bytes,changes:dict)->bytes
commit_config(path:Path,raw:bytes,candidate:bytes)->None
restore_config(path:Path,raw:bytes)->None
```

```mermaid
classDiagram
  class admin_store {
    <<module>>
    +read_config(path)
    +public_config(raw)
    +prepare_config(path,raw,changes)
    +commit_config(path,raw,candidate)
    +restore_config(path,raw)
  }
  class RuntimeSlot {
    +int active_requests
    +AgentRuntime current
    +__init__(Path path)
    +apply(dict body) dict
    +project() dict
  }
  RuntimeSlot ..> admin_store
  RuntimeSlot --> AgentRuntime
```

```mermaid
sequenceDiagram
  participant UI as 管理页
  participant API as T03 RuntimeSlot
  participant Store as T02 admin_store
  participant Task as T05 调度器
  participant F as T01 build_agent
  API->>Store: 启动 read_config(path)，固定配置路径及版本
  API->>F: 构造并启动当前实例，按配置恢复一次
  UI->>API: GET config / 编辑增删 / PATCH config
  API->>Store: authorize 后核对版本，prepare_config(path,raw,changes) 合并与离线校验
  API->>Task: 暂停新领取，检查忙状态和依赖
  API->>F: 构造隔离候选，不启动调度
  alt 预检、构造、提交或切换失败
    API->>Store: 若已替换则 restore_config(path,raw) 恢复原字节
    API->>Task: 关闭候选，恢复旧指针和调度权
    API-->>UI: 脱敏错误，未应用
  else 候选就绪且依赖安全
    API->>Store: commit_config(path,raw,candidate) 再验版本、备份、原子替换
    API->>API: 发布完整新实例/路由/版本并移交调度权
    API->>Task: 只放行新调度，释放旧实例
    API-->>UI: 200 完整 config + runtime
  end
```

1. T02 `admin_store` 只读写启动指定 YAML（含 `AGENT_CONFIG`）。`read_config(path)` 读取原始字节与版本，`public_config(raw)` 返回脱敏 `config`；`prepare_config(path,raw,changes)` 基于未展开映射合并，保留未编辑字段，离线不导入、不联网。原文件同目录独占临时文件、0600、fsync、`os.replace`，上版为 `<配置文件名>.bak`，如 `config.yaml.bak`。运维停服恢复备份后 `check/start/health`。不支持运行中外部并发改文件；检测磁盘与活动版本漂移返回 409。
2. T03 入口闸门覆盖所有引用 Runtime 的路由，含 SSE 路由选择至最后落库/断流的 `finally`。独占应用期间拒绝新业务和并发写；已有请求、调度子任务或处置在途返回 409。T05 提供 `try_pause() -> bool`、`resume()`、`check_dependencies(old:AppConfig,new:AppConfig)`（依赖冲突抛 `ValueError`，T03 映射为 `409 TASK_DEPENDENCY`）：待执行不等于忙；未完成或暂停任务依赖的 MCP、凭据、来源插件不能删改停用，未知依赖保守拒绝相关变化，无关提示词可改。
3. T03 用候选独立能力索引，避免 `CapabilityCatalog` 在构造时覆盖旧 SQLite/向量索引；复用原业务库路径，不清库。候选检查实际贡献及依赖，调度门关闭下完成可能失败的初始化。提交与指针交换防取消，闸内统一切换 Agent、模型、Router、Memory、任务管理器、WAKEUP 和索引同步任务；不可仅 `refresh()` 或提前关闭旧实例。失败回滚后再开闸；发布成功后旧资源清理失败只记脱敏告警。查询不启动调度、不修改业务库或密钥。

## 4. 长任务接口与安全边界（T03 路由 / T05 实现 / T04 消费）

`GET /api/admin/tasks` 调用 T05 `admin_tasks()`，`data` 直接为数组，前端按 `conversationId`、`state` 筛选：

```json
[{"id":"w1","userId":"local","conversationId":"demo","kind":"WATCH","state":"NEEDS_HUMAN","stateVersion":7,"terminalState":null,"progress":60,"retryCount":3,"lastError":"监听重试耗尽","evidence":[],"proofChain":[],"wakeupState":"PENDING","intervention":{"reason":"监听重试耗尽"},"actions":["resume","cancel","ack"],"compensateTool":null}]
```

`POST /api/admin/tasks/{id}/intervention` 调用 T05 `await intervene(task_id,body)`，成功返回 `data` 为更新后的单项。请求体：

```json
{"action":"resume","reason":"已修复监听服务","confirm":true,"expectedStateVersion":7,"userId":"local","conversationId":"demo"}
```

- `expectedStateVersion` 取管理投影中的 `stateVersion`。该字段是长任务库维护的本地管理 CAS 版本，和连接器返回的业务 `stateVersion` 分开。服务端同时核对任务、用户、会话、版本和可用动作。`actions` 为字符串数组，`action` 仅限 `cancel`（本地停止监听，远端仅在声明且获授权时尝试，受理不等于停止）、`resume`（恢复未终态监听）、`ack`（记录结论）、`retry_wakeup`（重投未 ACK 通知）、`compensate`（受控补偿）。旧取消路由不得绕过远端授权。审核记录存长任务库，操作者由服务端确定。
- 依纳管规范与申请书：按调用返回声明 `family/watchTool` 及兼容格式识别，不按工具名；按用户、会话、去重键登记，固化 Agent 侧连接与授权。WATCH 以租约、代次和执行令牌直接调用原服务，零模型；未知态、失权、无法消解的证据冲突、监听或投递重试耗尽转 `NEEDS_HUMAN`，持久暂停对应动作，重启不误恢复。人工状态是管理投影，不覆盖已锁终态。保留超时、证据多源印证、版本/校验和与证明链、终态锁和同事务派生 WAKEUP；未终态结果仍 409。默认只幂等写回原会话，显式解读无工具，失败回退。
- `compensate` 仅已失败/取消且声明 `compensateTool`、原服务注册并经本机授权时可选，展示服务、工具和影响，原因必填、二次确认。只用固化连接与 `{handle,reason}`，不接受外部命令、工具名或自由参数。长任务 SQLite 事务按任务作用域与操作 CAS 去重，先记执行中再调用，单次限时、默认最多一次；成功记脱敏 `undo_ref`，失败、崩溃或不明转人工，禁止盲重放。所有处置留审计，不重提交原作业、不改锁定结果。

## 5. 文件清单、并行任务和验收

`R/` = `src/react_agent/`，`L/` = `src/react_agent/long_tasks/`，花括号逐项展开。下表为**独占写集**，均仅依赖本文契约，可同时开发，用替身联调；跨界问题交对应负责人。依赖沿用 `pyproject.toml` 的 FastAPI、Pydantic v2、PyYAML、httpx、LangGraph、uvicorn、可选 mcp 与 pytest/pytest-asyncio，无新增包。

| ID / 优先级 | 职责与验收 | Source Files |
|---|---|---|
| T01 P0 项目基础设施 | 仅配置、新字段装配、启动入口、令牌脚本与中文文档；兼容旧格式，不做热切换。放行两份管理文档，忽略秘密/备份 | `.gitignore`、`config.example.yaml`、`pyproject.toml`、`scripts/agent.sh`、`README.md`、`DEPLOYMENT.md`、`R/{cli,config,factory,skills,harness,tools/mcp}.py`、`tests/{test_agent_script,test_admin_assembly}.py` |
| T02 P0 管理数据与权限 | 完整 DTO 转换、离线校验、版本/备份/回滚、鉴权脱敏；测越界、跨站、旧凭据和写失败 | `R/{admin_models,admin_store,admin_security}.py`、`tests/{test_admin_store,test_admin_security}.py` |
| T03 P0 API 与热切换 | 四路由、运行投影、闸门与资源交接；测忙时、候选失败、重启一致与单调度 | `R/{api,admin_service,runtime,capabilities}.py`、`tests/{test_admin_api,test_admin_service}.py` |
| T04 P0 静态中文页面 | 五栏、长任务、风险确认与冲突处理；测试管理入口与原会话返回 | `R/static/{index.html,app.js,admin.html,admin.js,styles.css}`、`tests/test_static_admin.py` |
| T05 P0 长任务增强 | 暂停/依赖检查、审核、人工处置与补偿；测恢复、证据、投递、重复确认和不明结果 | `L/{manager,store,observer,nominator,state_equiv,payload,mcp_client,intervention}.py`、`tests/{test_long_task_intervention,test_long_task_compensation}.py` |

```mermaid
graph LR
  C[冻结接口契约] --> T01 & T02 & T03 & T04 & T05
  T01 & T02 & T03 & T04 & T05 --> V[离线联合验收]
```

联合验收按 PRD 使用临时 YAML/SQLite、模型与 MCP 替身，核验下一请求真实行为及重启一致，回归 SSE、会话、工具、任务、CLI、`build_agent()` 和部署脚本。边界：只支持可信本机单进程，不承诺多租户或远端副作用严格一次。
