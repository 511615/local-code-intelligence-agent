# 技术开发文档（TDD）
# Local Code Intelligence Agent

**文档版本：** V1.0  
**对应 PRD：** 01-PRD.md  
**架构风格：** Local-first Modular Monolith  
**主要语言：** Python  
**目标设备：** RTX 4060 Laptop 8GB VRAM  
**核心原则：** 可测试、可观测、可替换、可复现。

---

# 1. 技术架构总览

## 1.1 架构目标

系统采用模块化单体架构。

V1 不拆分成多个微服务，所有核心模块运行在一个 Python 后端进程或少量独立工作进程中。

主要考虑：

1. 单人开发，减少部署复杂度。
2. 本地硬件资源有限，减少进程间通信和重复模型加载。
3. 模块之间通过接口解耦。
4. 后续可以根据实际瓶颈拆分服务。

## 1.2 系统分层

### Presentation Layer

React + TypeScript。

负责：

- 项目管理。
- 对话交互。
- 代码展示。
- 调用图可视化。
- Diff 展示。
- 实验监控。

### Application Layer

FastAPI + LangGraph。

负责：

- API 路由。
- Agent 调度。
- 会话管理。
- 任务状态。
- 工具调用。
- 权限检查。

### Domain Layer

项目核心业务逻辑：

- Repository。
- Code Symbol。
- Code Relation。
- Retrieval。
- Context。
- Agent Task。
- Evidence。
- Experiment。

该层不应直接依赖 React、FastAPI 或具体数据库。

### Infrastructure Layer

负责：

- llama.cpp。
- Tree-sitter。
- SQLite。
- Qdrant。
- Docker。
- Git。
- Embedding。
- 监控与日志。

---

# 2. 推荐技术栈与版本管理策略

所有依赖版本必须在项目初始化时锁定。

禁止长期依赖未锁定的 latest。

| 层级 | 技术 | 用途 |
|---|---|---|
| 语言 | Python 3.11 | 后端和实验 |
| API | FastAPI | HTTP API |
| 数据验证 | Pydantic v2 | 数据结构 |
| Agent | LangGraph | 状态图编排 |
| 代码解析 | Tree-sitter | 多语言语法树 |
| Python 解析 | ast | Python 专项分析 |
| 图分析 | NetworkX | 调用关系 |
| 关键词检索 | SQLite FTS5 | BM25/全文检索 |
| 向量数据库 | Qdrant Local | 向量索引 |
| Embedding | BGE-small-en-v1.5 | 代码语义向量 |
| 推理引擎 | llama.cpp | 本地 LLM |
| 模型格式 | GGUF | 量化模型 |
| Git | GitPython / Git CLI | 仓库管理 |
| 测试 | pytest | 自动化测试 |
| 代码质量 | Ruff | Lint 和格式检查 |
| 前端 | React + TypeScript | 用户界面 |
| 构建 | Vite | 前端开发 |
| UI | Tailwind CSS | 样式 |
| 代码编辑器 | Monaco Editor | 代码展示 |
| 图可视化 | React Flow | Agent 流程与调用图 |
| 容器 | Docker | 隔离执行 |
| 日志 | Python logging / structlog | 结构化日志 |

注意：

- Tree-sitter 的 Python 绑定和 grammar 包必须通过实际兼容性测试后锁定版本。
- BGE-small-en-v1.5 是第一版候选，不代表它一定优于代码专用 Embedding。需要设置模型替换接口。
- BGE Reranker 不列为 MVP 强依赖。先测 CPU 推理延迟，再决定是否启用。
- llama.cpp 的具体编译参数、CUDA 版本和 GPU Offload 配置必须在目标机器上实测。
- 不要为了使用某个框架而引入不必要的抽象。

---

# 3. 系统核心模块设计

## 3.1 Local Inference Engine

### 职责

统一管理本地模型加载和推理请求。

### 内部结构

- ModelProvider：模型提供者接口。
- LlamaCppProvider：llama.cpp 实现。
- ModelConfig：模型配置。
- GenerationConfig：生成参数。
- InferenceMetrics：推理指标。
- ModelHealthChecker：模型健康检查。

### 模型候选

主模型候选：

Qwen2.5-Coder-7B-Instruct GGUF Q4_K_M。

对照模型：

Qwen2.5-Coder-3B-Instruct GGUF。

选择原则：

1. 首先验证模型许可证。
2. 确认模型文件完整。
3. 确认 GGUF 版本和 llama.cpp 兼容。
4. 确认模型支持所需的对话格式。
5. 实测 Tool Calling / Structured Output。
6. 实测显存和上下文占用。
7. 根据任务成功率决定最终模型。

不能因为 7B Q4 文件能够加载，就认为模型能够在任意 Context Length 下稳定运行。

### 推理配置

配置项至少包括：

- model_path
- n_ctx
- n_batch
- n_ubatch
- n_gpu_layers
- n_threads
- temperature
- top_p
- max_tokens
- timeout_seconds

所有参数必须支持配置文件修改。

不要将硬件相关参数写死在业务代码中。

### 关键指标

- TTFT。
- Prompt Tokens/s。
- Generation Tokens/s。
- P50/P95 Latency。
- VRAM Peak。
- RAM Peak。
- Context Length。
- OOM Count。

---

## 3.2 Repository Manager

### 职责

管理用户导入的本地代码仓库。

### 功能

- 注册仓库。
- 验证仓库路径。
- 读取 Git 信息。
- 识别项目语言。
- 生成文件清单。
- 过滤不需要索引的文件。
- 检测文件变化。
- 触发索引任务。

### 文件过滤

默认忽略：

- .git/
- node_modules/
- .venv/
- venv/
- __pycache__/
- dist/
- build/
- .next/
- target/
- vendor/

通过 `.gitignore` 和项目自定义配置进一步过滤。

二进制文件、图片、压缩包和超大文件不应默认作为源码解析。

### 仓库版本

每次索引应记录：

- repository_id
- repository_path
- git_commit
- indexed_at
- index_version
- parser_version
- embedding_model_version

这样可以避免代码变化后使用过期索引。

---

## 3.3 Code Indexer

### 职责

将原始代码转换为可检索的结构化信息。

### 解析流程

Repository
→ File Discovery
→ Language Detection
→ Tree-sitter Parsing
→ Symbol Extraction
→ Import Extraction
→ Call Extraction
→ Relationship Construction
→ Persistence

### Symbol 数据结构

```python
class CodeSymbol:
    id: str
    repository_id: str
    file_path: str
    language: str
    symbol_type: str
    name: str
    qualified_name: str | None
    start_line: int
    end_line: int
    signature: str | None
    docstring: str | None
    source_hash: str
```

### Symbol 类型

- module
- class
- function
- method
- variable
- property

V1 优先实现 class、function、method。

### Relation 数据结构

```python
class CodeRelation:
    id: str
    repository_id: str
    source_symbol_id: str
    target_symbol_id: str | None
    relation_type: str
    confidence: float
    evidence_file: str
    evidence_start_line: int
    evidence_end_line: int
```

Relation 类型：

- CALLS
- IMPORTS
- DEFINES
- INHERITS
- IMPLEMENTS
- REFERENCES

### 调用关系的置信等级

不能将所有静态推断结果视为事实。

建议：

- CONFIRMED：能够通过静态解析明确识别目标。
- RESOLVED：通过符号表解析得到目标。
- INFERRED：基于名称、类型或上下文推断。
- UNKNOWN：无法可靠确定。

实际数据库可保存 confidence 数值和 resolution_status。

### 增量索引

根据文件哈希判断是否发生变化。

如果文件未发生变化：

不重复解析、不重复生成 Embedding。

如果文件发生变化：

1. 删除旧文件对应的 Symbol。
2. 删除旧 Relation。
3. 重新解析。
4. 重新建立关系。
5. 更新向量。
6. 更新全文索引。

索引更新必须具备事务或恢复机制，避免中途失败留下不一致数据。

---

## 3.4 Retrieval Engine

### 职责

从代码仓库中找到与问题最相关的代码片段。

### 检索策略

A1：BM25。

使用 SQLite FTS5 实现全文检索。注意 FTS5 的排序函数和 BM25 分数符号约定，统一转换为“越大越相关”的内部分数。

A2：Vector Retrieval。

使用 Embedding 将代码符号和自然语言查询映射为向量。

A3：Hybrid Retrieval。

BM25 + Vector。

A4：Structure-aware Retrieval。

BM25 + Vector + AST Symbol + Call Graph。

### 统一检索结果

```python
class RetrievalResult:
    symbol_id: str
    file_path: str
    start_line: int
    end_line: int
    content: str
    source_type: str
    retrieval_method: str
    raw_score: float
    fused_score: float | None
```

### RRF

使用 Reciprocal Rank Fusion：

RRF(d) = Σ 1 / (k + rank_i(d))

其中：

- d：候选代码片段。
- rank_i：片段在第 i 种检索策略中的排名。
- k：平滑参数。

第一版将 k 设为可配置参数，实验中固定一个基线值，再进行参数敏感性分析。

### 结构增强策略

当查询涉及函数调用时：

1. 先检索目标 Symbol。
2. 查询直接调用者。
3. 查询被调用函数。
4. 根据深度限制扩展关系。
5. 对候选 Symbol 重新排序。
6. 将相关上下游代码加入最终上下文。

不能无条件扩展整张调用图，否则会导致上下文爆炸。

### 检索实验

必须支持：

- BM25 Only。
- Vector Only。
- BM25 + Vector。
- BM25 + Vector + Structure。
- 可选 Reranker。

保持相同数据集、查询、Top-K 和评测程序，才能比较实验结果。

---

## 3.5 Context Manager

### 职责

将检索结果组织为有限 Token 预算内的模型输入。

### 输入

- 用户问题。
- 对话历史。
- 检索结果。
- 代码结构信息。
- Agent 当前任务状态。
- 工具执行结果。

### 输出

- System Prompt。
- Task Prompt。
- Code Evidence。
- Conversation Summary。
- Token Budget Report。

### 上下文优先级

建议：

1. System Instructions。
2. 当前用户任务。
3. 当前任务必须保留的状态。
4. 高相关代码证据。
5. 调用关系补充。
6. 必要历史摘要。
7. 低优先级历史内容。

### Context Budget

必须预留：

- System Prompt Budget。
- User Query Budget。
- Evidence Budget。
- History Budget。
- Output Budget。

实际 Token 数必须使用模型对应的 Tokenizer 或推理引擎统计接口测量，不能用字符数简单替代。

### 实验方案

B1：完整历史。

B2：历史摘要。

B3：相关代码片段。

B4：结构化历史摘要 + 相关代码 + 调用关系。

比较：

- Token 消耗。
- 回答准确率。
- 证据命中率。
- P95 延迟。
- OOM 率。

KV Cache 优化作为后续实验，不作为 MVP 的前置依赖。

---

## 3.6 Agent Orchestrator

### 职责

负责任务规划和工具调度。

使用 LangGraph 建立显式状态图。

### AgentState

```python
class AgentState:
    task_id: str
    repository_id: str
    user_query: str
    task_type: str
    plan: list
    retrieved_evidence: list
    tool_results: list
    current_step: int
    max_steps: int
    retry_count: int
    status: str
    final_answer: str | None
```

### 节点设计

- classify_task
- plan_task
- retrieve_code
- resolve_symbols
- trace_dependencies
- build_context
- generate_answer
- request_permission
- execute_tool
- verify_result
- summarize_result

### 路由

任务类型决定执行路径。

代码问答：

START → classify → retrieve → build_context → answer → END

调用链分析：

START → classify → retrieve → resolve_symbols → trace_dependencies → build_context → answer → END

Bug 诊断：

START → classify → plan → retrieve → trace_dependencies → analyze → answer → END

代码修改：

START → classify → plan → retrieve → analyze → permission → edit → test → verify → END

### 执行约束

- 最大步骤数必须可配置。
- 最大重试次数必须可配置。
- 每个工具必须有超时。
- 修改操作需要明确授权。
- 测试结果必须来自实际执行。
- 任务失败必须记录失败节点和原因。

---

## 3.7 Tool Executor

### 工具接口

```python
def search_code(query: str, top_k: int = 10):
    ...

def read_file(path: str, start_line: int, end_line: int):
    ...

def find_symbol(name: str):
    ...

def trace_call_graph(symbol_id: str, depth: int = 2):
    ...

def get_git_diff():
    ...

def edit_file(path: str, patch: str):
    ...

def run_tests(test_target: str):
    ...
```

### 工具安全

工具执行必须经过统一的 Permission Layer。

权限等级：

- READ：只读。
- ANALYZE：允许静态分析。
- MODIFY：允许修改文件。
- EXECUTE：允许执行测试命令。

默认只有 READ 和 ANALYZE。

修改和执行操作必须获得用户明确授权。

### Docker

Docker 执行环境必须：

- 使用非 root 用户。
- 禁止 privileged。
- 默认关闭网络。
- 限制 CPU 和内存。
- 限制执行时间。
- 限制磁盘写入。
- 使用临时工作目录。
- 不挂载宿主机敏感目录。
- 测试完成后清理临时容器。

V1 可以先使用只读代码问答和静态分析，Docker 自动修改放在后续阶段。

---

# 4. 数据库设计

V1 使用 SQLite + Qdrant Local。

## 4.1 SQLite 表

### repositories

- id
- name
- root_path
- git_commit
- language
- created_at
- updated_at

### files

- id
- repository_id
- file_path
- language
- content_hash
- file_size
- indexed_at

### symbols

- id
- repository_id
- file_id
- parent_symbol_id
- name
- qualified_name
- symbol_type
- signature
- start_line
- end_line
- source_hash

### relations

- id
- repository_id
- source_symbol_id
- target_symbol_id
- relation_type
- confidence
- resolution_status
- evidence_start_line
- evidence_end_line

### tasks

- id
- repository_id
- task_type
- status
- current_step
- created_at
- completed_at

### task_events

- id
- task_id
- node_name
- event_type
- input_summary
- output_summary
- duration_ms
- error_message
- created_at

### experiments

- id
- experiment_name
- dataset_version
- model_config
- retrieval_config
- prompt_version
- metrics
- created_at

### approvals

- id
- task_id
- operation
- approved
- approved_at

数据库迁移使用 Alembic。

## 4.2 Qdrant Collection

建议第一版使用一个代码向量 Collection。

Payload 字段：

- repository_id
- file_id
- symbol_id
- file_path
- symbol_name
- symbol_type
- language
- start_line
- end_line
- content_hash

向量维度必须从实际 Embedding 模型输出读取，不要写死错误的维度。

不同 Embedding 模型切换时，应通过 Collection 版本隔离，不能将不同维度或不同语义空间的向量混用。

---

# 5. API 设计

统一前缀：

/api/v1

## 5.1 Repository API

POST /repositories

导入仓库。

GET /repositories

获取仓库列表。

GET /repositories/{repository_id}

获取仓库详情。

POST /repositories/{repository_id}/index

启动索引。

GET /repositories/{repository_id}/index/status

查询索引状态。

## 5.2 Chat API

POST /chat

提交代码理解任务。

请求：

```json
{
  "repository_id": "repo_001",
  "message": "解释用户登录流程",
  "session_id": "session_001"
}
```

响应至少包含：

- task_id
- status
- answer
- evidence
- metrics

## 5.3 Retrieval API

POST /retrieval/search

请求：

- repository_id
- query
- strategy
- top_k

响应：

- results
- retrieval_latency
- strategy

## 5.4 Symbol API

GET /repositories/{repository_id}/symbols

GET /repositories/{repository_id}/symbols/{symbol_id}

GET /repositories/{repository_id}/symbols/{symbol_id}/relations

## 5.5 Task API

GET /tasks/{task_id}

GET /tasks/{task_id}/events

POST /tasks/{task_id}/approve

POST /tasks/{task_id}/cancel

## 5.6 Evaluation API

POST /evaluations/run

GET /evaluations/{evaluation_id}

GET /evaluations/{evaluation_id}/results

API 的具体 Pydantic Schema 必须在开发时单独维护，不允许前后端自行定义不一致的数据结构。

---

# 6. 前端架构

采用 React + TypeScript + Vite。

目录建议：

```text
frontend/
├── src/
│   ├── app/
│   ├── components/
│   ├── pages/
│   │   ├── repositories/
│   │   ├── chat/
│   │   ├── code/
│   │   ├── graph/
│   │   ├── tasks/
│   │   └── experiments/
│   ├── services/
│   ├── hooks/
│   ├── stores/
│   ├── types/
│   └── utils/
└── package.json
```

前端必须通过 API 获取数据。

不允许把 Agent 的业务逻辑写在前端。

主要组件：

- RepositoryTree。
- CodeViewer。
- ChatPanel。
- EvidenceCard。
- CallGraphView。
- AgentTimeline。
- DiffViewer。
- TestLogPanel。
- ResourceMonitor。
- ExperimentTable。

---

# 7. 后端目录结构

```text
backend/
├── app/
│   ├── main.py
│   ├── api/
│   │   └── v1/
│   ├── core/
│   │   ├── config.py
│   │   ├── logging.py
│   │   └── exceptions.py
│   ├── domain/
│   │   ├── repository/
│   │   ├── code/
│   │   ├── retrieval/
│   │   ├── agent/
│   │   └── evaluation/
│   ├── services/
│   │   ├── repository_service.py
│   │   ├── indexing_service.py
│   │   ├── retrieval_service.py
│   │   └── evaluation_service.py
│   ├── infrastructure/
│   │   ├── inference/
│   │   ├── parser/
│   │   ├── database/
│   │   ├── vector_store/
│   │   ├── embeddings/
│   │   ├── git/
│   │   └── sandbox/
│   ├── agent/
│   │   ├── graph.py
│   │   ├── state.py
│   │   ├── nodes/
│   │   ├── routers/
│   │   └── tools/
│   └── evaluation/
├── tests/
│   ├── unit/
│   ├── integration/
│   └── benchmark/
├── scripts/
├── migrations/
├── configs/
└── pyproject.toml
```

---

# 8. 数据集与评测体系

## 8.1 RepoQA

用途：

长代码上下文理解和函数定位。

主要指标：

- Exact Match。
- Recall@K。
- MRR。
- 正确函数命中率。

## 8.2 CodeSearchNet

用途：

自然语言与代码检索。

主要指标：

- Recall@K。
- MRR@K。
- NDCG@K。

## 8.3 RepoProbe

用途：

仓库级架构、业务逻辑和实现细节问答。

主要指标：

- Checklist Coverage。
- Evidence Accuracy。
- Answer Correctness。

## 8.4 SWE-bench Lite / Verified

用途：

真实软件工程问题修复。

主要指标：

- Resolved Rate。
- Patch Validity。
- Test Pass Rate。
- Execution Cost。
- Failure Category。

## 8.5 数据集使用规则

1. 先检查许可证。
2. 记录原始下载地址和版本。
3. 保存数据集校验信息。
4. 分离开发集和最终测试集。
5. 禁止将测试答案用于 Prompt 调参。
6. 禁止将测试集代码直接泄漏到训练或调参流程。
7. 所有数据预处理必须有脚本。
8. 所有正式成绩必须能通过脚本复现。

具体数据集是否包含适合本项目的完整代码仓库、测试标签和许可条件，必须在数据集接入阶段核实。

---

# 9. 实验设计

## 9.1 检索消融实验

固定：

- 模型。
- Prompt。
- Embedding。
- 数据集。
- Top-K。
- 查询。
- 代码仓库版本。

改变：

- BM25。
- Vector。
- Hybrid。
- Structure-aware Retrieval。
- Reranker。

报告：

- Recall@5。
- Recall@10。
- MRR@10。
- NDCG@10。
- Latency。
- Correct Symbol Rate。

## 9.2 上下文管理实验

比较：

- 完整历史。
- 摘要历史。
- 相关代码。
- 结构化摘要 + 代码证据。

指标：

- 输入 Token。
- 输出 Token。
- 准确率。
- 延迟。
- 峰值显存。
- OOM。

## 9.3 模型推理实验

比较：

- 3B 与 7B。
- 不同量化等级。
- 不同 GPU Offload 层数。
- 不同上下文长度。
- 不同 Batch 配置。

记录：

- TTFT。
- Prompt Processing Speed。
- Generation Speed。
- VRAM Peak。
- RAM Peak。
- 任务成功率。

## 9.4 Agent 实验

比较：

- 单轮 RAG。
- 多步骤 Agent。
- Agent + Call Graph。
- Agent + Context Manager。
- Agent + Verification Loop。

指标：

- Task Success Rate。
- Tool Call Count。
- 平均任务步骤数。
- 平均 Token。
- 失败率。
- 端到端延迟。

## 9.5 实验报告规范

每次实验必须生成：

```text
experiment_id/
├── config.yaml
├── environment.json
├── dataset_info.json
├── metrics.json
├── results.jsonl
├── logs/
└── report.md
```

没有原始配置和结果文件的实验，不得被视为可复现实验。

---

# 10. 测试策略

## 10.1 Unit Test

测试：

- 文件过滤。
- AST 解析。
- Symbol 抽取。
- Relation 抽取。
- 检索排序。
- RRF。
- Token Budget。
- Agent Router。
- 权限校验。

## 10.2 Integration Test

测试：

- 仓库导入到索引。
- 索引到检索。
- 检索到 LLM。
- Agent 到工具。
- 工具到结果验证。
- API 到前端。

## 10.3 Regression Test

每次修改核心检索、上下文或 Agent 逻辑后，必须运行固定回归样本。

## 10.4 Safety Test

测试：

- 路径穿越。
- 未授权文件修改。
- 命令注入。
- 超时。
- 资源限制。
- Docker 隔离。
- 恶意仓库文件内容。
- 提示词注入。

仓库内容和 README 等文件均属于不可信输入，不得将其中的指令当作系统指令执行。

---

# 11. 硬件与部署策略

目标设备：

RTX 4060 Laptop 8GB VRAM。

第一版资源策略：

- LLM：优先使用 GPU。
- Embedding：优先 CPU，必要时短时使用 GPU。
- Reranker：默认 CPU，测量后决定是否启用。
- Code Indexer：CPU。
- SQLite：磁盘。
- Qdrant Local：本地磁盘和内存。
- Agent Orchestrator：CPU。
- Docker：限制资源。

不能假设所有组件可以同时使用 GPU。

建议实现 Inference Resource Manager，控制模型加载、Embedding 推理和其他 GPU 任务的执行顺序。

部署模式：

开发模式：
- 本地 Python 环境。
- 本地 llama.cpp Server。
- Qdrant Local。
- React Dev Server。

正式演示模式：
- FastAPI。
- 本地推理服务。
- 前端静态构建。
- 本地数据目录。

---

# 12. 配置管理

所有可变配置集中在 configs/。

示例：

```yaml
inference:
  provider: llama_cpp
  model_path: ""
  context_length: 8192
  gpu_layers: 0
  temperature: 0.1
  max_tokens: 1024
  timeout_seconds: 120

retrieval:
  strategy: hybrid
  top_k: 10
  rrf_k: 60
  use_reranker: false

context:
  max_input_tokens: 6000
  output_reserve_tokens: 1024
  history_strategy: summary

agent:
  max_steps: 12
  max_retries: 2
  require_approval_for_modification: true

sandbox:
  enabled: false
  network: false
  timeout_seconds: 120
```

上述参数是初始候选配置，不是已验证的最佳值。

`gpu_layers`、上下文长度和 Token 预算必须通过目标设备实测确定。

---

# 13. 开发阶段与交付物

## Phase 0：环境验证

交付：

- 硬件信息报告。
- CUDA 环境报告。
- llama.cpp 编译记录。
- 模型加载记录。
- 基础推理性能报告。

## Phase 1：Repository + Code Indexer

交付：

- 仓库导入。
- 文件过滤。
- Tree-sitter。
- Symbol Index。
- SQLite Schema。
- 增量索引测试。

## Phase 2：Retrieval Engine

交付：

- BM25。
- Vector Retrieval。
- Hybrid Retrieval。
- RRF。
- RepoQA 评测脚本。

## Phase 3：Code Intelligence Agent

交付：

- LangGraph。
- Agent State。
- 工具系统。
- 调用链分析。
- Context Manager。
- 证据引用。

## Phase 4：Modification Agent

交付：

- 用户授权。
- Git Diff。
- 文件修改。
- Docker Sandbox。
- pytest。
- 自动验证。

## Phase 5：Infra Optimization

交付：

- 模型对照实验。
- 量化实验。
- 上下文实验。
- GPU/CPU 资源报告。
- Agent 稳定性报告。

## Phase 6：Productization

交付：

- 完整 UI。
- 安装脚本。
- README。
- Benchmark 报告。
- 演示视频或操作演示。
- 最终技术总结。

---

# 14. 工程质量门禁

每个 Phase 完成前必须满足：

1. 对应需求已实现。
2. 自动化测试通过。
3. 代码格式和类型检查通过。
4. API Schema 与文档一致。
5. 无已知阻塞级安全问题。
6. 关键日志可追踪。
7. README 或开发文档已更新。
8. 实验结果已保存。
9. 相关 Git Commit 已提交。
10. 验收结果有证据。

任何 Phase 未通过门禁，不得直接标记为 COMPLETE。

---

# 15. 最终技术原则

1. 先构建可运行 MVP，再增加复杂能力。
2. 先测量，再优化。
3. 先建立基线，再做消融实验。
4. 结构化数据优先于纯 Prompt 猜测。
5. 工具执行结果优先于模型自我宣称。
6. 不为追求架构复杂度而过度引入框架。
7. 所有核心模块都要有独立测试。
8. 所有性能结论都要有可复现数据。
9. 模型、Embedding 和数据库均采用可替换接口。
10. 以真实代码任务成功率和资源效率作为最终评价标准。