# 管理台架构设计

## 1. 运行时切换

```mermaid
sequenceDiagram
    participant A as 管理员
    participant API as Admin API
    participant S as RuntimeSlot
    participant C as Candidate Runtime
    participant O as Active Runtime

    A->>API: 读取配置
    API->>S: 校验并提交完整编辑视图
    S->>C: 独立装配并启动
    C-->>S: 能力、模型和资源就绪
    S->>S: 原子写入配置
    S->>O: 停止接收新请求
    S->>S: 切换活动指针
    S->>O: 等待活动请求结束并释放资源
    S-->>API: 返回新版本状态
```

## 2. 数据投影

管理 API 只返回以下内容。

- 当前配置版本
- 模型预设的公开字段和密钥配置状态
- Prompt 分段
- Skill 元数据和调用限制
- MCP 公开连接字段和配置状态
- 插件贡献名称
- 活动 Runtime 的模型、工具、Skill 和 MCP 名称

模型密钥、MCP 请求头值、环境变量值、连接上下文、工具处理函数和提示词内部对象都不进入投影。

## 3. Skill 预览

`POST /api/admin/skills/preview` 只接收本次上传内容。服务端先限制请求体，再按文件类型解析。ZIP 使用临时内存或临时目录完成检查，拒绝绝对路径、路径穿越、符号链接、加密成员、重复归一化路径和超出解压限制的包。成功后返回单个 Skill 草稿。

## 4. 配置写入

配置提交携带磁盘原始字节摘要。服务端在原子替换前再次比较原始字节，避免覆盖外部修改。候选 Runtime 先启动，配置写入和指针切换失败时释放候选并保留当前 Runtime。

## 5. 会话权限

```text
GET /api/sessions/{session_id}/permissions
PUT /api/sessions/{session_id}/permissions
POST /api/chat/stream
```

聊天请求可以携带权限模式，也可以复用会话当前选择。模式值只有 `full_access` 和 `ask_for_approval`。工具边界再次校验该值，前端传入值不能直接授权工具执行。
