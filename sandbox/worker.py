"""通过 stdin/stdout JSON 协议执行单次工具调用的独立进程。"""

from __future__ import annotations

import json
import os
import sys

from tools.core.service import ToolService


def _apply_resource_limits() -> None:
    if os.name == "nt":
        return
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
        # 限制为 2 GiB；若平台不支持则由外层超时仍作为兜底。
        memory_limit = 2 * 1024 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    except (ImportError, OSError, ValueError):
        pass


def main() -> None:
    _apply_resource_limits()
    request = json.loads(sys.stdin.read())
    workspace = os.path.realpath(str(request["workspace"]))
    if not os.path.isdir(workspace):
        raise ValueError("沙箱工作区不存在")
    service = ToolService.bootstrap(workspace=workspace)
    result = service.execute(str(request["tool_name"]), dict(request.get("parameters") or {}))
    result["execution_id"] = str(request["execution_id"])
    sys.stdout.write(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
