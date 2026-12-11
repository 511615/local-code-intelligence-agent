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

## RAG 优化前复跑

2026-12-11 使用同一数据校验值、仓库提交及本地 BGE 制品复跑。前 10 条命中数与原结果一致。热查询耗时为本次 20 题的中位数。

| 策略 | 前 5 条命中 | 前 10 条命中 | MRR@10 | 热查询耗时 |
|---|---:|---:|---:|---:|
| BM25 | 8/20 | 8/20 | 0.254 | 7.0 ms |
| 向量 | 10/20 | 12/20 | 0.447 | 34.1 ms |
| RRF 混合 | 9/20 | 10/20 | 0.333 | 39.6 ms |

三路结果合计覆盖 13/20 道题。向量漏掉的 8 道题中，有 1 道被其他策略命中，另 7 道在三路的前 10 条结果中都缺少目标函数。下一轮先查这 7 道题的目标函数是否落在排名 11 之后，再决定测试候选规模、切片或语义匹配。跨文件问答另用 [Phase 4 留出题](phase-4.md#42-留出评测) 对照。

把候选上限临时提高到 50，沿用相同排名算法。以下数字表示目标函数在对应深度内出现的题数，共 20 题。

| 策略 | 前 10 条 | 前 20 条 | 前 50 条 |
|---|---:|---:|---:|
| BM25 | 8 | 10 | 12 |
| 向量 | 12 | 17 | 19 |
| RRF 混合 | 10 | 11 | 16 |

原先三路前 10 条均漏掉的 7 题，在扩大到前 50 条后至少有一路找到目标，其中 6 题由向量检索找到。下一轮先验证扩大候选后能否将正确证据重排进原有输入预算。此次实验仅衡量函数定位，问答正确率和延迟需要另行实测。
