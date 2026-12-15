# Local Code Intelligence Agent

[GitHub 仓库](https://github.com/511615/local-code-intelligence-agent)

[观看 46 秒操作演示](docs/Code-Agent.mp4) · 在示例订单仓库中定位运费边界条件，手动调整比较符并运行隔离测试。

面向本地 Python Git 仓库的只读代码理解助手。Phase 0 已完成，本机已验收 4K 和 8K Vulkan GPU 推理。本机也通过 4K CUDA 对照。仓库快照、源码证据与四种检索策略可通过 CLI 使用。本地流式问答和源码跳转可通过浏览器使用。重新运行 `index` 后可用 `calls` 查询当前快照中的 Python 直接调用及调用者，也可用 `trace` 按限定深度查看已解析的调用链和对应源码证据。复用同一个索引数据库时，后续 `index` 会复用未变化文件的解析结果，向量检索会复用已计算过的相同片段向量。

默认推理服务为本地 vLLM。按描述找 Python 函数时，使用 `python -m backend search INDEX.sqlite "描述" --locate`，可直接取得快照中的源码、路径、行号和证据 ID。常规问答使用 `ask`。详见 [本机启动](docs/phase-3.md#本机启动) 和 [函数定位评测](docs/repoqa-generation.md#函数定位复核)。

| 文件 | 用途 |
|---|---|
| [本机可行性分析](findings.md) | 硬件、开发环境、技术取舍及证据 |
| [开发计划](task_plan.md) | PRD 追踪、阶段、依赖、交付与验收 |
| [Phase 0 验证手册](docs/phase-0.md) | Windows 推理验证矩阵与通过条件 |
| [Phase 1 索引与证据](docs/phase-1.md) | 工作树快照、CLI 命令与验证 |
| [Phase 2 检索与评测](docs/phase-2.md) | BM25、向量、RRF 混合检索及 RepoQA 复跑 |
| [RAG 公开基准目标](docs/benchmark-goal.md) | RepoQA Python 检索留出评测与 CoReQA 同模型配对目标 |
| [Phase 3 本地问答与验收](docs/phase-3.md) | 启动命令、源码引用及 20 题验收 |
| [Phase 4 调用关系与只读分析](docs/phase-4.md) | 调用查询命令、历史快照兼容与 A3/A4 评测规格 |
| [Phase 4.3 增量索引与向量复用](docs/phase-4.3.md) | 缓存规则、兼容边界和本机验收 |
| [Phase 4.5 可恢复的调用链解释](docs/phase-4.5.md) | `analyze` 命令、任务恢复规则和验收 |
| [Phase 4.6 网页问答历史](docs/phase-4.6.md) | 按需保存、历史引用和删除 |
| [Phase 5.0 修改预览](docs/phase-5.0.md) | 命令行差异预览和测试环境核查 |
| [开发流程](docs/development-workflow.md) | 任务契约、分支、测试、发布 |
| [MVP 验收与评测](docs/acceptance.md) | 样本协议、量化标准、用户验收 |
| [配置](configs/mvp.example.toml) · [配置约定](configs/README.md) | Windows 4K 候选参数与配置加载契约 |
| [AGENTS.md](AGENTS.md) · [进度](progress.md) | 项目协作规则与单一进度记录 |
| [PRD 原稿](docs/source/01-PRD.md) · [TDD 原稿](docs/source/02-TDD.md) | 需求与设计来源 |

调用链示例为 `python -m backend trace ./data/index.sqlite --path src/pkg/service.py --symbol handle --depth 3 --limit 100`。深度默认 2，最多 8 层；输出最多 500 条调用边。完整参数与证据字段见 [Phase 4](docs/phase-4.md#44-有界调用链)。

启动本地模型服务后，使用 `python -m backend analyze ./data/index.sqlite ./data/tasks/example.sqlite --path src/pkg/service.py --symbol handle --question "它调用了什么？"`。中断后执行 `python -m backend analyze ./data/index.sqlite ./data/tasks/example.sqlite --resume`，继续使用最初记录的快照。

启动网页时添加 `--history-db ./data/history.sqlite` 可在本机保存并回看已完成问答。历史引用使用原快照。

网页工作台左侧显示仓库和快照，中间输入问题，按 Ctrl + Enter 提交。右侧按检索顺序列出候选函数、文件和行号。E1、E2 等编号表示已送入模型的片段，绿色标出最终引用。首字时间从模型生成请求发出时计算，总耗时包含检索和提示词组装。历史记录只保留最终引用和问答指标。

`GET /api/status` 的 `runtime` 显示检索策略、候选上限、引擎和输入预算。网页调用 `POST /api/ask?stages=true` 订阅额外的 `stage` 事件，`retrieved` 返回候选位置，`context` 按候选顺序返回证据标签，跳过的片段对应 `null`。省略参数时沿用原有事件格式。

启用 `features.allow_test_execution` 并准备好测试镜像后，可从当前快照的 Python 引用进入隔离测试。编辑替换内容、检查差异和资源限制，批准后在 Git HEAD 的临时副本中运行。快照与 HEAD 内容不一致时需核对原文。

下一工作包见开发计划，实际结果见进度记录。索引与检索使用配置模板。检索依赖锁见 requirements-retrieval.txt。

### 隔离测试预览

Phase 5.1 的命令行入口只接受 Git HEAD 上的单个 Python 文件精确替换。它先打印基线、差异、固定测试命令和资源限制。交互式确认后，从 Git 对象创建一次性 WSL 副本，在本机固定的 rootless Podman 镜像中运行 `unittest`，测试结束后清理副本。运行前需先构建本机测试镜像。

```powershell
./scripts/phase5_build_image.ps1
./.venv311/Scripts/python.exe -m backend test-run ./example-repo src/example.py --old 'return 1' --new 'return 2'
```

命令不会写回用户工作区，也不接受任意 shell 命令。测试容器关闭网络，副本以只读方式挂载，并限制输出、时长、CPU、内存、进程数和临时磁盘。

网页也可预览并批准同一套隔离测试。在本地配置的 `[features]` 中设 `allow_test_execution = true`，用该配置重启网页。填写文件路径和新旧文本，核对差异与命令后点击“批准并运行”。结果会显示在当前页面。 [网页操作与验收](docs/phase-5.2.md)

如需试用调用关系辅助问答，在本地配置启用 `features.call_evidence`，并在提问时指定限定符号。CLI 和网页共用此配置。运行与评测指引见 [Phase 4.2](docs/phase-4.md#42-留出评测)。

### 历史问答追问

启用 `--history-db` 后，打开当前快照的历史记录并点击“基于此问答追问”。输入框旁会显示所选问题，提交前可以取消。服务从同一快照核对历史引用并补充检索，摘要只包含原问题摘录、回答状态和已验证符号位置。回答下方会显示摘要是否使用或缩减。旧快照记录仍可回看。验收与复跑方法见 [Phase 4.7](docs/phase-4.7.md)。
