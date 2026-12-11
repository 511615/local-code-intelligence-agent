# Phase 2 三路检索与评测

## 检索接口

输入为 Phase 1 已发布的 SQLite 快照。每条结果包含证据 ID、版本、路径、符号、行区间及分数。用 `--version` 指定历史快照，省略时以查询开始时发布的版本为准。结果可交给 `evidence` 读取当时的源码。空查询和空快照返回空列表，BM25 无匹配时返回空列表。向量查询需要本地模型，缺失模型或哈希不符时 CLI 返回错误。

```powershell
$python = './.venv311/Scripts/python.exe'
& $python -m pip install -r requirements-retrieval.txt
$db = './data/example.sqlite'
& $python -m backend search $db 'refresh token' --strategy bm25
& $python -m backend search $db 'refresh token' --strategy vector --top-k 5
& $python -m backend search $db 'refresh token' --strategy hybrid
& $python -m backend evidence $db 'EVIDENCE_ID'
```

三路共享候选集。同一路径和闭区间的重复片段优先保留有符号名的证据，各文件中的独立位置分别保留。并列按快照证据顺序决出。BM25 使用临时 FTS5 索引，保留完整标识符和下划线、驼峰拆分词。路径、符号名和正文权重分别为 2、4、1。查询的原始字符经分词后作为词条使用。

向量使用 BGE CLS 池化、512 token 截断及 L2 归一化，候选文本由路径、符号名及源码组成。首次查询按批生成向量并在同库保存。缓存键包含快照版本、模型制品与编码规则，以及候选证据 ID 顺序。缓存写入独立于快照发布。RRF 按各路从 1 开始的完整名次累加 `1 / (rrf_k + rank)`，融合后应用 Top K。三种分数各有自己的量纲。

## 模型与复跑

将以下文件放入 `data/bge`，也可通过 `search --model-dir` 指定，或随配置中的 `project.data_dir` 使用其 `bge` 子目录。ONNX Runtime 锁定 1.20.1，本机用 CPU 验证。 [BGE 模型卡](https://huggingface.co/BAAI/bge-small-en-v1.5) · [制品来源](https://modelscope.cn/models/BAAI/bge-small-en-v1.5/files)

| 上游文件 | 本地文件 | SHA-256 |
|---|---|---|
| `onnx/model.onnx` | `model.onnx` | `828e1496d7fabb79cfa4dcd84fa38625c0d3d21da474a00f08db0f559940cf35` |
| `tokenizer.json` | `tokenizer.json` | `d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66` |

使用 RepoQA 的 [2024-06-23 数据发布](https://github.com/evalplus/repoqa_release/releases/tag/2024-06-23)。评测取发布包内的 Python 源码，不执行源码。Black 与 Marshmallow 各取全部 10 题，仓库提交由脚本强制校验。按发布包中的路径、函数名及行区间映射函数证据。每题只标一个目标函数，任意匹配片段命中即算召回。延迟为模型和索引热启动后的逐题查询耗时，包含查询编码和排序。报告保存提交、候选数、逐题结果和语料哈希。临时快照根路径影响证据 ID，复跑用语料哈希及路径、行区间对照。

```powershell
& $python -m unittest discover -s tests -v
& $python -m scripts.evaluate_retrieval ./artifacts/repoqa-range.gz ./artifacts/phase2/repoqa-rerun.json
```

评测输入 SHA-256 为 `c050a2ad90a7df89d9dc1f1c3b3b20683edd20a56293b35fcaae43dec115d681`。输出路径需要是新文件。

## 本机评测结果

Python 3.11.3、i9-13900HX CPU，Black 662 个候选，Marshmallow 421 个候选，共 20 题。逐题结果保存在本地 `artifacts/phase2/repoqa-final.json`。

| 策略 | Recall@5 | Recall@10 | MRR@10 | 热查询延迟中位数 |
|---|---:|---:|---:|---:|
| BM25 | 40% | 40% | 0.254 | 6.3 ms |
| 向量 | 50% | 60% | 0.447 | 28.8 ms |
| RRF 混合 | 45% | 50% | 0.333 | 35.5 ms |

配置默认采用向量检索，三种策略均可显式选择。这批题只覆盖英文函数定位。延迟排除模型加载、FTS5 构建及候选向量生成，单次启动 CLI 的实际耗时会更长。

## 扩大候选与重排实验

同一批 20 道英文函数定位题，按向量排名直接查看前 10、20、50 条时，分别命中 12、17、19 题。重排实验统一先取向量前 50 条，重排后只保留 10 条。两种重排都从 `1 / (10 + 向量名次)` 起算。关键词方案对 BM25 命中项叠加 `0.5 / (10 + BM25 名次)`，符号名方案叠加 `0.05 × 问题覆盖的末级符号名词比例`。以下基线和实验值来自同一轮，延迟包含查询编码和对应排序。

| 策略 | 前 5 条命中 | 前 10 条命中 | MRR@10 | 热查询耗时中位数 |
|---|---:|---:|---:|---:|
| BM25 | 8/20 | 8/20 | 0.254 | 6.6 ms |
| 向量 | 10/20 | 12/20 | 0.447 | 30.3 ms |
| RRF 混合 | 9/20 | 10/20 | 0.333 | 42.5 ms |
| 向量加关键词重排 | 11/20 | 12/20 | 0.426 | 43.5 ms |
| 向量加符号名重排 | 10/20 | 12/20 | 0.353 | 34.9 ms |

关键词重排让 Black 第 4 题进入第 3 名，同时让第 3 题掉出前 10。符号名重排命中的题目与向量基线相同，但有 4 题名次下降、3 题上升，整体首个正确结果的位置变差。产品继续以向量检索作为默认策略。这里的数字只衡量函数定位，后续用 [Phase 4 留出题](phase-4.md#42-留出评测) 测试固定模型输入预算下的回答正确率、引用支持率和延迟。

在项目根目录执行，输出路径需要是新文件。

```powershell
$python = './.venv311/Scripts/python.exe'
& $python -m scripts.evaluate_retrieval ./artifacts/repoqa-range.gz ./artifacts/phase2/repoqa-rerank-new.json --rerank
```

本机原始报告为 `artifacts/phase2/repoqa-rerank-20261211-235206.json`，候选深度诊断为 `artifacts/phase2/repoqa-diagnostic-20261211-234124.json`。
