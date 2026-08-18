# VeriForge

**基于 LangGraph 的可验证 Agent Harness**

VeriForge 源于企业 Agent 工程实践。针对单 Agent 在复杂长任务中容易遗漏步骤、结果缺少验证、失败过程难以追踪等问题，系统将 Planner、Executor 和 Validator 编排为三个权限受限的 Agent Loop，形成“规划—执行—风险判断—沙箱执行—验证回流”的有状态任务闭环。

LangGraph 负责节点编排、条件路由、Checkpoint 和中断恢复；Executor 通过 Function Call 调用工具并记录过程证据，Validator 根据任务完成清单逐项校验。高风险操作使用 `interrupt/resume` 等待人工审批，所有文件、代码和命令工具统一交由独立沙箱进程执行。

## 核心流程

```text
START → Planner → Executor → Risk Router
                          ├─ 低风险 → Sandbox
                          └─ 高风险 → Human Review
                                      ├─ 通过 → Sandbox
                                      └─ 拒绝 → Executor 重新决策

Sandbox → Validator
            ├─ 通过 → 下一任务 / END
            └─ 未通过 → Executor 补充执行
```

## 核心能力

- **LangGraph 有状态编排**：使用 `StateGraph` 连接 Planner、Executor、Risk Router、Human Review、Sandbox 和 Validator 节点。
- **三角色 Agent Loop**：Planner 负责任务拆解，Executor 负责工具执行，Validator 只负责独立验证。
- **Checkpoint 与线程隔离**：使用 SQLite Checkpointer 保存图状态，通过 `thread_id` 隔离不同任务执行链，支持审批中断后在当前运行时续跑。
- **证据驱动验证**：将 `done_when` 和 `deliverable` 归一化为 completion checklist，结合模型语义判断与程序集合检查收口。
- **人工审查**：写文件、修改代码和高风险 Shell 命令在执行前触发 LangGraph `interrupt`，审批后使用同一 `thread_id` 恢复。
- **独立沙箱边界**：Agent 进程不直接执行工具；沙箱 worker 使用 JSON 协议接收请求，并限制工作区、环境变量、执行时间和资源。
- **分角色工作记忆**：Planner、Executor、Validator 分别维护工作记忆，超限时压缩早期轨迹，并将失败经验写入 retry archive。
- **异常治理**：限制 Agent 步数、任务重试次数和总运行时间，对工具错误进行结构化回填。

## 安全边界

当前沙箱是面向本地开发与演示的**独立进程隔离**，不等同于强对抗的生产级容器沙箱。生产环境应保留现有 JSON 协议，将 worker 替换为 Docker、Kubernetes Job 或专用沙箱服务，并增加 seccomp、只读根文件系统、网络白名单和临时凭证。

SQLite Checkpoint 已持久化图的控制状态；LLM client、工具服务和工作记忆仍是进程内运行时对象。如需支持服务完全退出后跨进程恢复，还需增加 runtime 快照序列化和重建入口。

## 环境要求

- Python 3.10+（推荐 3.11）
- 可用的 OpenAI-Compatible API（OpenAI、DeepSeek 或本地 vLLM）
- 支持 Function Calling 的模型

## 快速开始

```bash
git clone https://github.com/Dream-0213/VeriForge.git
cd VeriForge
python3.11 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

配置 `.env`：

```dotenv
API_KEY=your_api_key
BASE_URL=https://api.example.com/v1
MODEL_NAME=your-model
LLM_TIMEOUT_SECONDS=120
```

启动 CLI：

```bash
python main_agent.py
```

CLI 遇到高风险操作时会停止执行并请求确认。Web UI 当前默认拒绝高风险操作：

```bash
python webui.py
```

## 项目结构

```text
VeriForge/
├── engine/
│   ├── langgraph_app.py     # StateGraph、Checkpoint、interrupt/resume
│   ├── main_loop.py         # Planner Agent Loop
│   ├── runner.py            # Executor Agent Loop
│   └── validator.py         # Validator Agent Loop 与清单校验
├── security/risk.py          # 确定性工具风险分级
├── sandbox/
│   ├── client.py            # 沙箱客户端
│   └── worker.py            # 独立执行进程
├── domain/                   # Task、ToDoList 和状态机
├── memory/                   # 分角色工作记忆与重试归档
├── llm/                      # Prompt、Function Call 协议与模型入口
├── tools/                    # 文件、Shell 和搜索工具
└── tests/                    # 状态图与安全边界测试
```

## 测试

```bash
python -m unittest discover -s tests -v
```
![功能演示](picture/executor.png)

## 运行状态

```text
PENDING → RUNNING → DONE
                    ├─ FAILED
                    └─ BLOCKED
```

`FAILED` 表示在现有条件下多次执行仍未成功；`BLOCKED` 表示缺少权限、文件或用户输入等外部条件。
![功能演示](picture/validator.png)
![功能演示](picture/result.png)

## 致谢

本项目在 self-harness 教学架构基础上迭代，后续引入 LangGraph 有状态编排、人工审查和独立沙箱执行边界。


## License

[MIT](LICENSE)
