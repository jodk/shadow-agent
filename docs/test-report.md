# QA 回归报告

本报告记录 Agent Runtime 新架构的回归范围。最终数字以当前工作树的测试命令输出为准。

- 配置只使用 `models.active` 和 `models.presets`
- Agent 策略由最近一条用户消息推断
- 会话权限由页面选择并由工具边界校验
- Markdown 与 ZIP Skill 预览经过安全限制
- API、CLI、聊天服务和管理台共享 `AgentRuntime`
