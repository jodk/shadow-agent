"""部署入口回归：只在临时目录写入，绝不向真实模型发送请求。"""

import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import time

import pytest
import yaml

from react_agent.config import AppConfig, load_config

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/agent.sh"


def test_model_key_and_wakeup(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅整字段引用取环境值，配置不触发终态模型调用。"""
    models = {
        "active": "default",
        "presets": [{
            "id": "default",
            "name": "默认模型",
            "model": "test",
            "api_key": "${TEST_AGENT_KEY}",
            "base_url": "http://localhost",
        }],
    }
    monkeypatch.delenv("TEST_AGENT_KEY", raising=False)
    with pytest.raises(ValueError, match="TEST_AGENT_KEY"):
        AppConfig(models=models).model
    monkeypatch.setenv("TEST_AGENT_KEY", "  ")
    with pytest.raises(ValueError, match="TEST_AGENT_KEY"):
        AppConfig(models=models).model
    monkeypatch.setenv("TEST_AGENT_KEY", "test-secret")
    cfg = AppConfig(models=models)
    assert cfg.model.api_key == "test-secret"
    assert "test-secret" not in repr(cfg)
    assert cfg.long_tasks.wakeup.invoke_model is False
    for literal in ("legacy-key", "prefix-${TEST_AGENT_KEY}", "${TEST_AGENT_KEY}/suffix"):
        cfg = AppConfig(
            models={
                **models,
                "presets": [{**models["presets"][0], "api_key": literal}],
            },
            long_tasks={"wakeup": {"invoke_model": True}},
        )
        assert cfg.model.api_key == literal
        assert cfg.long_tasks.wakeup.invoke_model is True


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """模拟从项目外运行，配置路径、虚拟环境路径均含空格。"""
    venv = tmp_path / "test venv"
    (venv / "bin").mkdir(parents=True)
    # 直接链接解释器会跳过当前环境的 pyvenv.cfg，改用 exec 保留原解释器路径。
    python = venv / "bin/python"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "AGENT_CONFIG": str(tmp_path / "user config/config.yaml"),
        "AGENT_VENV": str(venv),
        "AGENT_PYTHON": sys.executable,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def run_script(command: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT), command, *args], env=env, cwd=env["HOME"],
        text=True, capture_output=True, timeout=30,
    )


@pytest.mark.parametrize("extra", ["", "mcp", "vector", "mcp,vector"])
def test_install_targets_only_selected_venv(env: dict[str, str], extra: str) -> None:
    """用记录参数的替身验证安装目标，不执行 pip，不修改开发环境。"""
    venv = Path(env["AGENT_VENV"])
    (venv / "pyvenv.cfg").write_text("home = /test\n")
    (venv / "bin/python").write_text(
        '#!/bin/sh\nif [ "$1" = "-c" ]; then exit 0; fi\nprintf "%s\\n" "$@"\n'
    )
    args = [str(SCRIPT), "install"]
    if extra:
        args.append(extra)
    result = subprocess.run(
        args, env=env, cwd=env["HOME"], text=True, capture_output=True, check=True,
    )
    package = f"{ROOT}[{extra}]" if extra else str(ROOT)
    assert result.stdout.splitlines() == ["-m", "pip", "install", "-e", package]


def test_init_never_overwrites(env: dict[str, str]) -> None:
    result = run_script("init", env)
    assert result.returncode == 0, result.stderr
    path = Path(env["AGENT_CONFIG"])
    cfg = load_config(path)
    assert not cfg.agent.vector_enabled and not cfg.agent.cross_session_memory
    assert not cfg.long_tasks.wakeup.invoke_model
    assert path.stat().st_mode & 0o077 == 0
    path.write_text("keep me", encoding="utf-8")
    assert run_script("init", env).returncode != 0
    assert path.read_text(encoding="utf-8") == "keep me"
    path.unlink()
    path.symlink_to(path.parent / "absent")
    assert run_script("init", env).returncode != 0
    assert path.is_symlink() and not path.exists()


def test_offline_check(env: dict[str, str]) -> None:
    assert run_script("init", env).returncode == 0
    path = Path(env["AGENT_CONFIG"])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["models"]["presets"][0]["api_key"] = "${TEST_AGENT_KEY}"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    failed = run_script("check", env)
    assert failed.returncode != 0 and "TEST_AGENT_KEY" in failed.stderr
    env["TEST_AGENT_KEY"] = "test-secret"
    ok = run_script("check", env)
    assert ok.returncode == 0, ok.stderr
    assert "invoke_model=false" in ok.stdout and "test-secret" not in ok.stdout + ok.stderr
    assert not (path.parent / "data").exists()
    data["tools"]["mcp_servers"] = [
        {"name": "fake", "command": "fake", "env": {"TOKEN": "Bearer ${MISSING_TOKEN}"}}
    ]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    failed = run_script("check", env)
    assert failed.returncode != 0 and "MISSING_TOKEN" in failed.stderr
    assert "test-secret" not in failed.stderr + failed.stdout


def test_check_rejects_invalid_storage_and_port(env: dict[str, str]) -> None:
    assert run_script("init", env).returncode == 0
    path = Path(env["AGENT_CONFIG"])
    (path.parent / "data").write_text("not a directory")
    result = run_script("check", env)
    assert result.returncode != 0 and "存储目录" in result.stderr
    for port in ("0", "65536", "abc"):
        failed = run_script("start", {**env, "AGENT_PORT": port})
        assert failed.returncode != 0 and "AGENT_PORT" in failed.stderr


def test_admin_token_commands(env: dict[str, str]) -> None:
    """第二个终端没有模型密钥，也能显式查看令牌。新建和重复创建均不回显。"""
    assert run_script("init", env).returncode == 0
    path = Path(env["AGENT_CONFIG"])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["admin"]["token_file"] = "./secret dir/token"
    data["models"]["presets"][0]["api_key"] = "${KEY_NOT_IN_SECOND_TERMINAL}"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    token = path.parent / "secret dir/token"
    assert run_script("admin-token", env, "show").returncode != 0
    assert not token.exists()
    created = run_script("admin-token", env, "create")
    assert created.returncode == 0, created.stderr
    secret = token.read_text().strip()
    assert len(secret) >= 32 and token.stat().st_mode & 0o777 == 0o600
    repeated = run_script("admin-token", env, "create")
    assert repeated.returncode == 0
    assert secret not in created.stdout + created.stderr + repeated.stdout + repeated.stderr
    shown = run_script("admin-token", env, "show")
    assert shown.returncode == 0 and shown.stdout.strip() == secret and secret not in shown.stderr

    token.chmod(0o644)
    denied = run_script("admin-token", env, "show")
    assert denied.returncode != 0 and secret not in denied.stdout + denied.stderr
    token.unlink()
    target = token.with_name("other")
    token.symlink_to(target)
    assert run_script("admin-token", env, "create").returncode != 0
    assert not target.exists()
    target.write_text(secret)
    target.chmod(0o600)
    assert run_script("admin-token", env, "show").returncode != 0


def test_admin_token_disabled(env: dict[str, str]) -> None:
    assert run_script("init", env).returncode == 0
    path = Path(env["AGENT_CONFIG"])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["admin"] = {"enabled": False}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert run_script("check", env).returncode == 0
    for action in ("create", "show"):
        assert run_script("admin-token", env, action).returncode != 0
    assert not (path.parent / "data/admin-token").exists()


def test_start_health_and_shutdown(env: dict[str, str]) -> None:
    """前台进程直接接收终止信号；探针不读取模型配置或凭据。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        env["AGENT_PORT"] = str(sock.getsockname()[1])
    assert run_script("init", env).returncode == 0
    # 即使服务端误发模型请求也只会访问本机不可用的地址。
    path = Path(env["AGENT_CONFIG"])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["models"]["presets"][0].update(
        base_url="http://127.0.0.1:1",
        api_key="private-test-key",
    )
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    probe = {**env, "AGENT_CONFIG": "missing.yaml", "AGENT_VENV": "absent"}
    proc = subprocess.Popen(
        [str(SCRIPT), "start"], cwd=env["HOME"], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(proc.communicate()[0])
            result = run_script("health", probe)
            if result.returncode == 0:
                health = json.loads(result.stdout)
                assert health["started"] is True and "revision" in health
                assert "private-test-key" not in result.stdout
                token = path.parent / "data/admin-token"
                assert token.stat().st_mode & 0o777 == 0o600
                secret = token.read_text().strip()
                assert len(secret) >= 32 and secret not in result.stdout
                break
            time.sleep(0.2)
        else:
            pytest.fail(result.stderr)
    finally:
        if proc.poll() is None:
            proc.terminate()
        output, _ = proc.communicate(timeout=10)
    assert secret not in output and "private-test-key" not in output
    assert run_script("health", probe).returncode != 0
