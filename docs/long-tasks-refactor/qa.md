# 长任务内部重构｜独立验收

**第 1 轮通过。Send To: NoOne**

全量回归 **299 项通过，0 失败，0 跳过，1 条告警**，耗时 16.96 秒，退出码 0。改造前基线 286 项，工程回归 297 项，本轮新增 2 项，未改动既有断言。无需第 2 轮。

## 新增测试

`tests/test_long_task_manager.py` 通过 `run_once()` 驱动已编译的调度图，使用内存 SQLite：

- **WATCH**：用 `set_tools()` 替换同名工具后，无连接上下文的旧任务只调用新工具，并持久化新状态版本。
- **WAKEUP**：适配器拒收时不立即改投旧回调。移除适配器并更换回调后，到期重试向新回调传递原用户、会话、父任务、终态、结果和同一 `wakeupKey`，通知完成。

## 回归范围与限制

- 按白名单复制当前源码、测试、示例、脚本及项目元文件至临时目录，复用项目虚拟环境，`PYTHONPATH` 指向副本 `src`。按指定环境运行 `.venv/bin/python -m pytest -q --tb=short`，使用临时配置和临时或内存数据库，未复制真实 `config.yaml` 或 `data/`。
- 全套测试覆盖导入与声明兼容、并发去重、旧记录恢复、租约接管、证据冲突、终态事务回滚、ACK 前后恢复、会话幂等、管理处置与补偿；包含 Playwright + Chromium 的 `home`、`settings`、`keys`、`chat` 四个离线场景。
- 唯一告警与工程阶段一致：`langgraph/cache/base/__init__.py:8` 触发 `LangChainPendingDeprecationWarning`，提示 `allowed_objects` 默认值未来将变更。未验证生产服务或真实业务负载，未测量代码覆盖率。
