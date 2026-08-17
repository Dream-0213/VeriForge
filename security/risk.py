"""对工具调用做确定性风险分级，不把审批权交给模型。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from domain.types import AgentAction


@dataclass(frozen=True)
class RiskDecision:
    level: str
    requires_approval: bool
    reason: str


_HIGH_RISK_SHELL = re.compile(
    r"(^|[;&|]\s*)(rm|rmdir|mv|chmod|chown|sudo|kill|pkill|curl|wget|ssh|scp|pip|npm|brew)\b"
    r"|\b(git\s+(push|reset|clean)|docker\s+run)\b"
    r"|(^|\s)(>|>>)(\s|$)",
    re.IGNORECASE,
)


def classify_action(action: AgentAction) -> RiskDecision:
    """写入类工具和有外部副作用的命令需要人工审批。"""
    if action.tool in {"write", "edit"}:
        return RiskDecision("high", True, f"{action.tool} 会修改工作区文件")
    if action.tool == "bash":
        command = str(action.parameters.get("command", ""))
        if _HIGH_RISK_SHELL.search(command):
            return RiskDecision("high", True, "Shell 命令可能修改环境或访问外部资源")
        return RiskDecision("medium", False, "Shell 命令仍在独立沙箱进程中执行")
    return RiskDecision("low", False, "只读工具")
