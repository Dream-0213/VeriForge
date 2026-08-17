"""VeriForge 的 LangGraph 有状态编排层。

Planner、Executor、Validator 保留各自的 Agent Loop；本模块只负责节点调度、
条件路由、Checkpoint 和人工审批。可序列化 GraphState 不直接保存 LLM client，
这类运行时依赖通过 runtime_id 从进程内 registry 获取。
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from bootstrap.stage_context import build_stage_context
from domain.types import AgentAction, AgentRuntime, TERMINAL_TASK_STATUSES
from engine.main_loop import run_plan_step
from engine.plan_actions import handle_plan_action
from engine.runner import run_generator_step
from engine.support import LOGGER, has_runtime_time_left, push_generator_feedback
from engine.validator import run_validate_loop
from memory.session import SessionMemoryManager
from sandbox import SandboxClient
from security.risk import classify_action


class GraphState(TypedDict, total=False):
    runtime_id: str
    planner_iteration: int
    current_task_name: str
    executor_step: int
    retry_count: int
    pending_actions: list[dict[str, Any]]
    action_index: int
    validation_generator_step: int
    risk: dict[str, Any]
    approval: str
    last_result: dict[str, Any]
    stop_reason: str
    last_action_batch: str
    repeated_action_batches: int


_RUNTIMES: dict[str, AgentRuntime] = {}
_SESSIONS: dict[str, SessionMemoryManager] = {}
_STAGE_CONTEXTS: dict[str, dict] = {}


def _runtime(state: GraphState) -> AgentRuntime:
    runtime_id = state["runtime_id"]
    if runtime_id not in _RUNTIMES:
        raise RuntimeError(
            "当前进程中找不到运行时依赖。跨进程恢复时请先重建 runtime 并调用 register_runtime。"
        )
    return _RUNTIMES[runtime_id]


def register_runtime(runtime: AgentRuntime, runtime_id: str | None = None) -> str:
    runtime_id = runtime_id or str(uuid.uuid4())
    _RUNTIMES[runtime_id] = runtime
    _SESSIONS[runtime_id] = SessionMemoryManager(runtime=runtime)
    _STAGE_CONTEXTS[runtime_id] = build_stage_context(
        runtime.tool_service,
        user_style=getattr(runtime, "user_style", "default"),
    )
    runtime.sandbox_client = SandboxClient(runtime.tool_service.get_workspace_path())
    return runtime_id


def _select_task(runtime: AgentRuntime, requested_name: str = ""):
    tasks = runtime.todo_list.get_all_tasks()
    if requested_name:
        task = runtime.todo_list.get_task_by_name(requested_name)
        return task if task and task.task_status in {"PENDING", "RUNNING"} else None
    for status in ("RUNNING", "PENDING"):
        for task in tasks:
            if task.task_status == status:
                return task
    return None


def planner_node(state: GraphState) -> GraphState:
    runtime = _runtime(state)
    iteration = int(state.get("planner_iteration", 0))
    if iteration >= runtime.max_plan_iterations or not has_runtime_time_left(runtime):
        return {"stop_reason": "Planner 或总运行预算已耗尽"}

    action = run_plan_step(runtime, iteration, _STAGE_CONTEXTS[state["runtime_id"]])
    update: GraphState = {"planner_iteration": iteration + 1}
    if action.tool == "subagent_tool":
        task = _select_task(runtime, str(action.parameters.get("task_name", "")).strip())
        if task is None:
            return update
        if task.task_status == "PENDING":
            runtime.todo_list.update_task_status(task.task_name, "RUNNING", actor="runner")
            runtime.todo_list.increment_attempt_count(task.task_name)
            runtime.todo_list.update_last_feedback(task.task_name, "")
        LOGGER.task_started(task.task_name, task)
        update.update(
            current_task_name=task.task_name,
            executor_step=1,
            retry_count=max(0, task.attempt_count - 1),
            pending_actions=[],
            action_index=0,
        )
        return update

    should_stop = handle_plan_action(
        runtime,
        action,
        _STAGE_CONTEXTS[state["runtime_id"]],
        _SESSIONS[state["runtime_id"]],
    )
    if should_stop:
        update["stop_reason"] = "Planner 已返回用户结果"
    return update


def executor_node(state: GraphState) -> GraphState:
    runtime = _runtime(state)
    task_name = state["current_task_name"]
    task = runtime.todo_list.get_task_by_name(task_name)
    if task is None:
        return {"stop_reason": f"任务不存在: {task_name}"}
    step = int(state.get("executor_step", 1))
    if step > runtime.max_generator_steps:
        feedback = f"Executor 达到最大步数 {runtime.max_generator_steps}"
        runtime.todo_list.update_last_feedback(task_name, feedback)
        runtime.todo_list.update_task_status(task_name, "FAILED", actor="runner")
        return {"pending_actions": [], "current_task_name": "", "retry_count": runtime.max_task_retries}

    actions = run_generator_step(
        runtime,
        task,
        step,
        _STAGE_CONTEXTS[state["runtime_id"]],
        _SESSIONS[state["runtime_id"]],
    )
    pending_actions = [
        {"think": action.think, "tool": action.tool, "parameters": action.parameters}
        for action in actions
    ]
    signature = repr([(item["tool"], sorted(item["parameters"].items())) for item in pending_actions])
    repeated = int(state.get("repeated_action_batches", 0)) + 1 if signature == state.get("last_action_batch") else 0
    if repeated >= 2:
        feedback = "Executor 连续返回相同的工具调用且没有产生新信息，请更换方案或基于现有证据收口。"
        push_generator_feedback(runtime, step, feedback)
        runtime.todo_list.update_last_feedback(task_name, feedback)
        pending_actions = []
    return {
        "pending_actions": pending_actions,
        "action_index": 0,
        "executor_step": step + 1,
        "validation_generator_step": step,
        "last_action_batch": signature,
        "repeated_action_batches": repeated,
    }


def risk_router_node(state: GraphState) -> GraphState:
    payload = state["pending_actions"][int(state.get("action_index", 0))]
    action = AgentAction(**payload)
    decision = classify_action(action)
    return {
        "risk": {
            "level": decision.level,
            "requires_approval": decision.requires_approval,
            "reason": decision.reason,
        }
    }


def human_review_node(state: GraphState) -> GraphState:
    index = int(state.get("action_index", 0))
    action = state["pending_actions"][index]
    decision = interrupt(
        {
            "type": "tool_approval",
            "question": "是否允许执行该高风险操作？",
            "tool": action["tool"],
            "parameters": action["parameters"],
            "risk": state.get("risk", {}),
        }
    )
    approved = bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
    return {"approval": "approved" if approved else "rejected"}


def sandbox_node(state: GraphState) -> GraphState:
    runtime = _runtime(state)
    index = int(state.get("action_index", 0))
    payload = state["pending_actions"][index]
    result = runtime.sandbox_client.execute(payload["tool"], payload["parameters"])
    step = max(1, int(state.get("executor_step", 2)) - 1)
    runtime.generator_memory.add_memory(step, payload["tool"], payload["parameters"], result)
    LOGGER.tool_result(result, indent="  ")
    if result.get("success") is False:
        runtime.todo_list.update_last_feedback(
            state["current_task_name"],
            f"最近一次工具调用失败：{result.get('error', '未知错误')}",
        )
    return {"last_result": result, "action_index": index + 1, "approval": ""}


def reject_action_node(state: GraphState) -> GraphState:
    runtime = _runtime(state)
    index = int(state.get("action_index", 0))
    action = state["pending_actions"][index]
    feedback = f"用户拒绝了高风险工具调用 {action['tool']}，请改用低风险方案或返回 Planner 重新规划。"
    push_generator_feedback(runtime, max(1, int(state.get("executor_step", 2)) - 1), feedback)
    runtime.todo_list.update_last_feedback(state["current_task_name"], feedback)
    return {"pending_actions": [], "action_index": 0, "approval": "rejected"}


def conclusion_node(state: GraphState) -> GraphState:
    runtime = _runtime(state)
    index = int(state.get("action_index", 0))
    payload = state["pending_actions"][index]
    conclusion = str(payload["parameters"].get("conclusion", ""))
    runtime.todo_list.update_task_conclusion(state["current_task_name"], conclusion)
    LOGGER.task_conclusion("Executor-Agent", conclusion, indent="  ")
    return {"pending_actions": [], "action_index": 0}


def validator_node(state: GraphState) -> GraphState:
    runtime = _runtime(state)
    task_name = state["current_task_name"]
    is_valid, feedback = run_validate_loop(
        runtime,
        task_name,
        int(state.get("validation_generator_step", 1)),
        _STAGE_CONTEXTS[state["runtime_id"]],
    )
    if is_valid:
        runtime.todo_list.update_task_status(task_name, "DONE", actor="runner")
        runtime.todo_list.update_last_feedback(task_name, "")
        runtime.generator_memory.clear_memories()
        runtime.validation_memory.clear_memories()
        LOGGER.task_completed(task_name)
        return {"current_task_name": "", "retry_count": 0}

    retries = int(state.get("retry_count", 0)) + 1
    runtime.todo_list.update_last_feedback(task_name, feedback)
    if retries >= runtime.max_task_retries:
        runtime.todo_list.update_task_status(task_name, "FAILED", actor="runner")
        return {"current_task_name": "", "retry_count": retries}
    _SESSIONS[state["runtime_id"]].capture_retry_archive(runtime.todo_list.get_task_by_name(task_name))
    _SESSIONS[state["runtime_id"]].reset_generator_memory()
    runtime.todo_list.increment_attempt_count(task_name)
    return {"retry_count": retries, "executor_step": 1}


def _after_planner(state: GraphState) -> Literal["planner", "executor", "end"]:
    if state.get("stop_reason"):
        return "end"
    if state.get("current_task_name"):
        return "executor"
    runtime = _runtime(state)
    tasks = runtime.todo_list.get_all_tasks()
    if tasks and all(task.task_status in TERMINAL_TASK_STATUSES for task in tasks):
        return "end"
    return "planner"


def _after_executor(state: GraphState) -> Literal["risk_router", "planner"]:
    if state.get("pending_actions"):
        return "risk_router"
    return "planner"


def _after_risk(state: GraphState) -> Literal["human_review", "sandbox", "conclusion"]:
    payload = state["pending_actions"][int(state.get("action_index", 0))]
    if payload["tool"] == "update_task_conclusion":
        return "conclusion"
    if state.get("risk", {}).get("requires_approval"):
        return "human_review"
    return "sandbox"


def _after_review(state: GraphState) -> Literal["sandbox", "reject_action"]:
    return "sandbox" if state.get("approval") == "approved" else "reject_action"


def _after_action(state: GraphState) -> Literal["risk_router", "executor"]:
    if int(state.get("action_index", 0)) < len(state.get("pending_actions", [])):
        return "risk_router"
    return "executor"


def _after_validator(state: GraphState) -> Literal["planner", "executor"]:
    return "executor" if state.get("current_task_name") else "planner"


def build_graph(checkpoint_path: str | None = None):
    builder = StateGraph(GraphState)
    builder.add_node("planner", planner_node)
    builder.add_node("executor", executor_node)
    builder.add_node("risk_router", risk_router_node)
    builder.add_node("human_review", human_review_node)
    builder.add_node("sandbox", sandbox_node)
    builder.add_node("reject_action", reject_action_node)
    builder.add_node("conclusion", conclusion_node)
    builder.add_node("validator", validator_node)

    builder.add_edge(START, "planner")
    builder.add_conditional_edges("planner", _after_planner, {"planner": "planner", "executor": "executor", "end": END})
    builder.add_conditional_edges("executor", _after_executor, {"risk_router": "risk_router", "planner": "planner"})
    builder.add_conditional_edges(
        "risk_router",
        _after_risk,
        {"human_review": "human_review", "sandbox": "sandbox", "conclusion": "conclusion"},
    )
    builder.add_conditional_edges("human_review", _after_review, {"sandbox": "sandbox", "reject_action": "reject_action"})
    builder.add_conditional_edges("sandbox", _after_action, {"risk_router": "risk_router", "executor": "executor"})
    builder.add_edge("reject_action", "executor")
    builder.add_edge("conclusion", "validator")
    builder.add_conditional_edges("validator", _after_validator, {"planner": "planner", "executor": "executor"})

    db_path = checkpoint_path or str(Path(__file__).resolve().parent.parent / ".veriforge" / "checkpoints.sqlite")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, check_same_thread=False)
    checkpointer = SqliteSaver(connection)
    graph = builder.compile(checkpointer=checkpointer)
    # 保持连接引用，避免 graph 运行期间被回收。
    graph._veriforge_checkpoint_connection = connection
    return graph


def run_graph(
    runtime: AgentRuntime,
    thread_id: str | None = None,
    approval_handler: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    runtime_id = register_runtime(runtime)
    thread_id = thread_id or str(uuid.uuid4())
    graph = build_graph()
    config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 500}
    result = graph.invoke(
        {"runtime_id": runtime_id, "planner_iteration": 0, "executor_step": 1, "retry_count": 0},
        config=config,
    )
    while result.get("__interrupt__"):
        payload = result["__interrupt__"][0].value
        if approval_handler is None:
            print(f"\n需要人工审批: {payload}")
            answer = input("允许执行？[y/N]: ").strip().lower()
            approved = answer in {"y", "yes"}
        else:
            approved = bool(approval_handler(payload))
        result = graph.invoke(Command(resume={"approved": approved}), config=config)
    result["thread_id"] = thread_id
    return result
