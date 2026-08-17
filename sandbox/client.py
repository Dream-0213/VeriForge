"""独立沙箱进程客户端。

当前实现提供进程、工作区、环境变量和超时隔离。生产环境可以在
保持同一 JSON 协议的前提下替换为 Docker/Kubernetes 沙箱服务。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any


class SandboxClient:
    def __init__(self, workspace: str):
        self.workspace = str(Path(workspace).resolve())
        self.project_root = str(Path(__file__).resolve().parent.parent)

    def execute(self, tool_name: str, parameters: dict[str, Any]) -> dict[str, Any]:
        execution_id = str(uuid.uuid4())
        timeout = max(1, min(int(parameters.get("timeout", 30)) + 5, 125))
        request = {
            "execution_id": execution_id,
            "workspace": self.workspace,
            "tool_name": tool_name,
            "parameters": parameters,
        }
        safe_env = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR", "PATHEXT"}
        }
        safe_env["PYTHONPATH"] = self.project_root
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "sandbox.worker"],
                input=json.dumps(request, ensure_ascii=False),
                text=True,
                capture_output=True,
                cwd=self.project_root,
                env=safe_env,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "success": False,
                "execution_id": execution_id,
                "error": f"沙箱执行超时（{timeout} 秒）",
            }

        if completed.returncode != 0:
            return {
                "success": False,
                "execution_id": execution_id,
                "error": completed.stderr.strip() or "沙箱 worker 异常退出",
            }
        try:
            result = json.loads(completed.stdout)
        except json.JSONDecodeError:
            return {
                "success": False,
                "execution_id": execution_id,
                "error": "沙箱返回了无法解析的结果",
            }
        result.setdefault("execution_id", execution_id)
        return result
