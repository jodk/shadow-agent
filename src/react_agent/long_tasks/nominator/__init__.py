"""把提交响应解析为可交给确定性调度器的 WATCH 任务，不执行外部调用。

优先校验 ``_meta["io.mcp.longtask"]``，无声明才兼容旧版字段。任务身份、
监听模板和策略可来自协议；连接上下文只能由调用方从 Agent 注册表捕获。
"""
from .contract import build_contract, build_watch_args, normalize_terminal_definition
from .declaration import (
    LONGTASK_META_KEY,
    SUPPORTED_SPEC_VERSION,
    extract_declaration,
    extract_identity,
    has_longtask_declaration,
    is_valid_longtask_result,
    parse_watch_tool,
    validate_declaration,
)
from .fixability import DEFAULT_FIXABILITY_THRESHOLD, DEFAULT_FIXABILITY_WEIGHTS, score_fixability
from .policy import (
    DEFAULT_ACK_TIMEOUT_SECONDS,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_WAKEUP_FIRST_DELAY_SECONDS,
    DEFAULT_WATCH_FIRST_DELAY_SECONDS,
    resolve_policy,
    settings_env as settings_env,
)
from .submission import parse_async_task_submission, parse_submission

__all__ = [
    "DEFAULT_ACK_TIMEOUT_SECONDS",
    "DEFAULT_FIXABILITY_THRESHOLD",
    "DEFAULT_FIXABILITY_WEIGHTS",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_WAKEUP_FIRST_DELAY_SECONDS",
    "DEFAULT_WATCH_FIRST_DELAY_SECONDS",
    "LONGTASK_META_KEY",
    "SUPPORTED_SPEC_VERSION",
    "build_contract",
    "build_watch_args",
    "extract_declaration",
    "extract_identity",
    "has_longtask_declaration",
    "is_valid_longtask_result",
    "normalize_terminal_definition",
    "parse_async_task_submission",
    "parse_submission",
    "parse_watch_tool",
    "resolve_policy",
    "score_fixability",
    "validate_declaration",
]
