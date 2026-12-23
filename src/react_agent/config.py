"""从 YAML 读取配置，校验字段并解析明确指定的模型密钥引用。"""

from contextlib import closing, suppress
from importlib.util import find_spec
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class _ModelSettings(BaseModel):
    """预设与运行时共用的字段。预设保留密钥引用，只有当前模型需要解析。"""

    base_url: str
    api_key: str = Field(repr=False)
    model: str
    temperature: float = Field(default=0.2, allow_inf_nan=False)
    timeout_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)


class ModelConfig(_ModelSettings):
    """当前生效模型的运行时配置，密钥在构造时解析一次。"""

    @field_validator("api_key")
    @classmethod
    def resolve_api_key(cls, value: str) -> str:
        """只解析完整的环境变量引用，明文值保持原样。"""
        match = ENV_REFERENCE.fullmatch(value)
        if not match:
            return value
        name = match.group(1)
        key = os.getenv(name)
        if not key or not key.strip():
            raise ValueError(f"model.api_key 引用的环境变量 {name} 未设置或为空")
        return key


class ModelPreset(_ModelSettings):
    """一个可切换的模型预设，id 用于选择，name 仅用于展示。"""

    id: str = Field(pattern=r"^\S+$")
    name: str = ""


class ModelsConfig(BaseModel):
    """模型预设集合，选中项必须唯一且存在。"""

    active: str
    presets: List[ModelPreset] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_selection(self) -> "ModelsConfig":
        """在构造客户端前检查唯一性和当前选择。"""
        ids = {preset.id for preset in self.presets}
        if len(ids) != len(self.presets):
            raise ValueError("models.presets 中的 id 不能重复")
        if self.active not in ids:
            raise ValueError("models.active 必须对应一个已有的模型预设")
        return self

    @property
    def selected(self) -> ModelPreset:
        """返回已校验的当前预设。"""
        return next(item for item in self.presets if item.id == self.active)

    @property
    def selected_config(self) -> ModelConfig:
        """返回已解析环境变量的当前模型配置。"""
        return ModelConfig.model_validate(self.selected.model_dump())


class AdminConfig(BaseModel):
    """本机管理入口。路径以实际配置文件所在目录为基准，令牌不写进 YAML。"""

    enabled: bool = True
    token_file: str = Field(default="./data/admin-token", min_length=1)

    def token_path(self, config_path: Path) -> Path:
        """按配置目录定位令牌，禁止目录链接将令牌引向其他位置。"""
        path = config_path.resolve().parent / self.token_file
        if any(parent.is_symlink() for parent in path.parents):
            raise ValueError("管理令牌所在目录不能是符号链接")
        return path


def load_admin_config(path: Path) -> AdminConfig:
    """单独查看令牌的终端不一定有模型密钥，仅读取管理段，避免加载业务配置。"""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("配置文件应为 YAML 对象")
        return AdminConfig.model_validate(raw.get("admin", {}))
    except (yaml.YAMLError, UnicodeError, ValidationError):
        raise ValueError("无法读取管理配置，请检查 YAML 和 admin 字段") from None


def read_admin_token(path: Path) -> str:
    """从已打开的文件描述符验证归属和权限，拒绝链接、管道与不安全文件。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ValueError("未找到管理令牌，请先执行 scripts/agent.sh admin-token create") from None
    except OSError:
        raise ValueError("无法安全打开管理令牌，请检查路径、权限及符号链接") from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("管理令牌必须是当前用户拥有的普通文件，权限须为 0600")
        raw = os.read(fd, 1025)
    finally:
        os.close(fd)
    # 限长且只接受可打印的令牌字符，防止 show 误把其他文件内容输出到终端。
    if not re.fullmatch(rb"[A-Za-z0-9_-]{32,1023}\n?", raw):
        raise ValueError("管理令牌格式无效，请检查 token_file 或停机后重新生成")
    return raw.strip().decode("ascii")


def ensure_admin_token(path: Path) -> None:
    """首次启动才创建令牌。写完后以硬链接独占发布，并发启动也不会覆盖旧令牌。"""
    if not path.exists() and not path.is_symlink():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, prefix=".admin-token-") as tmp:
            tmp.write((secrets.token_urlsafe(32) + "\n").encode("ascii"))
            tmp.flush()
            os.fsync(tmp.fileno())
            # 并发创建时以先完成者为准，随后统一检查最终文件。
            with suppress(FileExistsError):
                os.link(tmp.name, path)
    read_admin_token(path)


class AgentConfig(BaseModel):
    """Agent 行为配置。

    配置类把原始 YAML 字典转换成结构化对象。后续代码可以使用
    ``config.agent.max_steps`` 这样的点号语法访问字段，而不必反复写
    ``data["agent"]["max_steps"]``。
    """

    system_prompt: str = "You are a helpful assistant."
    max_steps: int = Field(default=10, ge=1)
    # 模式由每轮用户消息的意图决定。这里仅配置计划长度上限。
    max_plan_steps: int = Field(default=6, ge=1, le=32)
    memory_db: str = "./data/memory.db"
    checkpoint_db: str = "./data/agent_checkpoints.db"
    recent_messages: int = Field(default=8, ge=1)
    keyword_memory_limit: int = Field(default=5, ge=0)
    vector_memory_limit: int = Field(default=5, ge=0)
    fused_memory_limit: int = Field(default=8, ge=0)
    rrf_k: int = Field(default=60, ge=1)
    # 新会话默认只使用自己的消息。跨会话长期记忆必须显式开启，
    # 避免历史任务污染当前问题。
    cross_session_memory: bool = False
    vector_enabled: bool = True
    embedding_model: str = "shibing624/text2vec-base-chinese"
    # 默认固定使用 CPU。macOS Apple Silicon 虽然支持 MPS，但
    # SentenceTransformer/PyTorch 在后台线程中使用 MPS 时，某些版本组合会触发
    # 原生 segmentation fault；这种崩溃无法被 Python 的 try/except 捕获。
    embedding_device: str = "cpu"
    vector_workers: int = Field(default=1, ge=1, le=4)
    # 无论能力检索结果如何都向模型暴露的高频核心工具。
    always_tools: List[str] = Field(default_factory=list)
    capability_keyword_limit: int = Field(default=10, ge=0)
    capability_vector_limit: int = Field(default=10, ge=0)
    capability_vector_min_score: float = Field(default=0.45, ge=-1, le=1)
    capability_vector_score_gap: float = Field(default=0.10, ge=0, le=2)
    capability_skill_limit: int = Field(default=3, ge=0)
    capability_tool_limit: int = Field(default=8, ge=0)
    capability_rrf_k: int = Field(default=60, ge=1)
    capability_skill_token_budget: int = Field(default=2000, ge=0)
    capability_tool_token_budget: int = Field(default=3000, ge=0)

class RestToolsConfig(BaseModel):
    """REST 工具文件列表。"""

    # ``default_factory=list`` 每次创建对象时都会新建一个列表。
    # 如果直接写 ``files: List[str] = []``，多个配置对象可能意外共享同一个可变列表。
    files: List[str] = Field(default_factory=list)


class MCPServerConfig(BaseModel):
    """一个 MCP Server 的启动信息。

    ``Optional[str]`` 表示值可以是字符串，也可以是 ``None``。这适合
    ``stdio`` 和 HTTP 两类传输方式：前者通常需要 command，后者通常需要 url。
    """

    name: str
    enabled: bool = True
    transport: str = "stdio"
    command: Optional[str] = None
    args: List[str] = Field(default_factory=list)
    url: Optional[str] = None
    # HTTP/SSE 连接请求头。值支持 ``${ENV_VAR}`` 占位符，运行时再展开。
    headers: Dict[str, str] = Field(default_factory=dict, repr=False)
    # stdio 子进程环境变量。值同样支持 ``${ENV_VAR}`` 占位符。
    env: Dict[str, str] = Field(default_factory=dict, repr=False)
    # 以谁的身份调用 MCP 工具（透传给连接上下文）。
    on_behalf_of: Optional[str] = None
    # 授权范围，仅写入连接上下文摘要/请求头，不会进入工具返回体。
    scope: List[str] = Field(default_factory=list)
    # 捕获的连接上下文有效期（秒）；None 使用 long_tasks.conn_ctx_ttl_seconds。
    conn_ctx_ttl_seconds: Optional[float] = None
    # 连接凭据延续模式：carryover / server / delegated。
    auth_mode: str = "carryover"
    # 默认使用 mcp__server__tool 命名空间，避免多个 Server 的同名工具冲突。
    namespace_tools: bool = True
    # 连接失败时是否自动按指数退避重连。
    reconnect: bool = True
    reconnect_attempts: int = Field(default=3, ge=0)
    reconnect_base_delay_seconds: float = Field(default=0.5, ge=0)
    call_timeout_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    # 启动时只加载工具目录；具体工具可以通过 load_tools 按需拉取。
    lazy_tools: bool = False


class ToolsConfig(BaseModel):
    """所有工具来源的配置。"""

    # ``Field(default_factory=RestToolsConfig)`` 会在缺少 rest 配置时，
    # 自动创建一个默认的 RestToolsConfig 对象。
    rest: RestToolsConfig = Field(default_factory=RestToolsConfig)
    mcp_servers: List[MCPServerConfig] = Field(default_factory=list)


class InlineSkillConfig(BaseModel):
    """受管 Skill 只接受文本与路由元数据，禁止混入 Python 模块或文件路径。"""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[^\s/<>\"\\]+$")
    description: str = ""
    keywords: List[str] = Field(default_factory=list)
    body: str = Field(pattern=r"\S", repr=False)
    enabled: bool = True
    disable_model_invocation: bool = False
    user_invocable: bool = True


class SkillsConfig(BaseModel):
    """已有目录 Skill 与管理台维护的纯文本 Skill 共用检索入口。"""

    directories: List[str] = Field(default_factory=list)
    inline: List[InlineSkillConfig] = Field(default_factory=list)


class HarnessConfig(BaseModel):
    """Harness 扩展层配置。

    插件模块采用 Python import 路径或文件路径加载；空列表表示只使用内置
    默认行为。
    """

    plugin_modules: List[str] = Field(default_factory=list)
    # 按模块排除导入，区别于按插件名称筛选贡献的旧 enabled_plugins。
    disabled_modules: List[str] = Field(default_factory=list)
    enabled_plugins: List[str] = Field(default_factory=list)
    prompt_sections: List[Dict[str, object]] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_disabled_modules(self) -> "HarnessConfig":
        """防止拼错停用项后仍然执行模块的顶层代码。"""
        if not set(self.disabled_modules).issubset(self.plugin_modules):
            raise ValueError("harness.disabled_modules 只能包含 plugin_modules 中的模块")
        return self


class WakeupConfig(BaseModel):
    """终态唤醒投递策略。"""

    # 默认只写回原会话；显式开启后由投递适配器解读，WATCH 调度器不调用模型。
    invoke_model: bool = False
    first_delay_seconds: float = Field(default=5.0, ge=0)
    max_retries: int = Field(default=10, ge=0)
    ack_timeout_seconds: float = Field(default=60.0, ge=1)


class LongTasksConfig(BaseModel):
    """MCP 异步长任务固化调度配置。"""

    enabled: bool = True
    db_path: str = "./data/long_tasks.db"
    scan_interval_seconds: float = Field(default=1.0, gt=0)
    lease_seconds: float = Field(default=90.0, gt=0)
    call_timeout_seconds: float = Field(default=60.0, gt=0)
    fixability_threshold: float = Field(default=0.8, ge=0, le=1)
    conn_ctx_ttl_seconds: float = Field(default=86400.0, gt=0)
    wakeup: WakeupConfig = Field(default_factory=WakeupConfig)


class RuntimeConfig(BaseModel):
    """Agent Harness 运行时配置。

    这一层对应参考项目中的 AgentManager/Runtime 概念：配置文件不仅描述模型，
    还描述 Agent 的身份、缓存策略和长任务是否随应用自动启动。
    """

    enabled: bool = True
    name: str = "react-agent"
    description: str = ""
    refresh_on_change: bool = True
    auto_start_long_tasks: bool = True
    cache_enabled: bool = True
    cache_max_size: int = Field(default=8, ge=1)


class LoggingConfig(BaseModel):
    """应用日志配置。

    日志同时支持控制台和滚动文件。文件达到 ``max_bytes`` 后会自动切分，
    最多保留 ``backup_count`` 个历史文件，避免学习项目长期运行后占满磁盘。
    """

    level: str = "INFO"
    console: bool = True
    file: Optional[str] = "./data/agent.log"
    max_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    backup_count: int = Field(default=5, ge=0)

    @field_validator("level")
    @classmethod
    def validate_level(cls, value: str) -> str:
        """把日志级别统一为大写，并拒绝拼写错误的值。

        ``@field_validator("level")`` 是装饰器：它把下面的普通函数注册成
        ``level`` 字段的校验函数。``@classmethod`` 表示调用时通过 ``cls``
        接收当前模型类，而不是通过实例 ``self`` 接收对象。
        """
        normalized = value.upper()
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if normalized not in allowed:
            raise ValueError(f"日志级别必须是以下值之一: {', '.join(sorted(allowed))}")
        return normalized


class AppConfig(BaseModel):
    """应用总配置。

    嵌套的 Pydantic 模型让 YAML 的层级结构映射为 Python 对象层级。
    例如 YAML 的 ``agent.max_steps`` 最终对应 ``config.agent.max_steps``。
    """

    models: ModelsConfig
    admin: AdminConfig = Field(default_factory=AdminConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    harness: HarnessConfig = Field(default_factory=HarnessConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    long_tasks: LongTasksConfig = Field(default_factory=LongTasksConfig)

    @property
    def model(self) -> ModelConfig:
        """返回当前生效模型，供模型客户端和运行时诊断使用。"""
        return self.models.selected_config


def load_config(path: Path) -> AppConfig:
    """从 YAML 文件加载配置并交给 Pydantic 校验。

    ``Path`` 是 pathlib 的路径对象；``read_text`` 负责打开、读取并关闭文件。
    ``yaml.safe_load`` 把 YAML 文本解析为 Python 字典、列表、字符串等基础对象，
    ``model_validate`` 再把这个对象转换成 AppConfig 并执行字段校验。
    """
    # ``or {}`` 保证空 YAML 文件也会得到字典，而不是 None。
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(data)


def check_deployment(path: Path) -> AppConfig:
    """部署前离线检查：不连接外部服务、不导入插件、不打开业务库。"""
    try:
        config = load_config(path)
    except ValidationError as exc:
        # 默认异常包含原始配置片段，终端只应显示字段名及校验原因。
        errors = exc.errors(include_input=False, include_url=False)
        message = "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in errors
        )
        raise ValueError(f"配置校验失败：{message}") from None
    except (yaml.YAMLError, UnicodeError):
        raise ValueError("配置不是有效的 UTF-8 YAML，请检查缩进和编码") from None

    model = config.model
    endpoint = urlsplit(model.base_url)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
        raise ValueError("model.base_url 必须是有效的 HTTP(S) 地址")
    if not model.model.strip() or not model.api_key.strip() or model.timeout_seconds <= 0:
        raise ValueError("请填写 model.model、model.api_key 并设置正数 timeout_seconds")

    enabled_servers = [server for server in config.tools.mcp_servers if server.enabled]
    for server in enabled_servers:
        for value in (*server.headers.values(), *server.env.values()):
            for name in ENV_REFERENCE.findall(value):
                if not os.getenv(name, "").strip():
                    raise ValueError(f"MCP 引用的环境变量 {name} 未设置或为空")
        transport = server.transport.strip().lower()
        if transport == "stdio":
            if not server.command:
                raise ValueError("MCP stdio 缺少 command")
        elif transport in ("http", "streamable_http", "streamablehttp", "sse"):
            if not server.url:
                raise ValueError("MCP HTTP/SSE 缺少 url")
        else:
            raise ValueError("不支持的 MCP transport")
    if enabled_servers and find_spec("mcp") is None:
        raise ValueError("缺少 MCP 依赖，请执行 scripts/agent.sh install mcp")
    if config.agent.vector_enabled and (
        find_spec("chromadb") is None or find_spec("sentence_transformers") is None
    ):
        raise ValueError("缺少向量依赖，请执行 scripts/agent.sh install vector")

    base = path.resolve().parent
    for file in config.tools.rest.files:
        if not (base / file).is_file():
            raise ValueError(f"找不到 REST 工具文件：{file}")
    for directory in config.skills.directories:
        source = base / directory
        if not source.is_dir() and not (source.is_file() and source.suffix.lower() == ".md"):
            raise ValueError(f"找不到 Skill 目录：{directory}")

    # 如果初次启动尚未创建 data/，只检查最近的已有父目录，不改变文件系统。
    targets = [config.agent.memory_db, config.agent.checkpoint_db]
    if config.long_tasks.enabled:
        targets.append(config.long_tasks.db_path)
    if config.logging.file:
        targets.append(config.logging.file)
    if config.admin.enabled:
        # 检查阶段不生成令牌，避免误将日志、数据库或配置备份当作令牌文件。
        token = config.admin.token_path(path)
        reserved = {path.resolve(), Path(f"{path.resolve()}.bak")}
        reserved.update((base / target).resolve() for target in targets)
        if token.is_symlink():
            raise ValueError("管理令牌不能是符号链接")
        if token.resolve() in reserved:
            raise ValueError("管理令牌须使用独立文件")
        if token.exists():
            read_admin_token(token)
        else:
            targets.append(config.admin.token_file)
    storage_paths = [
        (base / target).resolve()
        for target in (
            config.agent.memory_db,
            config.agent.checkpoint_db,
            *(
                [config.long_tasks.db_path]
                if config.long_tasks.enabled
                else []
            ),
        )
    ]
    if len(storage_paths) != len(set(storage_paths)):
        raise ValueError("memory_db、checkpoint_db 和 long_tasks.db_path 必须使用不同文件")
    for target in targets:
        file = base / target
        if file.exists() and (not file.is_file() or not os.access(file, os.W_OK)):
            raise ValueError(f"存储路径不是可写文件：{file}")
        parent = next(p for p in file.parents if p.exists())
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            raise ValueError(f"存储目录不可写：{parent}")
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(content)")
    except sqlite3.Error as exc:
        raise ValueError("请使用支持 SQLite FTS5 的 Python") from exc
    return config
