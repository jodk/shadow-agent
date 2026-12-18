"""加载 Skill 元数据和 Skill 附带的 Python 工具。

完整 ``SKILL.md`` 不再在启动时统一拼入系统提示词。启动阶段只登记名称、描述、
关键词、说明文件路径和所属工具；每轮请求经过能力检索后，才读取命中的说明。
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Sequence, TextIO, Tuple

import yaml

from .config import InlineSkillConfig
from .tools import Tool


@dataclass
class LoadedSkill:
    """一个可被能力路由检索和按需加载的 Skill。"""

    name: str
    description: str
    keywords: List[str]
    instruction_path: Path | None
    tool_names: List[str]
    # 以下元数据兼容 DeepSeek Harness 风格的 Markdown frontmatter。
    when_to_use: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    disable_model_invocation: bool = False
    user_invocable: bool = True
    source_path: Path | None = None
    # 仅受管文本使用此字段。目录 Skill 仍按需读取文件，避免启动时读入全部正文。
    inline_body: str | None = field(default=None, repr=False)

    def load_instructions(self) -> str:
        """命中后才返回正文。内联文本中的 YAML、路径和代码均视为普通文字。"""
        if self.inline_body is not None:
            return self.inline_body.strip()
        if self.instruction_path is None:
            raise ValueError(f"Skill {self.name} 缺少正文来源")
        # 读取时去掉 frontmatter，避免 YAML 元数据重复进入模型上下文。
        raw = self.instruction_path.read_text(encoding="utf-8-sig")
        _, body = _parse_frontmatter(raw)
        return body.strip()


@dataclass
class LoadedSkills:
    """汇总所有启用 Skill 的元数据和工具。"""

    skills: List[LoadedSkill] = field(default_factory=list)
    tools: List[Tool] = field(default_factory=list)

    @property
    def instructions(self) -> str:
        """兼容旧接口。显式访问此属性会读取并拼接所有已启用 Skill 的完整正文。

        生产路由只对命中的单个 Skill 调用 load_instructions()，避免全量读取。
        """
        return "\n\n".join(
            skill.load_instructions() for skill in self.skills
        )


class SkillLoader:
    """将目录、独立 Markdown 和配置内的纯文本合并为同一个能力目录。"""

    def __init__(
        self, directories: Sequence[Path], *, inline: Sequence[InlineSkillConfig] = (),
    ) -> None:
        # Sequence 表示“有顺序、可遍历的序列”，例如 list 或 tuple。
        # Path(item) 会把字符串路径统一转换为 pathlib.Path 对象。
        self.directories = [Path(item) for item in directories]
        self.inline = inline

    def load(self) -> LoadedSkills:
        """扫描目录并动态导入启用的 Skill。"""
        loaded_skills: List[LoadedSkill] = []
        sources: Dict[str, Path | str] = {}
        seen: set[Path] = set()
        tools: List[Tool] = []
        for item in self.inline:
            if item.name in sources:
                raise ValueError(f"Skill 名称冲突 {item.name}: skills.inline")
            sources[item.name] = "skills.inline"
            if not item.enabled:
                continue
            loaded_skills.append(LoadedSkill(
                name=item.name,
                description=item.description or item.name,
                keywords=list(item.keywords),
                instruction_path=None,
                tool_names=[],
                inline_body=item.body,
                disable_model_invocation=item.disable_model_invocation,
                user_invocable=item.user_invocable,
            ))
        # 这里连续使用多层 for，是“遍历目录 -> 遍历 Skill 子目录”的结构。
        for root in self.directories:
            if not root.exists():
                continue
            # 条件表达式：如果 root 自己就是 Skill，就只处理 root；
            # 否则处理 root 下的每个子目录。
            candidates = _skill_candidates(root)
            for directory, instruction_path, manifest_path in candidates:
                path = instruction_path.resolve()
                if path in seen:
                    continue
                seen.add(path)
                # yaml.safe_load 把 YAML 文本解析成 Python 字典/列表。
                manifest = (
                    yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
                    if manifest_path is not None
                    else {}
                )
                if not _as_bool(manifest.get("enabled", True)):
                    continue

                # 启动时只读 YAML 头；旧文档没有描述字段时最多取首行作为摘要。
                # 使用同一解析器拆分全文，保证 BOM 和空头在两阶段处理一致。
                with instruction_path.open(encoding="utf-8-sig") as stream:
                    merged = {**manifest, **_read_header(stream)}
                    if not _as_bool(merged.get("enabled", True)):
                        continue
                    default = directory.name if path.name == "SKILL.md" else path.stem
                    skill_name = str(merged.get("name") or default)
                    if skill_name in sources:
                        raise ValueError(f"Skill 名称冲突 {skill_name}: {sources[skill_name]} / {path}")
                    sources[skill_name] = path
                    first_line = ""
                    if not any(merged.get(key) for key in ("description", "whenToUse", "when_to_use")):
                        first_line = stream.readline(256).strip() or skill_name
                description = str(
                    merged.get("description")
                    or merged.get("whenToUse")
                    or merged.get("when_to_use")
                    or first_line
                ).lstrip("# ").strip()
                keywords = [
                    str(item)
                    for item in (
                        merged.get("keywords")
                        or merged.get("triggers")
                        or []
                    )
                ]

                skill_tools: List[Tool] = []
                module_name = merged.get("python_module")
                if module_name:
                    module_path = directory / module_name
                    unique_name = (
                        f"react_agent_skill_{directory.name}_{abs(hash(module_path))}"
                    )
                    spec = importlib.util.spec_from_file_location(unique_name, module_path)
                    if spec is None or spec.loader is None:
                        raise RuntimeError(f"Cannot load skill module: {module_path}")
                    # 动态导入：模块文件路径由配置决定，不要求它提前安装成包。
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    skill_tools = list(getattr(module, "TOOLS", []))
                    for item in skill_tools:
                        item.skill_name = skill_name
                    tools.extend(skill_tools)

                loaded_skills.append(
                    LoadedSkill(
                        name=skill_name,
                        description=description,
                        keywords=keywords,
                        instruction_path=instruction_path,
                        tool_names=[item.name for item in skill_tools],
                        when_to_use=str(
                            merged.get("whenToUse")
                            or merged.get("when_to_use")
                            or ""
                        ),
                        metadata=dict(merged.get("metadata") or {}),
                        disable_model_invocation=_as_bool(
                            merged.get("disable-model-invocation",
                                       merged.get("disable_model_invocation", False))
                        ),
                        user_invocable=_as_bool(
                            merged.get("user-invocable",
                                       merged.get("user_invocable", True))
                        ),
                        source_path=instruction_path,
                    )
                )
        return LoadedSkills(skills=loaded_skills, tools=tools)


def _read_header(stream: TextIO) -> Dict[str, Any]:
    """只解析开头的 YAML，返回时流定位到正文起点。无头文件只探测首行前缀。"""
    if stream.readline(256).lstrip("\ufeff").rstrip() != "---":
        stream.seek(0)
        return {}
    lines: List[str] = []
    for line in stream:
        if line.rstrip() == "---":
            header = yaml.safe_load("".join(lines))
            if header is None:
                return {}
            if not isinstance(header, dict):
                raise ValueError("Skill frontmatter 必须解析为 YAML 对象")
            return {str(key): value for key, value in header.items()}
        lines.append(line)
    raise ValueError("Skill frontmatter 缺少结束标记 ---")


def _parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """显式加载正文时剥离目录元数据，避免重复传给模型。"""
    stream = StringIO(text)
    return _read_header(stream), stream.read()


def _as_bool(value: Any) -> bool:
    """把 YAML、字符串和布尔值统一成布尔类型。"""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _skill_candidates(
    root: Path,
) -> List[Tuple[Path, Path, Path | None]]:
    """返回旧目录 Skill 与 flat Markdown Skill 的统一候选列表。"""
    if root.is_file() and root.suffix.lower() == ".md":
        return [(root.parent, root, None)]
    if not root.is_dir():
        return []
    if (root / "skill.yaml").exists() and (root / "SKILL.md").exists():
        return [(root, root / "SKILL.md", root / "skill.yaml")]

    candidates: List[Tuple[Path, Path, Path | None]] = []
    for item in sorted(root.iterdir()):
        if item.is_dir() and (item / "SKILL.md").exists():
            candidates.append(
                (item, item / "SKILL.md",
                 item / "skill.yaml" if (item / "skill.yaml").exists() else None)
            )
        elif item.is_file() and item.suffix.lower() == ".md":
            candidates.append((item.parent, item, None))
    return candidates
