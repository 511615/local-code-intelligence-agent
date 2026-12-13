# 本机可行性分析

采样日期 2026-12-09。范围为两份 V1.0 原稿、本机环境探查和上游文档核对。

| 项目 | 本机证据 | 开发决策 |
|---|---|---|
| 操作系统 | Windows 10 家庭版 22H2，Build 19045 | Windows 原生交付作为首版基线 |
| CPU | i9-13900HX，24 核 32 线程 | AST、BM25 和 Embedding 用 CPU。首轮 Embedding 批大小 16，索引与问答串行 |
| 内存 | 可见约 15.7 GiB，抽样时空闲约 4.5 GiB | 有条件运行。先测整个进程组的内存和换页，按需减小批大小，避免模型加载、索引和长评测同时运行 |
| GPU | RTX 4060 Laptop，8188 MiB，已占 1622 MiB，驱动 621.40 | 抽样余量约 6566 MiB。7B Q4_K_M 从 4K、单并发起测，8K 作为对照 |
| 磁盘 | C 盘可用约 201 GiB，D 盘约 2732 GiB | 文档与项目根留在当前工作区，权重、外部数据和大结果可配置到 D 盘 |
| 工具 | Python 3.13.3 和 3.9、Git、Node/npm、CUDA Toolkit 12.5 的 nvcc 可见。PATH 未发现 uv、CMake、Docker 或 llama-server | 按 TDD 用 Python 3.11 建隔离环境。先试锁定版本的官方 Windows 预编译推理后端，随后验证 GPU 层卸载 |
| 全文检索 | 本机 Python 3.13 的 SQLite 3.49.1 跑通 FTS5。默认分词能命中 refresh_token 的 refresh，User 检不到 UserService | 在锁定的 Python 3.11 环境复验 FTS5。索引完整标识符与下划线、驼峰拆分词 |

## 显存估算与验证

公开 7B Q4_K_M 权重约 4.68 GB，约 4.36 GiB。按公开模型配置的 28 层、4 个 KV heads、每头 128 维和 FP16 K/V，单并发裸 KV 在 4096 token 时约 224 MiB，在 8192 token 时约 448 MiB。实际峰值还包含计算缓冲、分配对齐、后端开销及系统占用。余量支持做验证，但权重文件大小和裸 KV 估算只能用于排实验优先级。 [官方权重](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF/tree/main) · [模型配置](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct/raw/main/config.json) · [llama.cpp](https://github.com/ggml-org/llama.cpp)

Phase 0 记录电源模式、后台占用、推理后端版本与日志、模型来源和 SHA-256、实际 GPU 卸载层数，以及各用例显存、系统可用内存、首 Token 延迟和生成吞吐。先跑 GPU 4K，再按结果决定 8K、部分层卸载或更小模型。若 3B 进入备选，先复核所选具体制品许可。 [3B 上游许可证](https://huggingface.co/Qwen/Qwen2.5-Coder-3B-Instruct/blob/main/LICENSE)

## 功能和实验结论

- Python 只读闭环可先立项。最大未决项是本地模型在当前 Windows 组合和资源占用下的稳定性与质量。
- MVP 用 Python AST、SQLite FTS5、同库向量与 NumPy 精确检索，先固定一套片段语料和同一代索引。若规模或延迟达不到门槛，再测 Qdrant Local。从源文档 TDD 的双存储调整为单库存储属于本计划的工程取舍。
- BGE-small-en-v1.5 作为英文基线。中文是显式待验证指标，直接中文查询和标识符混合查询分组，后续可用同一题集比较候选模型。 [模型卡](https://huggingface.co/BAAI/bge-small-en-v1.5)
- RepoQA 用于 Python 函数定位对照，跨文件问答和证据质量走独立人工标注。 [RepoQA 任务定义](https://github.com/evalplus/repoqa#-search-needle-function-snf)
- 自动修改与隔离执行走后续里程碑。Docker 官方 Windows 10 支持矩阵列出的版本为 Enterprise、Pro、Education，本机为 Home。需要独立验证受支持的 Linux 执行环境、隔离和资源预算。 [Docker Desktop Windows 支持要求](https://docs.docker.com/desktop/setup/install/windows-install/)

## 验证状态

已执行硬件与可见工具采集、SQLite 内存库 FTS5 检查、外部文档核对。推理吞吐、VRAM/RAM 峰值、模型与运行时兼容、检索效果和隔离执行均留给相应里程碑实测。

## 2026-12-10 实测更新

在本机现有 Python 3.11.3 的独立虚拟环境通过 FTS5。RTX 4060 Laptop 上使用 llama.cpp b12644 Vulkan 和已验证的 7B Q4_K_M 模型跑通了 4K 和 8K，各 6 次，均完整卸载 29 层。完整指标见 [Phase 0 本机实测](docs/phase-0.md#本机实测)。

本机 CUDA 4K 对照已通过，主包和运行库均通过 SHA-256 校验。Phase 2 使用 CPU 完成 BGE 编码与三路检索评测，ONNX Runtime 1.22.1 在本机加载 DLL 失败，1.20.1 已通过真实模型运行验证。见 [Phase 2 检索与评测](docs/phase-2.md)。

## 2026-12-11 Phase 4.2 就绪核查

- 续接计划时确认项目根目录 `task_plan.md` 是当前唯一计划；无 Git 提交，所有现有项目文件均未跟踪，当前目录没有已提交或暂存改动。
- Phase 4.2 的既有规格已锁定 A3/A4 的候选次序、同一快照、混合检索、共同 Token 预算及留出集哈希要求；现有 `scripts/evaluate_qa.py` 固定读取 Phase 3 的 20 道调参题，不能直接充当留出评测入口。
- `backend.answer.collect_evidence` 已接入可选的一跳调用图扩展。评测记录候选来源、次序以及实际入模证据 ID。
- 独立 Phase 4 留出集已锁定 12 道题和 24 个调用点。核验了固定归档、源码位置和索引对应关系，并冻结题目及标签哈希。哈希见 [Phase 4](docs/phase-4.md#42-留出评测)。
- 本阶段使用已有固定 Marshmallow 归档及本机 CUDA 4K、Qwen2.5-Coder-7B Q4_K_M 和 BGE CPU 制品；不变更模型或推理参数。


## 2026-12-11 Phase 4.3 代码事实

- `build_snapshot` 当前对每个有效 Python 文件执行源码读取、AST 解析、片段生成及全量调用关系收集。发布事务覆盖新证据、关系和 `active` 指针，快照表已有文件 SHA-256 清单。
- `CallGraph` 的跨模块解析依赖同一快照所有模块的导入、绑定和属性写入事实。仅复制旧调用边无法正确处理变化文件对其他模块的影响。
- `Retrieval.prepare_vectors` 的完整矩阵键包含快照版本、编码器身份和证据 ID 次序。新版本会改变版本与证据 ID，因此当前快照矩阵不会自动命中。
- Phase 4.3 已按路径、源文件 SHA-256 和规则身份复用单文件解析事实，并按 BGE 实际输入文本复用向量项。缓存只为加速，解析事实不匹配或损坏时回退到完整解析。缓存表字段布局冲突时停用对应缓存，不覆盖原表。固定 Marshmallow 对照结果见 [Phase 4.3 本机验收](docs/phase-4.3.md#本机验收结果)。
- 当前工作区没有 Git 提交，既有文件均未跟踪。只读审查前保留现状，未创建提交或分支。

## 2026-12-11 Phase 4.5 代码事实

- `trace_calls` 在同一次只读事务中消歧并遍历，但深度为 0 或没有边时不返回起点定义。任务需在同一事务中取定义证据，沿用现有 `trace` 接口。
- `Retrieval` 的 BM25 会按快照临时构建内存 FTS5，排序和语料构建都应纳入整理阶段的软截止。`ask` 当前自行检索并将 HTTP 错误统一包装，任务生成阶段需要从明确的候选证据入口调用，并识别可以重试的底层失败。
- `data/` 已在 Git 忽略清单。独立任务库可以沿用现有数据目录约定，索引库继续通过只读连接查询。

## 2026-12-11 Phase 5.0 隔离验证进度

- 初次盘点时 WSL Ubuntu 尚未注册，临时副本结果不能证明容器隔离。后续安装并完成 rootless Podman 实测，结果见下节和 [Phase 5.0](docs/phase-5.0.md)。

## 2026-12-11 Phase 5.0 Linux 容器实测

- Windows 10 Home 22H2 的 WSL 2 Ubuntu 24.04.5 已运行。Podman 4.9.3 以 `lcia-sandbox` 非管理员账户 rootless 工作，存储为 overlay，cgroup v2 可用。
- Ubuntu 软件源制作的 Python 3.12.3 最小运行镜像 `localhost/lcia-phase5:noble` 已导入本地 Podman。OCI image ID 为 `sha256:156726bbc8b95461603d2af7d5abb3613b1a574f2bc2aebebb8c4e0a00c90a9b`。仅作本机隔离验证，不是已打包的产品运行时。
- 实测关闭网络与代理继承、容器文件只读、一次性副本只读挂载、宿主合成凭据和路径不可见、CPU 0.5 核、内存 128 MiB 且禁用交换、PID 32、`/tmp` 和 `/dev/shm` 各 16 MiB。资源超限分别触发 CPU 节流、cgroup OOM、进程创建失败及 tmpfs 写入失败。
- 12 秒容器超时及显式强制取消均已清理主进程与子进程。`--log-driver=none` 不在容器主机端保存日志，但前台 stdout 仍到调用方。将由后续运行入口实施 stdout/stderr 字节限制。`max-size` 参数未作为硬界限使用。
- 真实仓库测试命令、项目测试依赖的 Linux 安装、产品 API/CLI 调用适配器和网页审批尚未验收。详细结果及容器参数见 [Phase 5.0](docs/phase-5.0.md)。

## 2026-12-13 公开 RAG 基准目标

- 当前首要量化目标改为公开基准，不再把自建 20 题的 16/20 当作 RAG 优化目标。第一阶段使用已固定哈希的 RepoQA Python 100 题做检索评测，其中 Black 和 Marshmallow 的 20 题已经用于项目开发，另外 80 题先作为本项目留出基线。
- RepoQA 官方任务和项目当前实现的检索召回不是同一分数协议。项目的 Recall@K/MRR 可用于检索阶段，但不能和论文的端到端答案分数直接比较。CoReQA 更符合仓库级问答目标，其论文指出任务需结合检索与回答生成，并用 LLM-as-a-judge 从多个维度评分。
- RepoSearch-R1 论文在摘要中报告相对无检索方法的答案完整度提升，但其方法包含 MCTS、强化学习和训练阶段，模型及筛题协议也不同。只作为外部研究背景，不把其增益定为本地 7B RAG 的验收门槛。
- 一手来源：RepoQA 任务入口 https://github.com/evalplus/repoqa ，CoReQA 论文 https://arxiv.org/abs/2501.03447 ，RepoSearch-R1 论文 https://arxiv.org/abs/2510.26287 。


### RepoQA 官方评分协议核对

- RepoQA Search Needle Function 的官方题集以自然语言描述要求从代码上下文找目标函数。官方以生成函数和 10 个候选针函数逐一计算 BLEU method 4 相似度，单题需目标函数最相似且相似度达到默认 0.8。0.8 是单题源码相似度门槛，不是整套题 80% 通过率。默认代码上下文是 16,384 token。官方 CLI 文档写 DeepSeekCoder tokenizer，而当前 `make_code_context` 代码加载 CodeLlama tokenizer，复现时应锁定代码版本和实际 tokenizer。
- 2026-12-13 用 CUDA 20,480 context、17,000 输入预算做一次合成输入探针。实际 prompt 16,959 token，29/29 层卸载到 GPU，生成约 12.42 token/s，首 Token 13.15 秒，整卡显存峰值 7,497 MiB，系统可用内存最低 337 MiB。单次合成输入跑通，不足以证明真实 RepoQA 题目下能稳定评测。原始采样在本机忽略目录 `artifacts/phase0/repoqa-16k-context-probe-20261213/`。
- 本项目 RepoQA Python 检索 Recall@K/MRR 是定位证据的诊断指标，不能与官方 BLEU 通过率或论文模型分数直接比较。下一阶段需调用官方评分器，控制同一 Qwen 模型和输入预算，对照直接长上下文与项目 RAG。
- 主来源 https://evalplus.github.io/repoqa.html ，论文 https://openreview.net/forum?id=hK9YSrFuGf 。CoReQA 的数据与评分器可复现性尚待核实，暂不作为确定的首个端到端验收集。

## 2026-12-13 推理优化与 vLLM 可行性

- 当前硬件为 RTX 4060 Laptop 8,188 MiB、Windows 10、16 GiB 系统内存。已有 llama.cpp b12644 CUDA 与 Qwen2.5-Coder-7B-Instruct Q4_K_M。
- 本机 WSL2 Ubuntu 24.04.5 可见 RTX 4060，但 Ubuntu Python 环境尚未安装 pip，vLLM 未安装。按 vLLM 当前官方安装说明，Windows 用户需使用 WSL。官方 GGUF 支持页面将其标注为高度实验性并要求额外 GGUF 插件。
- 用原 GGUF 直接测试 vLLM 不能当作主流 HF 模型部署的代表结果。换成 HF 量化权重会同时改变推理框架和模型量化制品。应在后续独立工作包中准备 vLLM 常规模型制品并明确对照限制，不把本小时的 llama.cpp KV cache 实验与框架对比混淆。
- 一小时内先在同一 llama.cpp CUDA 构建与固定输入上比较 F16/Q8_0 KV cache 和 Flash Attention。使用 6,000 token 合成输入、8K context、单并发、3 次重复；合成负载只验证容量和延迟，不能替代 RepoQA 质量测试。
- 来源：vLLM GPU 安装 https://docs.vllm.ai/en/latest/getting_started/installation/gpu/；vLLM GGUF 支持 https://docs.vllm.ai/en/latest/features/quantization/gguf/。

后续实测已在 WSL 装好 vLLM 与 7B AWQ。FP16 KV 256 MiB 适合本次短测。整卡峰值约 7.6 GiB 以下，首次读入慢于 llama.cpp。相同证据先于问题可复用缓存。详见 [推理优化](docs/inference-optimization.md)。

2026-12-13 实测输出投影 INT4 贡献主要解码收益，词表按需展开进一步降低显存，整卡峰值 6142–6210 MiB。两端均复现 CUDA 错误，vLLM 单次完成全部并发档不足以证明重启稳定性。详见 [低显存实验](docs/inference-optimization.md#最终验收)。

2026-12-13 同步诊断将非法指令定位到 CUDA Graph 回放，具体内核未知。关闭回放连续三次短测完成，八路吞吐约下降 7.4%。冷首字 350/1088 ms，仍需优化。

2026-12-13 预填充改用动态 INT8 和 1792 批次后，三轮冷首字 206/513 ms。图回放第三轮再次中断，最终采用 eager。整卡峰值 6989 MiB，热首字 62 ms，量化误差需继续评估。

2026-12-14 扩大候选池增加召回但未增加通过数。两轮选择净增 1 题，最后 7 题漏检、2 题误选。40 题均参与方案选择，无法据此推断独立集准确率。 [抽样结果与复跑](docs/repoqa-generation.md#函数定位复核)
