# 插件开发指南与技能上传｜增量设计

依据[增量 PRD](prd.md)和[管理台契约](../admin-design.md)。**新增一个只读 JSON 预览接口、一份独立静态指南；唯一配置写入口仍是确认后的 PATCH。**

## Part A · 系统设计

### 1. 实现方案

沿用原生 DOM 的「快照 + 草稿」和 FastAPI 的「鉴权路由 → 纯解析 → 编辑视图」。浏览器严格解码，后端统一提取 YAML 安全字段；把不可信上传与能导入 Python 的目录 `SkillLoader` 隔离。无上传目录、数据库、构建步骤或新权限。插件指南以同源静态页嵌入，不将用户正文交给 Markdown 渲染器。

### 2. 文件清单（相对仓库根目录，三组独占写集）

| 组 | 新建 | 修改 |
|---|---|---|
| G 指南与交付 | `src/react_agent/static/plugin-guide.html`、`src/react_agent/static/plugin-guide.css`、`src/react_agent/static/plugin-guide.js`、`tests/test_plugin_guide.py` | `README.md`、`.gitignore` |
| B 后端 | `src/react_agent/admin/skill_preview.py`、`tests/test_skill_preview.py` | `src/react_agent/admin/routes.py`、`tests/test_admin_api.py` |
| F 前端 | 无 | `src/react_agent/static/admin.js`、`src/react_agent/static/admin.css`、`tests/static_admin.test.cjs`、`tests/test_static_admin.py` |

只读复用 `pyproject.toml`（已有 `static/*`）、`src/react_agent/api.py`（已有 `/static` 挂载）、`src/react_agent/admin/{security,models,service,store}.py`、`src/react_agent/{skills,factory}.py`。管理页控件由 JS 创建，无需改入口 HTML。

### 3. 数据结构与冻结接口

```mermaid
classDiagram
  class AdminUI {
    <<module>>
    +Object draft
    +Object snapshot
    +uploadSkill(File file)
    +appendItem(Array list, Object item)
    +save()
  }
  class AdminRoutes {
    <<module>>
    +preview_skill(Request request) JSONResponse
    +apply_config(Request request) JSONResponse
  }
  class SkillPreview {
    <<module>>
    +int MAX_FILE_BYTES
    +int MAX_REQUEST_BYTES
    +read_preview(Request request) SkillDraft
    +parse_skill(str filename, str content) SkillDraft
  }
  class SkillDraft {
    <<TypedDict>>
    +str name
    +str description
    +str body
    +list~str~ keywords
    +bool enabled
    +bool user_invocable
    +bool disable_model_invocation
  }
  class RuntimeSlot {
    +Path path
    +int active_requests
    +__init__(Path path, State state)
    +start()
    +project() dict
    +apply(dict body) dict
  }
  AdminUI ..> AdminRoutes : JSON
  AdminUI o-- SkillDraft : skills.inline
  AdminRoutes ..> SkillPreview : preview
  SkillPreview ..> SkillDraft : returns
  AdminRoutes --> RuntimeSlot : config
```

**B ↔ F：`POST /api/admin/skills/preview`**。只接受 `Content-Type: application/json`，沿用 `api()` 的内存 Bearer、同源、禁重定向、无缓存。不是写请求，不传 `confirm`、版本或其他草稿。请求严格为两个字符串，成功 `data` **直接是七字段草稿**，不再包 `skill`：

```json
{"filename":"SKILL.md","content":"---\nname: brief\nuser-invocable: true\ndisable-model-invocation: true\n---\n提炼三点。"}
```
```json
{"code":"OK","message":"操作成功","requestId":"req_01","data":{"name":"brief","description":"","body":"提炼三点。","keywords":[],"enabled":true,"user_invocable":true,"disable_model_invocation":true}}
```

- **前端**：`/admin#skills`「新增技能」旁放「上传技能」，单选 `.md`，提示将发送至本机预览。取消不操作；拒绝目录、多选、非 `.md`（大小写不敏感）和 `file.size > 262144`。在 `request()` 串行区内用 `arrayBuffer()` 和 `TextDecoder('utf-8', {fatal:true, ignoreBOM:true})` 保留开头 BOM，原样发送，不 trim、不换行转换。读取失败给中文提示；清空文件控件以便重选。
- **后端**：挂在现有 `_AdminRoute`，先 `authorize` 和读闸，再由仅接收 `Request` 的端点读 `request.stream()`；不走 `_confirmed_body`、自动 Body 绑定或无界 `request.json()`。总长上限 **2 MiB（2097152 字节）**，容纳最坏 6 倍 JSON 转义及文件名；可按 `Content-Length` 提前拒绝，逐块累加、超限即停，不信任声明长度。严格 UTF-8 解码 JSON，拒绝重复键、额外字段、非字符串及孤立代理码。`filename` 只作显示名来源，限 255 个 UTF-8 字节，须有非空主名和 `.md` 后缀，拒绝分隔符及控制字符，不解析路径。`len(content.encode('utf-8')) ≤ 262144`，**含 BOM、头和换行**，先计数再去一个起始 BOM。拒绝 NUL、纯空白正文。两端均不靠 MIME 猜测脚本内容。
- **错误**：统一 `admin_response`、`Cache-Control: no-store`，失败 `data:{}`，固定中文原因，不回显输入或记录文件名、正文、令牌、解析异常。沿用 `401 UNAUTHORIZED`、`403 FORBIDDEN`（含非 JSON）、`409 RUNTIME_BUSY`；两种超限均 `413 SKILL_TOO_LARGE`，信封/编码异常 `422 INVALID_REQUEST`，文件名、文本或头不合法 `422 INVALID_SKILL`。前端显示 `message`，失败不追加、不重试。

**B：纯解析规则**

1. 对齐 `skills.py` 的首行 `---` 与下一个独占行 `---`（允许行尾空白、LF/CRLF）。无起始标记则全文为正文；有头必须闭合，空头视为 `{}`，其余须单个 YAML 映射。保留结束行之后的原文，正文内后续分隔线和 `<script>` 都是文字。不要直接调用无资源限制的目录解析器。
2. 只对头使用 PyYAML。先遍历 `yaml.parse(..., Loader=yaml.SafeLoader)` 事件，**构造对象前**拒绝锚点、别名、显式标签、多文档、集合深度 > 8 或事件数 > 4096；用局部 SafeLoader 子类拒绝合并键、重复键和非字符串键，不改全局 loader。捕获 YAML、递归、数值与 Unicode 异常；拒绝解转义后的 NUL、非法 Unicode。未知键包括 `metadata`、`python_module`、`tools`、路径等仅丢弃，不回传、不拼入正文、不注册、不执行。
3. `name` 缺失或空白用文件主名，通用名 `SKILL.md`（忽略大小写）留空。摘要按非空 `description → whenToUse → when_to_use → ""`，均须字符串；关键词按 `keywords → triggers → []`，须非空字符串组成的数组（允许空数组）。`enabled=true`、`user_invocable=true`、`disable_model_invocation=false` 为缺省值；后两项同时识别连字符写法。仅接受明确布尔值或可明确判定的 `true/false`、`yes/no`、`on/off`、`1/0`，不以真值回退；同项两种拼写值冲突、类型不符均拒绝，不静默放宽权限。
**F：草稿与应用**。成功只 `appendItem(draft.skills.inline, data)` 一次，提示检查来源、正文和三个开关；不得 `reset`、替换同名项或改变目录、其他页草稿、凭据映射与运行快照。用表单 `value` / `textContent` 展示。允许补名、改名、删除；保存复用 `prepareChanges()`、二次确认与 `PATCH /api/admin/config`，请求为 `{baseRevision: snapshot.revision, changes: 五组完整编辑视图, confirm: true}`。服务端原有 `_Skill`、重名和候选装配校验仍为最终边界。成功才按完整响应 `reset`，冲突保留草稿，不自动重放。

**F ↔ G：`/static/plugin-guide.html`**。`/admin#plugins`「添加模块」旁的「插件开发文档」按钮切换页内阅读区（`aria-expanded`、带标题的同源 iframe，首次展开加载），提供独立打开链接；不改 hash、草稿、dirty 或令牌，不用跨窗消息。指南自带中文排版、移动端滚动、同源外链 CSS/JS，无 CDN、内联脚本或管理 API。`pre > code#greet-source` 放 HTML 转义后的完整 `greet.py`，复制按钮复制其 `textContent`，剪贴板不可用时支持手动选取。

指南按[插件实操](../runtime-upgrade.md#插件实操)给可直接运行的 `Plugin` + 异步 `Tool` 示例、参数 schema、返回值和离线验证；说明 `PLUGIN`、`create_plugin()`、`register(registry)` 三选一。逐步演示在启动配置同目录保存 `greet.py` → 添加 `./greet.py` → 筛选留空或填 `welcome` → 确认应用 →「当前插件与贡献」核对 `welcome` / `greet` → 停用并应用后贡献消失而路径保留。明确仅可信项目代码、导入即执行、筛选晚于导入、注册不等于调用授权。无代码上传入口。

### 4. 调用时序

```mermaid
sequenceDiagram
  actor U as 管理员
  participant UI as AdminUI
  participant R as AdminRoutes
  participant P as SkillPreview
  participant S as RuntimeSlot
  participant G as 静态指南
  S->>S: __init__(path,state) → start()
  UI->>R: GET /api/admin/config
  R->>S: 鉴权后 project()
  S-->>UI: 经 R 返回 revision、config、runtime，初始化草稿
  opt 展开插件文档
    UI->>G: GET /static/plugin-guide.html
    G-->>U: 阅读、复制、关闭，配置不变
  end
  U->>UI: uploadSkill(file)，检查大小并严格解码
  UI->>R: POST /api/admin/skills/preview
  R->>R: 鉴权、读闸，失败直接返回
  R->>P: read_preview(request) → parse_skill(filename,content)
  alt 超限或非法
    P-->>R: AdminError
    R-->>UI: 413 / 422，草稿不变
  else 预览成功
    P-->>R: SkillDraft
    R-->>UI: 200，appendItem 到 inline
    U->>UI: 核对、修改或删除草稿，确认保存
    UI->>R: PATCH /api/admin/config
    R->>S: 鉴权并确认后 apply(body)
    S-->>R: 校验版本与候选，成功才提交并切换
    R-->>UI: 成功刷新快照，失败保留草稿和原版本
  end
```

### 5. 边界与假设

单文件上限已定。预览不是文件存储，也不约束手工编辑后的 PATCH 大小；不从相邻 `skill.yaml` 读取元数据。首行独占 `---` 视为头起点，未闭合报错。文本可能影响模型，必须人工审核。模板与批量上传不在本期。无阻塞性待确认项。

## Part B · 并行实施

### 6. 依赖

复用 `pyproject.toml` 的 `fastapi>=0.110,<1`、`PyYAML>=6,<7`、`pydantic>=2.6,<3`、`httpx>=0.27,<1`、`pytest>=8,<9`、`pytest-asyncio>=0.23,<1`。浏览器验收沿用 Node + Playwright/Chromium。不新增依赖，不改打包声明。

### 7. 任务（Source Files 严格对应 §2 全组）

| ID | 名称及验收 | Source Files | 依赖 | 优先级 |
|---|---|---|---|---|
| T01 | 项目基础设施：静态指南入口、README、忽略规则；核验已有依赖声明和 wheel 包含三项资源。从 HTML 提取示例，在临时项目验证装配、执行 `greet` 和停用 | G（6 文件） | 无 | P0 |
| T02 | 鉴权预览与解析：测鉴权先于读流、分块超限、转义、BOM、恰好上限与多一字节、畸形头及权限；验证预览无副作用、确认应用及冲突 | B（4 文件） | 无 | P0 |
| T03 | 上传草稿与指南入口：用冻结响应及静态页替身测取消/重选、非法 UTF-8、开关回填、纯文本、切页保留其他草稿、确认前无 PATCH、失败不丢修改 | F（4 文件） | 无 | P0 |

### 8. 共享验收与交付

- 合流后仅用临时配置、令牌、数据库及离线替身。分别验证无头 `brief.md` 和上例 `SKILL.md`；后者应用刷新显示「文本技能」，`/brief 测试` 命中而模型不能自动调用；重名、过期版本不改原文件和运行版本。实测指南展开、复制、停用闭环。跑管理台静态、预览、配置应用与插件回归；浏览器跳过须单列。
- 后续由主控核对本轮及前几轮有效源码、运行依赖、测试与文档，含未跟踪必需文件。忽略真实配置、令牌、密钥、数据、数据库及旁文件、上传样本、备份、日志、临时文件、环境、缓存、构建及 IDE 杂项；不泛忽略 Markdown、示例配置、静态资源或测试夹具。忽略规则不能排除已跟踪文件，逐项审查 `git diff --cached --name-status`、`git diff --cached`、`git diff --cached --check`，干净检出复验。各组不提交、不回滚。

### 9. 依赖图

```mermaid
graph LR
  C[本文接口冻结] --> T01 & T02 & T03
  T01 & T02 & T03 --> V[合流验收与交付核对]
```
