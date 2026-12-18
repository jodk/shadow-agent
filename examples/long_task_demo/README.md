# 离线运行 MCP 长任务

在仓库根目录，用已安装本项目和 `mcp` extra 的 Python 执行：

```bash
python -B examples/long_task_demo/demo.py
```

首次准备环境可用 `python -m pip install -e '.[mcp]'`。安装后运行不需要网络、密钥、业务服务或 `config.yaml`。脚本用同一个 Python 自动启动 [FastMCP 子进程](server.py)，不用另开终端。

一次成功运行的关键输出：

```text
job-100 → SCHEDULED
WATCH since_state_version=0 → RUNNING
重启 Runtime，恢复 WATCH
WATCH since_state_version=1 → SUCCEEDED
WAKEUP DONE（会话 demo）：后台长任务 job-100 已到达终态: SUCCEEDED
共生成 3 条记录
```

1. [demo.py](demo.py) 用本地模型经 `runtime.run()` 调用 `submit_job`。工具通过真实 stdio 返回 `CallToolResult`，其中 `_meta["io.mcp.longtask"]` 声明查询工具和终态证据。`SCHEDULED` 只表示调度器已接手。
2. WATCH 通过 stdio 查询到 `RUNNING` 后，脚本关闭 Runtime，在临时目录写入报表，模拟业务完成。重启后不再提交；第二次查询的 `since_state_version=1` 来自保存的进度。
3. 调度器校验状态和报表引用后，WAKEUP 将终态写回 `demo` 会话，不调用模型。脚本检查只收到一条匹配原任务的通知，并等到投递状态为 `DONE`。

演示限时 30 秒。退出时关闭 Runtime 和 MCP 子进程，删除临时 SQLite 数据库及报表，不写仓库的 `data/`。
