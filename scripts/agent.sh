#!/usr/bin/env bash
# 兼容 macOS 自带 Bash 3.2 和 Linux；不激活环境，不后台化，不写 PID 文件。
set -euo pipefail
umask 077

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
config=${AGENT_CONFIG:-"$root/config.yaml"}
venv=${AGENT_VENV:-"$root/.venv"}
python="$venv/bin/python"
bootstrap=${AGENT_PYTHON:-python3}
host=${AGENT_HOST:-127.0.0.1}
port=${AGENT_PORT:-8000}

die() { printf '错误：%s\n' "$*" >&2; exit 1; }
usage() { echo "用法：$0 install [mcp|vector|mcp,vector] | init | check | start | health | admin-token create|show"; }

check_python() {
    "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
        die "需要 Python 3.10+，请检查 AGENT_PYTHON 或 AGENT_VENV。"
}

if [[ ${1:-} != install && ${1:-} != admin-token && $# -gt 1 ]]; then
    die "此命令不接受额外参数，请用 AGENT_CONFIG 等环境变量指定设置。"
fi
case ${1:-} in
    install)
        [[ $# -le 2 ]] || die "请用逗号分隔可选依赖。"
        case ${2:-} in
            '') package=$root ;;
            mcp|vector|mcp,vector|vector,mcp) package="$root[$2]" ;;
            *) die "可选依赖仅支持 mcp、vector 或 mcp,vector。" ;;
        esac
        if [[ ! -e "$venv" && ! -L "$venv" ]]; then
            check_python "$bootstrap"
            "$bootstrap" -m venv "$venv" || die "创建虚拟环境失败，请检查 venv 模块和权限。"
        fi
        [[ -f "$venv/pyvenv.cfg" && -x "$python" ]] || die "AGENT_VENV 不是有效虚拟环境，请指定新目录。"
        check_python "$python"
        exec "$python" -m pip install -e "$package"
        ;;
    init)
        # 独占创建防止并发覆盖，也不跟随指向不存在文件的符号链接。
        if [[ -x "$python" ]]; then bootstrap=$python; fi
        exec "$bootstrap" - "$root/config.example.yaml" "$config" <<'PY'
from pathlib import Path
import sys

source, target = map(Path, sys.argv[1:])
try:
    content = source.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as output:
        output.write(content)
except FileExistsError:
    sys.exit(f"配置路径已存在，未覆盖：{target}")
except OSError as exc:
    sys.exit(f"初始化失败：{exc}")
print(f"已创建配置：{target}")
PY
        ;;
    -h|--help) usage; exit 0 ;;
    admin-token)
        [[ $# == 2 && ( ${2:-} == create || ${2:-} == show ) ]] || die "请使用 admin-token create 或 admin-token show。"
        [[ -x "$python" ]] || die "未找到虚拟环境，请先执行 $0 install 或设置 AGENT_VENV。"
        # 不将令牌交给 shell 变量、命令行参数或环境变量。只有 show 会输出令牌。
        exec "$python" - "$config" "$2" <<'PY'
from pathlib import Path
import sys

from react_agent.config import ensure_admin_token, load_admin_config, read_admin_token

try:
    path = Path(sys.argv[1])
    admin = load_admin_config(path)
    if not admin.enabled:
        sys.exit("管理台已停用，请检查 admin.enabled。")
    token_path = admin.token_path(path)
    if sys.argv[2] == "show":
        print(read_admin_token(token_path))
    else:
        ensure_admin_token(token_path)
        print("管理令牌已就绪，使用 scripts/agent.sh admin-token show 查看。")
except (ValueError, OSError) as exc:
    sys.exit(f"管理令牌操作失败：{exc}")
PY
        ;;
    check|start|health) ;;
    *) usage >&2; exit 2 ;;
esac

[[ $port =~ ^[0-9]{1,5}$ ]] && (( 10#$port >= 1 && 10#$port <= 65535 )) ||
    die "AGENT_PORT 必须是 1–65535 的整数。"
[[ $host =~ ^[a-zA-Z0-9_.:-]+$ ]] || die "AGENT_HOST 应为主机名或 IP 地址。"
if [[ $1 == health ]]; then
    # 探针不读取配置、不加载 Runtime，也不需要虚拟环境、密钥或代理。
    case "$host" in
        0.0.0.0) host=127.0.0.1 ;;
        ::) host='[::1]' ;;
        *:*) host="[$host]" ;;
    esac
    command -v curl >/dev/null || die "健康检查需要 curl。"
    exec curl -q --noproxy '*' -fsS --max-time 5 "http://$host:$port/health"
fi

[[ -x "$python" ]] || die "未找到虚拟环境，请先执行 $0 install 或设置 AGENT_VENV。"
[[ -r "$config" && -f "$config" ]] || die "无法读取配置 $config，请先执行 $0 init 或设置 AGENT_CONFIG。"
check_python "$python"
# check 直接交给检查进程；start 必须等同一检查成功再替换为服务进程。
preflight() {
    if [[ $1 == check ]]; then
        exec "$python" - "$config" "$1"
    fi
    "$python" - "$config" "$1"
}
preflight "$1" <<'PY'
from pathlib import Path
import sys

try:
    from react_agent.config import check_deployment, ensure_admin_token
    path = Path(sys.argv[1])
    cfg = check_deployment(path)
    # check 保持纯读。首次启动独占创建，重复启动只验证权限与内容。
    if sys.argv[2] == "start" and cfg.admin.enabled:
        ensure_admin_token(cfg.admin.token_path(path))
        print("管理令牌已就绪，使用 scripts/agent.sh admin-token show 查看。")
except ImportError as exc:
    sys.exit(f"依赖未就绪，请执行 scripts/agent.sh install：{exc.name}")
except (ValueError, OSError) as exc:
    sys.exit(f"启动检查失败：{exc}")

if cfg.model.api_key == "replace-with-your-api-key":
    print("提示：当前密钥仅为占位值，聊天前请配置当前模型的 API 密钥。", file=sys.stderr)
print(f"检查通过：runtime={cfg.runtime.name} "
      f"long_tasks.enabled={str(cfg.long_tasks.enabled).lower()} "
      f"long_tasks.wakeup.invoke_model={str(cfg.long_tasks.wakeup.invoke_model).lower()}")
PY
printf '前台启动：http://%s:%s，按 Ctrl+C 停止。\n' "$host" "$port"
exec "$python" -m react_agent --config "$config" serve --host "$host" --port "$port"
