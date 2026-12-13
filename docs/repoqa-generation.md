# RepoQA Python 端到端评测

## 目的与口径

比较同一 Qwen2.5-Coder-7B-Instruct Q4_K_M、同一提示模板、温度 0 和 1024 输出 Token 上限下的两种输入。直接组使用 RepoQA 官方函数构造器，从固定仓库源码按依赖顺序取约 16,384 个 CodeLlama tokenizer Token。RAG 组把已有向量检索 top 10 的源码片段按检索顺序放入同一代码上下文上限。两组最大代码上下文预算一致，实际输入长度由各自提供的代码决定。

官方实现固定在 `evalplus/repoqa` 提交 `ae876deb1365dbf5a15b0533723c8ed123eee586`。它的 `make_code_context` 负责官方代码窗口、needle 位置及模板构造。官方 `needle_evaluator`、`sanitize_output` 和 `compute_function_similarity` 负责评分。官方评分对每个仓库的 10 个目标函数计算 BLEU method 4，目标函数必须是相似度最高者且分数不低于 0.8。

本地使用模型原生 chat template，经 llama.cpp OpenAI 兼容接口生成。评测默认在 `\n```` 停止，避免模型闭合代码块后继续输出。若服务移除了停止标记，评测会在调用官方解析器前补回闭合围栏，模型生成的代码正文保持原样。逐题结果保留生成文本、停止原因和围栏修复标志。自然停止模式可用 `--no-stop-at-code-fence` 诊断，本机 b12644 CUDA 在该模式的长输入生成时发生非法内存访问，未用于正式配对分数。

## 本机运行

安装 RepoQA 评分和 tokenizer 依赖。需先准备本文件记录的官方源码固定提交，以及已哈希校验的 RepoQA 发布包、检索报告、模型和 b12644 CUDA 服务。

```powershell
.\.venv311\Scripts\python.exe -m pip install -r requirements-repoqa.txt
```

生成 100 道 Python 题的官方上下文和 RAG 上下文。

```powershell
.\.venv311\Scripts\python.exe -m scripts.evaluate_repoqa_generation `
  --mode prepare `
  --repoqa-source artifacts/repoqa-official-reference
```

用最长的 3 个真实 RepoQA 代码上下文各重复 3 次测稳定性。

```powershell
.\.venv311\Scripts\python.exe -m scripts.evaluate_repoqa_generation `
  --mode evaluate `
  --repoqa-source artifacts/repoqa-official-reference `
  --stability-repeats 3 `
  --stability-only
```

正式配对复验跳过已用于开发的 Black 和 Marshmallow 两个仓库，只跑首次冻结的 80 道留出题。

```powershell
.\.venv311\Scripts\python.exe -m scripts.evaluate_repoqa_generation `
  --mode evaluate `
  --repoqa-source artifacts/repoqa-official-reference `
  --heldout-only
```

逐题输出、资源采样、服务日志和汇总 JSON 写入本机忽略目录 `artifacts/phase2/`。首次运行使用新的输出文件名，续跑可沿用原结果文件，评测器会跳过已有成功题目与组别。默认推理参数为 20,480 context、CUDA0、单并发、batch 256、ubatch 128。长测期间机器系统可用内存接近耗尽。

## 2026-12-13 留出题结果

使用固定 RepoQA 2024-06-23 发布包，数据 SHA-256 为 `c050a2ad90a7df89d9dc1f1c3b3b20683edd20a56293b35fcaae43dec115d681`。8 个留出仓库共 80 题，每题直接组和 RAG 组各运行一次，全部请求完成。

| 评测组 | 官方通过 | 通过率 | 平均官方分数 | 实际 Qwen 输入 Token 中位数 |
|---|---:|---:|---:|---:|
| 直接读取官方长代码上下文 | 64/80 | 80.00% | 0.830 | 12,376 |
| 项目向量 RAG top 10 | 55/80 | 68.75% | 0.753 | 4,052.5 |

逐题配对中，两组都通过 48 题。只有 RAG 通过的题 7 道，只有直接组通过的题 16 道，两组都未通过的题 9 道。RAG top 10 中有 67/80 题包含目标函数证据，其中 55 题通过官方评分，另有 12 题虽检索到目标仍未通过。另有 13 题检索候选未包含目标函数。

这组结果表明当前向量 RAG 在 RepoQA 函数定位与复述任务上没有超过直接长上下文。它不单独代表跨文件问答、代码修改或日常产品使用效果。

运行约 34 分 38 秒。RTX 4060 全卡显存采样峰值 7,710 MiB，系统可用内存最低采样值 31 MiB。160 个请求均完成，但内存余量极低，本轮只证明该负载完整跑完一次。

首次不设置代码围栏停止标记时，服务在第 5 道题附近发生 CUDA `illegal memory access`。正式全量对照使用相同的模型配置和闭合代码围栏停止标记完成全部 160 个请求。降低 context 和 batch 的另一组试验也发生 CUDA 错误，因此正式长测沿用本机此前已验证的 20,480/256/128 参数。

逐题结果、输入构造元数据、资源样本、服务日志和首次失败诊断均在本机忽略目录 `artifacts/phase2/`，不在 Git 中。

## 后续工作

当前以推理底层优化为主，使用少量固定开发样例。仅在用户重新明确要求时复跑 80 题。可用 `--conditions direct` 或 `--conditions rag` 单测一组。已有结果续跑时必须有匹配的 `.config.json`，旧报告缺失配置时使用新的结果路径。
