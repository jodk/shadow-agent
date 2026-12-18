# 本机部署与检查

适用于 macOS / Linux、Bash 3.2+、Python 3.10+（推荐 3.12，含 `venv`、SQLite FTS5）及 curl。以下命令在仓库根目录执行。默认单进程、本机监听，不要让多个服务同时使用同一套 SQLite 文件。

## 首次启动

```bash
scripts/agent.sh install      # 创建或复用 .venv，安装基础依赖
scripts/agent.sh init         # 从示例独占创建 config.yaml，已存在则报错并保留
scripts/agent.sh check        # 离线校验，不打开业务数据库
scripts/agent.sh start        # 再次检查，exec 前台运行服务
```

已有配置跳过 `init`。默认网页为 `http://127.0.0.1:8000/`。另开终端运行：

```bash
scripts/agent.sh health       # GET /health，查看 Runtime 状态；请求失败返回非零
base=http://127.0.0.1:8000
curl -fsS "$base/api/tools"
curl -fsS "$base/api/tasks"
# 将 TASK_ID 替换为列表中的任务 id
curl -fsS "$base/api/tasks/TASK_ID"
curl -i "$base/api/tasks/TASK_ID/result"  # 未终态返回 HTTP 409
```

探针只请求服务，不读取配置、不启动调度、不调用模型，也不验证模型密钥。用 Ctrl+C 或向前台进程发送 SIGTERM，等服务退出后再重启。不要用多个 worker 或自动重载重复启动调度器。

## 管理台与授权

1. `admin.enabled` 默认开启。`check` 只检查配置和已有令牌，不创建文件。`start` 验证通过后按 `admin.token_file` 独占创建随机令牌，默认在配置目录下的 `data/admin-token`。已有令牌会复用。手动启动服务前也可先运行 `scripts/agent.sh admin-token create`。
2. 同一系统用户另开私密终端，设置和启动时一致的 `AGENT_CONFIG`、`AGENT_VENV`，运行 `scripts/agent.sh admin-token show`。只有 `show` 输出令牌，查看无需在新终端导入模型密钥。不要重定向到文件、共享终端或 CI 日志。
3. 从聊天页进入「管理」，或访问 [默认管理地址](http://127.0.0.1:8000/admin)。端口改动时按实际端口访问。粘贴令牌后核对顶部版本和模型。令牌只在页面内存中使用，刷新后需重新授权。仅允许本机回环直连，浏览器须同源。服务关闭 Uvicorn 代理头信任，管理请求拒绝转发头。不要给管理台配置转发代理、隧道或公网入口。
4. 文件必须归服务用户所有，权限为 `0600`，不能使用符号链接。脚本遇到不安全令牌时停止启动。先核对文件来源与路径，再修正权限。怀疑泄露时立即停机，安全移走旧令牌，运行 `scripts/agent.sh admin-token create` 后重启，用 `show` 取得新令牌。不要将旧令牌留在项目或备份中。要关闭管理访问，在配置中将 `admin.enabled` 设为 `false` 后重启。

**授权相当于允许以服务账户执行本地代码。** 只授权给可信管理员，并使用权限受限的系统账户。应用候选配置就可能导入插件或目录 Skill 中的 Python、启动 stdio 程序、连接外部 MCP。先核对模块实际路径、程序来源、参数、目标域名和凭据范围。模型调用可能将会话内容、工具结果发给外部服务并产生费用。应用失败或配置回退都无法撤销已发生的外部操作。

### 保存与验证

在「模型」「提示词」「Skill」「插件」「MCP」编辑后，点「保存并应用」并确认风险。成功后核对版本、当前模型与运行能力，回到原会话发起新请求。可用 `/brief` 验证已启用且允许手动调用的 `brief` 技能。只想丢弃草稿时点「放弃修改」。保存会一次提交五类配置，服务运行时请勿并行手改 YAML。

- 遇到 `401` 或 `403`，核对令牌、管理开关、直连来源、主机名和端口。`422` 按字段提示修改。
- 遇到 `409`，按提示等请求空闲，或先处理依赖旧连接的任务。若磁盘配置已被外部修改，先停机核对版本，再检查并启动。`412` 表示其他提交已更新配置，请刷新后重新核对编辑。
- 在「长任务」核对会话、状态、终态证据和通知记录。停止本地监听不保证远端作业停止。修复授权或确认原因后再恢复监听或重投通知。远端补偿可能改变真实数据，结果未知时先查远端记录，避免重复操作。

### 回退上一次配置

成功保存后，上一版位于 `<配置路径>.bak`，例如 `config.yaml.bak`。备份可能包含明文凭据，务必限制权限。先停止前台服务，确认没有其他进程使用同一配置和数据库，核对旧版 MCP 连接、凭据和未完成任务的依赖。以下命令在项目根目录执行，使用与启动相同的环境变量。先校验备份，再用同目录临时文件替换当前配置。

```bash
(
  set -eu
  umask 077
  cfg=${AGENT_CONFIG:-"$PWD/config.yaml"}
  test -f "$cfg.bak" && test ! -L "$cfg.bak" || exit 1
  AGENT_CONFIG="$cfg.bak" scripts/agent.sh check
  tmp=$(mktemp "$cfg.tmp.XXXXXX")
  trap 'rm -f "$tmp"' EXIT
  cat "$cfg.bak" > "$tmp"
  mv -f "$tmp" "$cfg"
  scripts/agent.sh check
) && scripts/agent.sh start
```

另开终端运行 `scripts/agent.sh health`，登录管理台核对版本、模型和任务状态。回退只恢复 YAML 和其中的内联 Skill，保留 SQLite 会话、任务记录、外部文件和管理令牌。首次保存前没有 `.bak` 时使用自行保管的可信配置副本。

## 修改配置

| 环境变量 | 默认值 | 作用 |
| --- | --- | --- |
| `AGENT_PYTHON` | `python3` | 新建虚拟环境的解释器，例如 `python3.12` |
| `AGENT_VENV` | 仓库下 `.venv` | 专用虚拟环境目录，不需要手动激活 |
| `AGENT_CONFIG` | 仓库下 `config.yaml` | 初始化、校验、启动、令牌命令和管理台使用的配置文件 |
| `AGENT_HOST` / `AGENT_PORT` | `127.0.0.1` / `8000` | 监听与探针地址；在两个终端保持一致 |

可先执行 `export AGENT_CONFIG="$HOME/.myagent/config.yaml" AGENT_PORT=8100`。环境变量中的相对路径从调用目录解析；YAML 中的数据库、日志、REST 文件和 Skill 路径相对于配置文件所在目录。修改后先 `check` 再重启。

- [示例配置](config.example.yaml) 保留单模型离线启动方式。聊天前设置模型地址与名称，将密钥改成 `api_key: "${OPENAI_API_KEY}"`，在启动环境中注入密钥。模型密钥只展开完整的 `${变量名}`。旧 `model` 映射为 `default`，首次管理保存转为 `models`。两者同时存在时优先读取 `models`。`active` 必须匹配唯一预设 `id`。服务只为选中模型创建客户端，变更进程环境后重启。
- 管理台可直接查看和编辑完整合法的模型密钥引用（如 `${MODEL_KEY}`），不显示展开值；其他模型密钥、MCP 请求头和环境变量只显示配置状态。目标不变时留空保留，清除需确认。更换地址、传输、命令、参数或标识后，重新核对授权并显式填写所需凭据。建议用环境变量引用，直接输入的明文会保存在配置及后续备份中。不要把秘密写入 URL、进程参数、提示词或 Skill 正文。
- 系统提示词之后按 `(order, name)` 排列可用分段。`skills.inline` 只存纯文本，正文中的路径、代码与文档头按文字处理。`disable_model_invocation: true` 关闭自动命中，`user_invocable` 控制 `/名称` 入口，注入受本轮预算限制。`skills.directories` 支持独立 Markdown、`SKILL.md` 和 `skill.yaml` 包，移除引用保留文件。
- `harness.disabled_modules` 先排除不允许导入的模块。全部停用时将 `plugin_modules` 的所有条目放进该列表。旧 `enabled_plugins` 按插件名过滤已导入的贡献，空列表保留所有已启用插件。
- 执行 `scripts/agent.sh install mcp` 安装或更新 MCP SDK（`>=1.30,<2`），向量扩展用 `scripts/agent.sh install vector`，同时安装用 `scripts/agent.sh install mcp,vector`。`agent.vector_enabled: true` 可能触发模型下载。示例默认关闭向量和跨会话召回。
- `tools.mcp_servers` 支持 `stdio`、`sse`、`http`、`streamable_http` 和 `streamablehttp`。`enabled` 默认开启，设为 `false` 跳过连接和部署依赖检查。启用时核对 `headers`、`env` 中的环境变量，直接配置最终地址，避免跨源跳转。`lazy_tools` 只延迟公开工具定义，启动仍要连接服务，本轮加载权限不跨请求。
- **终态投递**：`long_tasks.wakeup.invoke_model: false`（默认）只写回原会话。改为 `true` 后，会话投递适配器可把终态信息发给模型做无工具解读，可能产生费用并将数据发往模型服务。WATCH 调度器始终不调用模型。

## 数据与排错

- 若自行构建 wheel，请使用不含旧 `build/lib/` 的干净源码目录，避免已迁移或删除的模块被再次打包。
- 默认 `data/` 下保存会话原文、任务记录和滚动日志。关闭跨会话召回不等于不落盘。限制配置、数据目录和备份权限，不要提交或公开它们。长任务可能保存连接凭据；有认证头时在首次提交前安全注入并保管稳定的 `ASYNC_TASK_CRED_ENC_KEY`，否则认证头可能以明文落盘。它不加密整个数据库。
- 保持本机监听。管理令牌只用于管理接口，不能保护其他会话或任务接口。不要把服务暴露到公网。
- `check` 失败时按提示检查 Python、依赖、变量、路径和写权限；它不访问远端 MCP 或模型。`health` 连接失败时检查前台启动日志、端口占用及两个终端的地址设置。服务健康但对话失败时再检查模型配置与权限。
