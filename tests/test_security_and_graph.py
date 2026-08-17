import tempfile
import unittest
from pathlib import Path

from domain.types import AgentAction
from engine.langgraph_app import build_graph
from sandbox import SandboxClient
from security.risk import classify_action
from tools.core.service import ToolService


class SecurityAndGraphTests(unittest.TestCase):
    def test_write_requires_human_approval(self):
        decision = classify_action(
            AgentAction(think="", tool="write", parameters={"file_path": "a.txt", "content": "x"})
        )
        self.assertTrue(decision.requires_approval)
        self.assertEqual(decision.level, "high")

    def test_read_is_low_risk(self):
        decision = classify_action(AgentAction(think="", tool="read", parameters={"file_path": "README.md"}))
        self.assertFalse(decision.requires_approval)
        self.assertEqual(decision.level, "low")

    def test_tool_service_rejects_workspace_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ToolService.bootstrap(workspace=directory)
            result = service.execute("read", {"file_path": "../outside.txt"})
            self.assertFalse(result["success"])
            self.assertIn("工作区", result["error"])

    def test_sandbox_executes_in_separate_process(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "hello.txt"
            target.write_text("hello", encoding="utf-8")
            result = SandboxClient(directory).execute("read", {"file_path": "hello.txt"})
            self.assertTrue(result["success"])
            self.assertIn("hello", str(result))
            self.assertTrue(result["execution_id"])

    def test_graph_contains_human_review_and_validator(self):
        with tempfile.TemporaryDirectory() as directory:
            graph = build_graph(str(Path(directory) / "checkpoints.sqlite"))
            nodes = set(graph.get_graph().nodes)
            required = {"planner", "executor", "risk_router", "human_review", "sandbox", "validator"}
            self.assertTrue(required <= nodes)


if __name__ == "__main__":
    unittest.main()
