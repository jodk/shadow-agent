# 长任务内部重构交接

**工程审查 IS_PASS: YES**。原导入路径、配置、任务字典和 SQLite 格式保持兼容，在途任务无需迁移。参见[需求](prd.md)、[设计](design.md)和[步骤与测试](../runtime-upgrade.md#专利长任务步骤与测试映射)。

## 文件清单

以重构前工作区为基准，路径相对仓库根目录。`L` 代表 `src/react_agent/long_tasks`，花括号内各项分别展开。

| 变化 | 相对路径 | 依据 |
|---|---|---|
| 删除 3 个旧文件 | `L/{manager,store,nominator}.py` | 职责迁入下列同名子包。工厂、动态导入、示例和测试沿用模块名，子包显式导出兼容入口，无需保留两套实现。 |
| 新增共享规则 | `L/task_rules.py` | 合并时间、数值、终态、暂停、截止、租约、唤醒键及合同摘要逻辑，消除跨层对仓库私有函数的引用。 |
| 新增调度子包 | `L/manager/{__init__,core,dependencies,watch,poll,terminal,delivery}.py` | `core` 统一清理活跃键，`Poll` 集中令牌交接与重排，`Terminal` 处理锁定，`DeliverySteps` 负责投递。 |
| 新增仓库子包 | `L/store/{__init__,base,sqlite,rows,watch,terminal,wakeup}.py` | `SQLiteTaskStore` 持锁并管理事务，9 个委托写操作复用调用方连接，行读写和事件 SQL 集中在 `rows`。 |
| 新增提名子包 | `L/nominator/{__init__,submission,declaration,policy,contract,fixability}.py` | 新旧协议共用评分、连接捕获和候选组装。`parse_async_task_submission` 与 `parse_submission` 指向同一函数。 |
| 修改 | `L/{graph,observer,intervention}.py` | 两图改绑 `manager.watch` 和 `manager.delivery`，节点与路由不变。观察器和人工处置复用共享规则。 |
| 原位保留 | `L/{__init__,context,tools_base,conn_ctx,payload,state_equiv,proof,mcp_client,wakeup}.py` | 保留根包惰性入口、宿主上下文、协议工具、外部状态归一化、证明链和适配器边界。 |
| 新增测试与文档 | `tests/test_long_task_{contracts,manager}.py`、`docs/long-tasks-refactor/{prd,design,implementation,qa}.md` | 固化公开入口、新旧协议、旧仓库回调、事务回滚及编译后工具与回调替换行为，记录验收依据。 |
| 修改导读 | `README.md`、`docs/{runtime-upgrade,system_design}.md` | 更新职责入口、调用顺序和回归映射。 |

## 兼容边界

- 自动观察动态读取解析入口，严格匹配同一业务对象；显式解析保留旧别名。旧协议立即首查、单源证据、去重键保留 JSON 空格，新协议按策略首查、至少双源。统一这些差异会改变旧任务识别或查重结果。
- WATCH 可判定版本不可比，SQLite 仍对旧非数字版本按字符串比较。热更新允许兼容查找工具，人工处置须精确授权。测试和处置仍调用 `_advance_watch`、`_wakeup_{deliver,complete,fail}`、`_finalize_with_internal_evidence`，并依赖可替换的 `_mcp_call`、适配器和真实 `store._conn`。
- 终态锁与 WAKEUP 派生同事务。父行写入失败或 SQLite 触发整笔回滚时无残留子任务。`append_event` 沿用尽力写入，单条审计插入失败可缺失事件。
- 旧仓库缺少原子锁定或返回 `None` 时走 `update` 和回调。锁定成功但未派生时直接回调，拒绝或重复时不回调。已派生时优先使用适配器，缺失才调用旧回调。已 ACK 只补 DONE。按 `wakeupKey` 去重的是原会话消息，模型解读和任意回调可能重试。

## 验证

- 工程回归在隔离副本执行，基线 286 项通过，新增 11 项先在旧布局通过，集成后 297 项通过，无失败或跳过，1 条 LangChain 弃用预警。惰性检查以导入 `react_agent` 后为基准，提名未额外加载长任务图或 MCP SDK。
- 分组核对通过，覆盖 117 个调度差分场景、仓库事务与连接检查、1,110 个解析和 40 个合同策略对照。
- 主控验证 wheel 含全部 33 个长任务文件，68 个公开签名一致，CLI `--help` 通过。旧版离线 MCP `RUNNING` 任务由新包接手，再次重启后仅一条通知。固定场景的 205 条 SQL、39 个写事务与基线一致。
- 仅使用临时配置和数据库，未连接生产服务，未验证真实业务负载。[独立 QA 第 1 轮](qa.md)新增 2 项，全量 299 项通过（含浏览器），0 失败、0 跳过、1 条告警。
