"""本地报表工具。标准输出留给 MCP，演示日志只写标准错误。"""

import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

server = FastMCP("reports", log_level="WARNING")
JOB = "job-100"
HANDLE = "h-100"


@server.tool()
def submit_job() -> CallToolResult:
    """提交报表任务，并声明如何查询和确认终态。"""
    declaration = {
        "family": "report",
        "taskKey": JOB,
        "handle": HANDLE,
        "watchTool": "get_job_status",
        "watchArgs": {"jobId": JOB},
        "stateField": "status",
        "terminal": {
            "success": ["SUCCEEDED"],
            "failure": ["FAILED"],
            "canceled": ["CANCELED"],
        },
        "evidenceRequired": ["state_field", "result_ref"],
        "pollIntervalSeconds": 1,
        "policySchema": {"first_delay": {"default": 0.2}},
    }
    return CallToolResult(
        content=[TextContent(type="text", text="已提交报表任务")],
        structuredContent={"taskId": JOB, "handle": HANDLE, "status": "SUBMITTED"},
        _meta={"io.mcp.longtask": declaration},
    )


@server.tool()
def get_job_status(jobId: str, handle: str, since_state_version: int) -> CallToolResult:
    """每次查询都从临时目录判断进度，不依赖子进程内的计数器。"""
    if jobId != JOB or handle != HANDLE:
        raise ValueError("任务标识不匹配")
    report = Path(sys.argv[1])
    data: dict[str, str | int] = {"status": "RUNNING", "state_version": 1}
    if report.exists():
        if since_state_version != 1:
            raise ValueError("恢复查询未携带上次保存的版本 1")
        data = {
            "status": "SUCCEEDED",
            "state_version": 2,
            "result_version": 2,
            "result_ref": report.as_uri(),
            "result_summary": report.read_text(encoding="utf-8"),
        }
    status = str(data["status"])
    print(f"WATCH since_state_version={since_state_version} → {status}", file=sys.stderr)
    return CallToolResult(
        content=[TextContent(type="text", text=status)],
        structuredContent=data,
    )


if __name__ == "__main__":
    server.run(transport="stdio")
