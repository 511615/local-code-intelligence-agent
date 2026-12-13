# 本地推理优化

## 目标

围绕 RTX 4060 Laptop 8 GB 显存和 16 GB 系统内存，做一套能复跑、能量化、能在面试中解释的本地推理服务优化。比较速度、延迟、资源占用、稳定性和代码问答质量，不用单一 tokens/s 代替服务能力。

RAG 检索和上下文策略优化暂缓。RepoQA 的 80 道留出题继续冻结，不用于调参。推理底层优化是当前主任务，包括 GPU 利用、KV cache、注意力实现、权重量化、批处理、服务调度和框架适配。性能实验使用 `llama-bench` 和少量固定请求，避免反复跑完整问答集。

## 当前基线

- 硬件：NVIDIA GeForce RTX 4060 Laptop GPU，显存 8,188 MiB；系统内存约 16 GiB。
- 系统：Windows，NVIDIA 驱动 621.40，项目使用 Python 3.11。
- 当前服务：llama.cpp b12644 CUDA，Qwen2.5-Coder-7B-Instruct Q4_K_M GGUF。
- 已有 4K CUDA 基线：完整卸载 29/29 层；长请求输入 3,029 tokens，首段延迟中位数 1.730 秒，生成速度中位数 43.34 tokens/s，整卡显存峰值 5,639 MiB，可用系统内存最低 4,032 MiB。
- 已有真实 RepoQA 长上下文配对运行：20,480 context、16K 级输入；160 个请求完成，显存峰值采样 7,710 MiB，系统可用内存最低 31 MiB。该负载资源余量不足以视为稳定服务档位。
- 质量基线：RepoQA 留出集直接上下文 64/80，当前 RAG 55/80。该结果用于最终回归检查，不能在这 80 题上选择参数。

## 实施步骤

### 1. 固定性能基线与测量方法

复用 `scripts/phase0_smoke.py` 和现有真实长上下文评测入口。补充或记录每次运行的引擎版本、模型哈希、KV cache 类型、Flash Attention、上下文长度、批大小、并发数、输入输出 token 数、首 token 延迟、生成速度、端到端延迟、显存峰值、系统可用内存最低值、错误与超时。

4K 与 8K 做可重复服务档位。16K 真实代码上下文只作为压力档，必须多次重复并监控内存，不能只凭一次成功认定稳定。

### 2. 调优 llama.cpp CUDA

先固定模型、输入、输出上限和单并发，每次只变更一项：

1. 对比 K/V cache 的 F16 与 Q8_0，必要时再测 Q4_0。
2. 对比 Flash Attention 开关及当前版本支持的 GPU offload、batch/ubatch 配置。
3. 对比 4K、8K 和真实长上下文的延迟、吞吐、显存、主存、失败率及输出质量。
4. 选出稳定性和质量合格、综合收益最好的配置。只在确有收益时替换默认参数。

KV cache 量化的收益和质量损失都必须实测。不同 cache 精度的结果不能与模型权重量化混为一谈。

### 3. 评估主流推理框架

以 vLLM 作为主流框架候选，与当前 llama.cpp 服务对照。先确认本机的 Linux/WSL2、CUDA、驱动、显存和依赖条件，再决定是否安装及运行。

本机已有 WSL2 Ubuntu 24.04.5 和 GPU 透传，但尚未安装 vLLM。vLLM 官方要求 Linux 环境，Windows 需通过 WSL 使用。当前官方文档将 GGUF 支持标为高度实验性并说明需要额外插件。用现有 GGUF 做出来的结果只能作为实验，不可代表常规 vLLM 服务部署。正式比较应优先为同一基础模型准备 vLLM 常用的 Hugging Face 权重量化制品。

对照时固定基础模型、提示、tokenizer、输入输出长度、采样参数与请求负载。当前 llama.cpp GGUF Q4_K_M 与 vLLM 的 Hugging Face 量化制品并非同一权重文件。若无法在两边使用等价权重量化，应把结果标记为“服务栈对照”，清楚列出模型文件及量化差异，不能宣称差值只来自推理框架。

仅在模型能稳定加载并完成同口径请求后，比较首 token 延迟、生成速度、端到端延迟、吞吐、P50/P95、显存、主存、失败率与并发承载。若 vLLM 在 8 GB 下无法提供稳定有效对照，则保留为已记录的硬件边界，不为追求框架名头替换可用服务。

### 4. 并发、稳定性和小样本质量检查

在选出的服务配置上逐步测试并发 1、2、4，记录总吞吐、P50/P95 延迟、OOM、超时和错误率，直到遇到不稳定边界。只把连续重复测试通过的最大并发数报告为稳定承载量。

质量检查只用少量固定开发样例。80 道留出题已完成 Q8_0 质量回归，仅在用户重新明确要求时复跑。

## 验收标准

- 提供可复制的基线和优化后启动命令，列明模型、引擎、构建版本及参数。
- 每个结论都有至少三次重复的性能请求和资源记录；不稳定的长上下文或并发档明确标为失败边界。
- 同一负载下报告首 token 延迟、生成速度、端到端延迟、峰值显存、最低可用内存和成功率。
- 并发结果报告 P50/P95 与总吞吐，且不把短输出单请求速度包装为服务并发能力。
- 少量固定样例的 RepoQA 官方评分用于快速质量抽查。全量 80 题已完成一次，不作为常规优化循环。
- 代码、文档和测试通过项目门禁后提交并推送 GitHub。

## 当前执行切片

首轮 llama.cpp CUDA 配置对照已完成。下面的数据用于判断 Q8_0 值不值得保留为可选的低显存档位，尚未据此切换产品默认设置。后续底层性能调参不再运行 80 题全量集。

### 8K 合成输入性能对照

同一 8,192 context、约 5,959 输入 token、9 输出 token、Qwen2.5-Coder-7B-Instruct Q4_K_M、CUDA b12644、batch/ubatch 256/128、单并发。每个组合运行三次。资源采样包含整卡和系统其他进程，单轮系统内存受后台波动影响。

| K/V cache | Flash Attention | 首 token 中位数 | 请求总时长中位数 | 解码速度中位数 | 整卡显存采样峰值 | 系统可用内存采样最低 |
|---|---|---:|---:|---:|---:|---:|
| F16 | auto | 3.811 s | 4.081 s | 44.3 token/s | 6,556 MiB | 301 MiB |
| Q8_0 | auto | 3.717 s | 3.947 s | 41.5 token/s | 6,417 MiB | 713 MiB |
| F16 | on | 3.704 s | 3.906 s | 44.8 token/s | 6,684 MiB | 1,683 MiB |
| Q8_0 | on | 3.678 s | 3.888 s | 42.3 token/s | 6,396 MiB | 3,057 MiB |

4 个配置的 6,000-token 合成请求均三次成功并给出相同答案。当前测试中 Flash Attention 对首 token 和总时长变化很小。Q8_0 将解码速度降低约 5–6%，显存采样峰值降低约 140–288 MiB。最低可用内存差异受 Windows 后台波动影响，不能归因于 cache 精度。

### 批处理与首字延迟

固定 F16 KV、Flash Attention on、batch 512。llama-bench 对每档分别测三次 1024 token 输入和三次 32 token 独立生成。平均吞吐如下，单位为 token/s。

| ubatch | 输入 | 生成 |
|---:|---:|---:|
| 128 | 1799.5 | 46.15 |
| 256 | 2051.9 | 46.40 |
| 512 | 2274.2 | 47.19 |

输入吞吐提高 26.4%。8K 服务复核同时改变 batch 和 ubatch，从 256/128 提至 512/512。三次 5959 token 合成输入均返回正确的 9 token 答案。首字中位数从 3.704 降至 3.176 秒（下降 14.3%），总时长中位数从 3.906 降至 3.367 秒。整卡峰值从 6684 升至 6936 MiB，两次启动前已有 1828 和 1986 MiB 占用。新配置最低可用主存 2283 MiB。两组分时运行，仅作为单并发候选。

```powershell
$runtime = 'D:/local-code-intelligence-agent/runtime/b12644-cuda'
$model = 'D:/local-code-intelligence-agent/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf'
& "$runtime/llama-bench.exe" -m $model -p 1024 -n 32 -b 512 -ub 128,256,512 -fa on -ngl 99 -r 3 -o jsonl
& ./.venv311/Scripts/python.exe scripts/phase0_smoke.py --server "$runtime/llama-server.exe" --model $model --device CUDA0 --context 8192 --batch-size 512 --ubatch-size 512 --flash-attn on
```

服务对照组将两个批大小分别改为 256 和 128。原始记录见 `artifacts/inference-optimization/batch-screen.jsonl` 和 `f16-on-8k-b512/`。

### 短请求并发初测

```powershell
& "$runtime/llama-server.exe" --model $model --host 127.0.0.1 --ctx-size 8192 --parallel 4 --n-gpu-layers 99 --device CUDA0 --batch-size 512 --ubatch-size 512 --cache-type-k f16 --cache-type-v f16 --flash-attn on --offline
```

同一四槽服务预热一次，按 1、2、4、4、2、1、2、1、4 路分轮同时请求 `/completion`。每次 493 token 输入、固定 64 token 输出，`cache_prompt=false`、`ignore_eos=true`、温度 0。总吞吐按各档总输出除以该档各轮墙钟时间之和计算，包含读入耗时。

| 同时请求数 | 完成 | 总吞吐 token/s | 请求 P50 秒 | 请求 P95 秒 |
|---:|---:|---:|---:|---:|
| 1 | 3/3 | 40.02 | 1.60 | 1.61 |
| 2 | 6/6 | 50.21 | 2.35 | 3.35 |
| 4 | 12/12 | 96.68 | 2.63 | 2.72 |

整轮整卡峰值 6834 MiB，最低可用主存 2293 MiB。各档样本少，最近秩 P95 等于样本最大值。4 路总吞吐为单路的 2.42 倍，每个请求等待更久。该结果只覆盖引擎短请求，产品端单并发限制和长代码容量另行验证。原始数据见 `artifacts/inference-optimization/concurrency-512.json`。

### RepoQA 质量与真实上下文压力复测

在用于开发的 Black、Marshmallow 20 题上，F16/Flash-Attention auto 得分直接上下文 16/20、RAG 11/20；Q8_0/Flash-Attention on 得分直接上下文 15/20、RAG 11/20。开发集只用于初步筛查，不能据此断定一题差异是 cache 量化造成。

随后冻结 Q8_0 + Flash Attention on，单独对 RepoQA 的 80 道留出题运行了一次官方评分器，只测直接代码上下文。得分 64/80（80.00%），平均 BLEU method 4 为 0.8301328774，与原 F16 默认配置基线 64/80、0.8301328774 完全相同。80 次请求全部完成，耗时约 21 分 7 秒，整卡显存采样峰值 7,288 MiB，系统可用内存最低 160 MiB。该结果说明质量分数未变，但本机系统内存余量仍很低。后续优化阶段不重复跑这 80 题。

原始请求、资源曲线及配置留在本机忽略目录 `artifacts/inference-optimization/`。当前可以把 Q8_0 + Flash Attention on 保留为候选低显存配置，不能宣传为显著提速或稳定解决了系统内存压力。下一步先复核 16K 长上下文资源边界，再完成并发档位测试。

### vLLM 可行性

本机已有 WSL2 Ubuntu 24.04.5 与 GPU 透传，但其 Python 环境未安装 pip，vLLM 尚未安装。vLLM 官方要求 Linux，Windows 路径需通过 WSL。当前 GGUF 支持仍属高度实验性，直接用现有 GGUF 的测试不能作为主流 HF 模型部署的代表成绩。vLLM 对照转入独立后续切片，准备 HF 量化制品并记录权重量化差异后再做。

## 后续待办

- 使用 Black 和 Marshmallow 少量开发题诊断 RAG 未召回和证据预算问题。
- 按 vLLM 可行性核查结果完成主流框架服务对照。
- 视 KV cache 与服务对照结果，扩展并发和更长上下文的稳定性矩阵。

## 参考

- [vLLM GPU 安装与 Windows/WSL 要求](https://docs.vllm.ai/en/latest/getting_started/installation/gpu/)
- [vLLM GGUF 支持说明](https://docs.vllm.ai/en/latest/features/quantization/gguf/)
