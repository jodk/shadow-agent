# Wheel 安装包专项验收

2026-12-18，macOS / Python 3.12.0。第 1 轮 **6 组通过，0 失败**。Send To: **NoOne**。

仓外新目录仅复制当前 `pyproject.toml`、`README.md` 和 `src/react_agent`（排除缓存），不沿用 `build/`、egg-info。构建与安装分别用新建的 `venv --without-pip`，逐项软链借用 `.venv` 中的 pip 和依赖，排除项目本体、项目元数据、editable 和 `.pth`。清空继承环境（含 `PYTHONPATH`），使用临时 HOME、配置和数据库。以下为关键命令，`B`、`P` 分别指两个环境的 Python：

```sh
(cd src-copy && "$B" -m pip wheel --no-deps --no-build-isolation --disable-pip-version-check --no-index -w ../dist .)
cd check  # 仓外验收目录，仅放临时用例及复制的 demo.py、server.py 等
"$P" -m pip install --no-compile --no-index --no-deps --disable-pip-version-check ../dist/*.whl
"$P" -m react_agent --help
"$P" -m react_agent --config offline.yaml tools
"$P" -m react_agent --config offline.yaml tasks
"$P" -B demo/demo.py
```

| 检查 | 实测结果 |
|---|---|
| 归档 | `zipfile` 校验 CRC、文件清单和内容。54 个 Python 文件、12 个静态文件（含 5 个 vendor）与源码逐字节一致。含 `agent/`、`admin/`、`runtime/`、`memory/`；无旧 `agent.py` 或迁出的 8 个根模块。 |
| 安装来源 | 安装前 `find_spec("react_agent")` 为空；安装后 `direct_url.json` 指向本次 wheel，SHA-256 匹配。验收进程加载的 51 个项目模块 `__file__` 解析后均在新环境 `site-packages/react_agent/` 下。 |
| 公开入口 | 根 `__all__` 顺序及对象、Agent 协议与实现、运行时、记忆、长任务惰性导出、工厂与 `create_app` 导入通过；两个异步构建函数签名符合设计。 |
| CLI | 帮助列出四个子命令。临时旧式 `model` 配置下，`tools` 列出模块及文件插件的 3 个工具（`register`、`PLUGIN`、`create_plugin`）；`tasks` 缺库不建库，写入测试 WATCH 后返回 8 字段摘要，库文件未变。 |
| 页面与资源 | `TestClient(create_app(config_path=…))` 启停正常，健康和工具可查。`/`、`/admin` 和全部 12 条静态路径均为 200，响应与源码一致；管理台 `no-store`，缺失资源 404。 |
| 离线 MCP | MCP 1.30.0、LocalModel、真实 stdio 子进程。任务调度后 WATCH 从版本 0 查到 RUNNING，重启后携版本 1 查到 SUCCEEDED，原会话仅一次 WAKEUP DONE。 |

产物 `learning_react_agent-0.1.0-py3-none-any.whl`，SHA-256 `3369c05f7730fb4417a081ef33f2a496b576704bc190ad38a0dfb614f87837b5`。

限制：复用现有依赖，未验从零解析依赖或其他平台；HTTP 为进程内 ASGI，未验浏览器渲染。禁用向量，未访问真实凭据、模型或外部服务。仅见 LangChain 待弃用警告。全套 pytest 与新增回归由并行 QA 负责。
