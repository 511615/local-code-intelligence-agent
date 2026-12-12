# Local Code Intelligence Agent 开发计划

## Goal

交付面向本地 Python 仓库的只读代码助手。用户能导入仓库、搜索或提问、查看可核对的源码证据，并在 RTX 4060 Laptop 上复跑检索和推理评测。

## Next Step

公开基准目标和第一阶段结果见 [RAG 公开基准目标](docs/benchmark-goal.md) 与 [Phase 2 全量结果](docs/phase-2.md#2026-12-13-首次全量结果)。RepoQA Python 100 题已经完成检索基线，向量在首次留出 80 题上 Recall@10 为 64/80，高于 BM25 的 20/80 和 RRF 的 48/80。接下来在不改模型的前提下实现 RepoQA 官方 BLEU method 4 / 0.8 单题评分，用真实 RepoQA 格式重复验证 16K 代码上下文稳定性，随后配对比较直接长上下文与 RAG。80 题只作冻结复验，不用于调参。CoReQA 暂列候选，待确认数据和评分器可复现后再决定是否采用。

## Current Phase

Phase 5.3 的独立审查待完成。公开 RAG 基准第一阶段已完成 RepoQA Python 100 题的向量、BM25 和 RRF 检索基线。官方评分协议已核对。17K 合成输入单次通过，但内存余量不足。接下来用真实 RepoQA 输入重复测稳定性，再实现同模型直接长上下文与 RAG 配对评测。目标、分组、评分定义和实测结果见 [RAG 公开基准目标](docs/benchmark-goal.md) 与 [Phase 2](docs/phase-2.md#2026-12-13-首次全量结果)。

## Phases

| 里程碑 | 对应 PRD | 依赖 | 范围 |
|---|---|---|---|
| Phase 0 | G08、G12 | 目标机 | 原生 Vulkan 推理和环境基线 |
| Phase 1 | G01、G02、G05 | Phase 0 的 Python 和 FTS5 验证 | 仓库快照、片段与稳定引用 |
| Phase 2 | G03、G12 | Phase 1 | BM25、向量、混合检索 |
| Phase 3 | G04、G05、G08、G09（Token 预算）、G13（基础计量） | Phase 0–2 | 只读问答、证据浏览、离线复现。MVP 在此验收 |
| Phase 4 | G06、G07、G09（历史）、G13（完整计量） | MVP | 静态结构增强、多步只读任务 |
| Phase 5 | G10、G11；G14 后续独立立项 | Phase 4 与独立隔离验证 | 有限修改、测试与产品化 |

以单人净投入粗估，Phase 0 为 1–2 天，Phase 1 为 3–5 天，Phase 2 为 3–5 天，Phase 3 为 4–7 天，MVP 合计约 11–19 个开发日。Phase 4–5 的排期在各自入口条件满足后细化。维护者按 [开发流程](docs/development-workflow.md) 管理契约、实现和验收记录。

### Phase 0: 本机推理基线
- **Status:** complete
- 维护者建立 Python 3.11 环境并验证 FTS5，锁定可运行的 Windows GPU 构建、模型哈希与启动参数。
- 已通过 4K 和 8K 负载矩阵，记录在 [Phase 0](docs/phase-0.md)。采用 Vulkan 作为 Windows 基线，CUDA 保留为独立对照。

### Phase 1: Python 仓库与快照索引
- **Status:** complete
- CLI、存储契约与复跑命令见 [Phase 1](docs/phase-1.md)。
- 后端工作包拥有仓库导入、过滤、AST 抽取和 SQLite 数据层。固定本地 Git 工作树采样语义、忽略规则、版本标识与文本回退。
- 从受控仓库导入并定位函数、异步函数、类、方法及源码行。用固定夹具覆盖解析失败、文件删除、同名符号、重建失败、索引过期。增量更新留在 Phase 4。
- 同库保存片段及证据，发布完成后读者可见；构建失败时保持上一代可查询。

### Phase 2: 三路检索与评测
- **Status:** complete
- 检索工作包拥有分词、Embedding、排序与离线评测。三路策略共享相同片段 ID、候选语料和去重逻辑。
- BM25 和向量分别排序，RRF 按名次融合。按仓库版本过滤，采用固定的并列排序规则。
- 在固定 Python RepoQA 子集复跑 Recall@5、Recall@10、MRR@10 与延迟，输出逐题记录。根据同批结果将默认策略设为向量。复跑命令与逐题报告见 [Phase 2](docs/phase-2.md)。
- 后续 RAG 调优已验证扩大候选与两种重排。默认向量排序继续使用。下一轮以 Phase 4 留出题建立端到端基线，按候选、入模证据和回答逐项定位漏答。

### Phase 3: 本地问答与 MVP 验收
- **Status:** complete
- API 工作包集成 FastAPI、本地推理适配器和 Token 预算。CLI 作为局部回归入口。最小界面覆盖导入、索引状态、问答、点击证据；流式输出在本阶段实现并验证断开、超时和错误状态。
- 服务端使用模型对应的模板和 tokenizer 校验最终输入，并预留输出预算。模型引用证据 ID，服务端校验 ID 后返回路径、行号和版本。
- 在同一固定仓库完成 [验收与评测](docs/acceptance.md)。引用有效性、越权读取防护、离线运行与三路报告均通过后发布 MVP。

### Phase 4: 调用关系与多步只读分析
- **Status:** complete
- 复用符号与证据层，解析可唯一确定的同模块和显式导入调用，保留调用点和解析状态。固定步骤先用顺序函数和持久化状态验证恢复，后续出现分支调度需求时再复评 LangGraph。
- 4.1 调用索引、4.2 调用关系辅助问答及 4.3 增量索引与向量复用均已完成本机验收。详见 [Phase 4](docs/phase-4.md) 和 [Phase 4.3](docs/phase-4.3.md#本机验收结果)。
- 4.3 已实现并验证增量重建与向量复用。缓存规则、本机结果及复跑口径见 [Phase 4.3](docs/phase-4.3.md)。
- 4.4 [有界调用链](docs/phase-4.md#44-有界调用链)已完成。4.5 [多步只读代码分析](docs/phase-4.5.md) 的首个命令行任务已通过本机验收。4.6 [网页问答历史](docs/phase-4.6.md) 已交付本地可选持久化和历史引用回看。4.7 [显式历史追问](docs/phase-4.7.md) 已完成本机验收。

### Phase 4.7: 历史摘要与上下文预算
- **Status:** complete
- 已交付显式单条历史追问、同快照补充检索、模型预算与页面状态。12 题对照的正确率和证据支持率均与独立提问持平。结果见 [Phase 4.7 本机验收](docs/phase-4.7.md#本机验收结果)。

### Phase 5: 有限修改、隔离测试与产品化
- **Status:** in_progress
- Phase 5.0 已交付基于 Git 提交的命令行差异预览，并完成 WSL 2 + rootless Podman 的隔离与资源限制实测。详见 [Phase 5.0](docs/phase-5.0.md)。Phase 5.1 的实现范围与验收见 [Phase 5.1](docs/phase-5.1.md)。
- Phase 5.1 已完成命令行隔离测试。[Phase 5.2](docs/phase-5.2.md) 已交付网页审批和结果查看。安全回写单独评审。
- 独立核算 SWE-bench 和完整多页面 UI 的范围。以安装复现、演示和运行报告收尾。

## Decisions Made

| 决策 | 依据 |
|---|---|
| 只读 Python MVP，阶段化扩大能力 | 保留 PRD 主线，让首个交付可独立验收 |
| Python AST + SQLite FTS5 + 同库向量 | 首版统一版本和事务，避免跨存储一致性形成前置依赖 |
| 单用户、单服务进程、单推理并发 | 当前显存和内存采样，资源阈值等 Phase 0 校准 |
| 使用原版 PRD/TDD 归档，首版实施范围以计划为准 | 保持需求来源、阶段取舍和验收口径可追溯 |

## Errors Encountered

| 现象 | 处理 |
|---|---|
| 当前工作区尚无产品 Git 仓库 | 在独立项目目录交付规划材料，Git 初始化纳入 Phase 0 |
| Python 3.11 与 llama-server 在当前命令环境不可用 | 现阶段完成环境盘点，Phase 0 选择并锁定具体制品 |
