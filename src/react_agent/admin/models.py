"""管理台完整编辑视图。只写凭据和只读状态均不参加普通字段序列化。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class AdminError(Exception):
    """仅携带可直接展示给管理员的错误，不包含原始请求或配置。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def invalid(message: str) -> AdminError:
    """创建统一的表单校验错误。"""
    return AdminError(422, "INVALID_CONFIG", message)


_Text = Annotated[str, Field(pattern=r"\S")]
_Timeout = Annotated[float, Field(gt=0)]


class _Form(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)


class PresetEdit(_Form):
    """模型按 id 关联，密钥单独处理。"""

    id: str = Field(pattern=r"^\S+$")
    name: _Text
    model: _Text
    base_url: str
    temperature: float
    timeout_seconds: _Timeout
    keyConfigured: bool = Field(False, exclude=True)
    keyReference: str = Field("", exclude=True, repr=False)
    api_key: str | None = Field("", exclude=True, repr=False)


class _Models(_Form):
    active: _Text
    presets: list[PresetEdit] = Field(min_length=1)


class _Agent(_Form):
    system_prompt: _Text
    # 管理台表单开启 strict 校验，使用 JSON 字面量避免把字符串隐式转换成枚举。


class _Section(_Form):
    name: _Text
    content: _Text
    order: int


class _Harness(_Form):
    prompt_sections: list[_Section]
    plugin_modules: list[_Text]
    enabled_plugins: list[_Text]
    disabled_modules: list[_Text]


class _Skill(_Form):
    name: str = Field(pattern=r'^[^\s/<>"\\]+$')
    description: str
    body: _Text
    keywords: list[_Text]
    enabled: bool
    user_invocable: bool
    disable_model_invocation: bool


class _Skills(_Form):
    directories: list[_Text]
    inline: list[_Skill]


class ServerEdit(_Form):
    """只接受连接表单白名单，不接收连接上下文或代理身份。"""

    name: _Text
    enabled: bool
    url: str
    command: str
    args: list[str] = Field(repr=False)
    transport: _Text
    namespace_tools: bool
    lazy_tools: bool
    call_timeout_seconds: _Timeout
    argsConfigured: bool = Field(False, exclude=True)
    headerKeys: list[str] = Field(default_factory=list, exclude=True)
    envKeys: list[str] = Field(default_factory=list, exclude=True)
    headers: dict[str, str | None] | None = Field(default_factory=dict, exclude=True, repr=False)
    env: dict[str, str | None] | None = Field(default_factory=dict, exclude=True, repr=False)


class _Tools(_Form):
    mcp_servers: list[ServerEdit]


class EditConfig(_Form):
    """PATCH 是五组完整视图，不允许以部分提交意外清空其余列表。"""

    models: _Models
    agent: _Agent
    harness: _Harness
    skills: _Skills
    tools: _Tools

    @classmethod
    def parse(cls, changes: dict) -> "EditConfig":
        """只用固定文案指出错误字段，不回显用户控制的键或验证异常。"""
        try:
            return cls.model_validate(changes)
        except ValidationError as exc:
            error = exc.errors(include_input=False, include_url=False, include_context=False)[0]
            labels = {
                "models": "模型预设", "agent": "系统提示词", "harness": "提示词分段或插件",
                "skills": "Skill", "tools": "MCP 服务", "temperature": "模型温度",
                "timeout_seconds": "模型超时", "call_timeout_seconds": "MCP 调用超时",
                "base_url": "模型地址", "api_key": "模型密钥", "args": "命令参数",
                "headers": "请求头", "env": "环境变量", "order": "分段顺序",
            }
            field = next((labels[k] for k in reversed(error["loc"]) if k in labels), "配置")
            if error["type"] == "extra_forbidden":
                raise invalid(f"{field}含不允许编辑的字段") from None
            raise invalid(f"请检查{field}的必填项、类型及取值范围") from None
