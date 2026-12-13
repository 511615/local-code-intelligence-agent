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

本机已在 WSL2 Ubuntu 24.04.5 安装 vLLM，使用同一基础模型的 AWQ 权重。详见下方服务栈对照。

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

### vLLM 服务栈对照（2026-12-13）

本机 WSL2 Python 3.12、vLLM 0.11.2、PyTorch 2.9.0、Transformers 4.57.6。ModelScope `Qwen/Qwen2.5-Coder-7B-Instruct-AWQ` 下载文件按仓库清单逐一核验 SHA-256。两个 safetensors 分片对应 `ea9e445f06bb3f74ba7e3c69f54540645772520e`。AWQ Marlin 权重加载占约 5.20 GiB。FP16 KV 固定 256 MiB，日志可用 4672 token，由所有序列共享。单请求上限 4096。

Windows 客户端通过 `/v1/completions` 流式请求，两套服务分开运行。预热一次，每档三轮，短输入 493 token，固定输出 64 token，温度 0。总吞吐用所有输出除以各轮墙钟时间之和。首字计到首个非空文本，解码估算为 63 除以首字到流结束的秒数。表中延迟用中位数。各行是单次分时实验，存在机器负载波动。

| 服务 | 单路解码 token/s | 1 / 2 / 4 路总吞吐 token/s | 短输入首字 ms | 1693 token 首字 ms | 整卡峰值 MiB | 主存最低可用 MiB |
|---|---:|---:|---:|---:|---:|---:|
| llama.cpp 四槽 512/512 | 42.91 | 36.90 / 62.21 / 92.52 | 259 | 853 | 6457 | 2955 |
| vLLM eager 512 | 40.09 | 33.24 / 54.06 / 77.75 | 348 | 1170 | 7655 | 454 |
| vLLM 解码图 512 | 42.01 | 34.61 / 59.96 / 95.40 | 338 | 1011 | 7581 | 904 |
| vLLM 解码图、异步调度 1024，四槽 | 43.47 | 35.70 / 62.11 / 96.00 | 338 | 1026 | 7634 | 633 |
| vLLM 解码图、异步调度 1024，八槽 | 41.83 | 34.47 / 58.89 / 91.99 | 341 | 1051 | 7606 | 675 |

四槽 vLLM 调优前后吞吐增加 23.5%。解码图仅捕获 1、2、4 路，八槽另捕获 8 路。分块预填充、自动前缀缓存和 Flash Attention 开启。eager 采用默认 swap，后续为 0。异步调度与批次同时变化，无法拆分各自贡献。首次读入和显存仍由 llama.cpp 占优。

八路同时请求各完成 24 次。vLLM 吞吐 127.64 token/s，P50/P95 为 3.97/4.02 秒。llama.cpp 改用八槽和 `--kv-unified`，单独运行八路一档为 125.98 token/s，P50 为 3.96 秒。约 1.3% 差距不足以认定领先。llama.cpp 四槽首次和八槽混合流程均在四路阶段出现 CUDA illegal memory access，四槽重跑完成，八槽单测成功。两边预热历史不同。上轮 96.68 使用原生接口，单独列示。产品仍串行处理问答。

共享 1689 token 前缀负载仅改变尾部函数名。八槽 vLLM 三次首字为 1040、41、62 ms，四槽 llama.cpp 为 849、459、48 ms。项目 vLLM 入口把证据放在问题前，直接调用 `/tokenize` 生成带聊天模板的 token，按原预算送入生成接口。以 `scripts/phase0_smoke.py` 前 4300 字符作为证据，依次询问 GPU 查询程序、采样间隔、重复首问，八槽首字为 1118、115、74 ms。均正确引用 E1，答案依次为 nvidia-smi、0.2 秒、nvidia-smi。首字从生成请求发出起算。抽查仅含两道独立问题。

FP8 KV 可容纳 9360 token。FlashInfer 缺 Linux nvcc，Triton 动态缩放触发 q_scale 断言。Triton 固定缩放跑通 5971 token 和八路短测，但上述三次抽查均缺有效引用，淘汰。FP16 352 MiB、6144 上下文和 512 批次的组合在双路触发 CUDA illegal instruction，淘汰。原始记录在 `artifacts/inference-optimization/` 和 WSL `~/lcia-runtime/`。

### 复跑与接入

WSL 目录 `~/lcia-runtime` 下使用 `uv venv --python 3.12 env` 和 `uv pip install --python env/bin/python vllm==0.11.2`，模型放在 `coder7b/`。本机已完成安装。项目根目录用 PowerShell 启动八槽服务。

```powershell
Get-Content -Raw scripts/serve_vllm.sh | wsl -e bash -lc 'tr -d "\r" > ~/lcia-runtime/serve.sh && exec bash ~/lcia-runtime/serve.sh'
```

另开终端运行 `./.venv311/Scripts/python.exe scripts/bench_serving.py 18542 vllm.json --eight`，输出路径需为新文件。四槽复跑时把启动脚本的 `--max-num-seqs` 改为 4，捕获列表改为 `[1,2,4]`，压测省略 `--eight`。对照用上文 llama.cpp 四槽启动命令追加 `--alias coder --port 18541`，压测端口改成 18541。切换服务前先停止前一套。

在本地 TOML 的 `[inference]` 下设置 `engine = "vllm"`、`base_url = "http://127.0.0.1:18542"`、`parallel = 1`、`context_tokens = 4096`、`max_input_tokens = 3072`、`max_output_tokens = 512`。未指定引擎时使用 llama.cpp。多步任务保存引擎选择，恢复时需启动对应服务。

## 后续待办

- 使用 Black 和 Marshmallow 少量开发题诊断 RAG 未召回和证据预算问题。
- 复核更长时间的混合请求稳定性及首次读入延迟。
- 视 KV cache 与服务对照结果，扩展并发和更长上下文的稳定性矩阵。

## 参考

- [vLLM GPU 安装与 Windows/WSL 要求](https://docs.vllm.ai/en/latest/getting_started/installation/gpu/)
- [vLLM GGUF 支持说明](https://docs.vllm.ai/en/latest/features/quantization/gguf/)

## 2026-12-13 vLLM 低显存实验档

目标是同一配置下超过上表 llama.cpp 的全部指标。吞吐和整卡峰值达到目标，冷首字、主存余量和重启稳定性仍待解决。该阶段使用 llama.cpp 作为默认引擎。

### 改动和代价

- 采用原 7B AWQ 主干。`quantize_vllm_head.py` 将独立输出层按 128 个输入特征分组，使用非对称 4 位舍入和 AWQ GEMM 通道排列。输出层没有经过激活校准。模型加载占用从 5.2039 降至 4.4521 GiB，单路解码 52.52 token/s，八路吞吐 142.15 token/s。每次生成读取的输出层权重更少。
- vLLM 0.11.2 的 Marlin 检查要求词表投影提供线性层尺寸。自定义单卡 Worker 仅在加载过程中补齐尺寸属性，并替换 Qwen2 输入词表。按行 INT8 版本加载占用 3.9453 GiB，八路吞吐 142.25。最终版每 32 个数共享一个 FP16 缩放系数，两个 4 位值装入一字节，只展开请求用到的词表行，加载占用 3.7221 GiB，较原版降低 28.5%。额外量化带来精度风险。
- 加载后对本模型分片调用 `POSIX_FADV_DONTNEED`，让 WSL 有机会归还文件缓存。手动验证时 Linux 缓存从 5483 降至 994 MiB。Windows 回收时间波动，重新加载可能更慢。
- KV 仍为 FP16、256 MiB，共享 4672 token，单请求上限 4096。8 路短请求和 8 路满上下文的容量要求不同。产品问答仍串行。

### 最终验收

每次重启清空前缀状态，执行同一份 `bench_serving.py --eight`，预热后共 51 个计时请求。下表按启动顺序列出。吞吐单位 token/s，首字单位 ms，资源单位 MiB。资源采样覆盖预热和请求期，整卡包含桌面占用，加载瞬时峰值未计入。

| 运行 | 单路解码 | 1 / 2 / 4 / 8 路总吞吐 | 493 / 1693 首字 | 峰值显存 | 最低可用主存 |
|---|---:|---|---|---:|---:|
| 历史 llama.cpp 四槽及独立八路 | 42.91 | 36.90 / 62.21 / 92.52 / 125.98 | 259 / 853 | 6457（四槽） | 2955（四槽） |
| compact | 52.46 | 42.25 / 70.03 / 105.79 / 142.18 | 320 / 1012 | 6210 | 3513 |
| compact2 | 失败 | 预热后单路阶段 CUDA illegal instruction | — | — | — |
| compact3 | 51.54 | 41.07 / 65.95 / 105.93 / 141.95 | 337 / 1017 | 6142 | 1353 |

两次完整运行的端到端 P50/P95（秒）如下。每个并发档三轮，小样本尾延迟仅供排查。

| 运行 | 单路 | 双路 | 四路 | 八路 | 长输入 | 共享前缀首字中位数 |
|---|---|---|---|---|---|---|
| compact | 1.521/1.528 | 1.810/1.832 | 2.399/2.423 | 3.569/3.604 | 2.238/2.242 | 56 ms |
| compact3 | 1.554/1.576 | 1.858/2.121 | 2.395/2.430 | 3.578/3.608 | 2.243/2.248 | 48 ms |

同日追加 llama.cpp 八槽 `--kv-unified` 对照，8192 上下文，单路吞吐 34.41、36.41，双路 61.98、62.94，两次在四路遇到 CUDA 错误。原始数据在本机 `artifacts/inference-optimization/` 的 `control2.json`、`control3.json` 和 `compact*.json`，WSL `~/lcia-runtime/compact*.log` 保存服务日志。两端量化、上下文容量和操作系统不同，跨引擎结果仅代表这台机器的配置组合。

固定源码检查使用 4300 字符、3072 输入预算、128 输出预算，10 次含一次重复。原版 vLLM、INT8 词表和首次 INT4 词表均有 8 次给出符合预期的答案和引用。GPU 查询超时问题缺引用，填充上限问题未正常结束。重启后 INT4 有 9 次带引用，最后一题将整体输入阈值解释成填充上限，仍需人工复核。样本只覆盖一个文件，无法推断整体准确率。未运行 RepoQA 留出集。

筛选中，Triton 解包后调用 FP16 矩阵乘法，四种尺寸中两种与 Marlin 的相对误差超过 1%，长首字 1201 ms，淘汰。2048 批次配合原子累加时出现 CUDA 非法指令，单独 2048 批次长首字 1012 ms。完整 CUDA Graph 长首字 1051 ms。最终沿用 1024 批次和仅解码图。不同组合都出现过 CUDA 错误，根因待定位。

### 复跑低显存档

沿用上文 WSL 环境。第一次在项目根目录执行转换，已有 `coder7b-head4` 时跳过第一条。新目录通过符号链接复用原模型第一分片，需保留 `coder7b`。转换拒绝覆盖已有目录。

```powershell
Get-Content -Raw scripts/quantize_vllm_head.py | wsl -e bash -lc 'cd ~/lcia-runtime && tr -d "\r" > head4.py && env/bin/python head4.py'
Get-Content -Raw scripts/coder_worker.py | wsl -e bash -lc 'cd ~/lcia-runtime && tr -d "\r" > coder_worker.py'
Get-Content -Raw scripts/serve_vllm.sh | wsl -e bash -lc 'cd ~/lcia-runtime && tr -d "\r" > serve.sh && exec bash serve.sh --compact'
```

等到 `Application startup complete` 后在第二个终端执行。检查脚本逐项输出问题、答案和首字毫秒，缺引用或生成失败返回非零，答案语义需人工检查。去掉 `--compact` 可加载原版。

```powershell
./.venv311/Scripts/python.exe scripts/bench_serving.py 18542 compact-run.json --eight
./.venv311/Scripts/python.exe -m scripts.check_coder
```

补充排查中，移除异步调度后在单路阶段再次出现 CUDA 非法指令（WSL sync.log）。错误在采样结果复制时暴露，仍需定位触发错误的 GPU 内核。

## 2026-12-13 重启稳定性和冷首字复测

`CUDA_LAUNCH_BLOCKING=1` 配合 `--compact` 在首个单路档复现非法指令，栈定位至 `entry.cudagraph.replay()`。此前错误在结果复制时暴露。图内具体出错的内核仍待定位。新增 `--compact-eager` 通过 `--enforce-eager` 绕开图回放，保留 INT4 词表和输出层、Flash Attention、异步调度、1024 批次和 FP16 KV。此选项适用于本机排障和重复短测。该阶段默认使用 llama.cpp。

### 对照与代价

先筛选配置，各项各跑一轮。关闭图回放的 1024 批次短首字 371 ms，长首字 1018 ms，八路 138.91 token/s。512 批次对应 315 ms、1006 ms、129.18 token/s。保留图回放改用 Triton 注意力为 349 ms、1071 ms、138.33 token/s。保留图回放并提前加载 CUDA 模块为 334 ms、1055 ms、136.46 token/s。关闭图回放并开启同步诊断时单路解码只有 21.52 token/s，同步诊断仅用于定位。筛选数据单独保存。

固定 `--compact-eager` 1024 批次，连续独立启动三个服务进程，每次从空缓存开始，预热后运行 `--eight`，每档三轮，每条生成 64 token。下表吞吐单位 token/s，首字单位 ms，显存与主存单位 MiB。

| 启动 | 计时完成 | 单路解码 | 单 / 双 / 四 / 八路吞吐 | 短 / 长首字 | 共享首字 | 整卡峰值 | 最低可用主存 |
|---|---:|---:|---|---|---:|---:|---:|
| 1 | 51/51 | 47.83 | 38.37 / 64.98 / 99.01 / 131.54 | 350 / 1088 | 58 | 6414 | 1031 |
| 2 | 51/51 | 45.80 | 37.26 / 62.01 / 96.02 / 130.86 | 355 / 1106 | 62 | 6561 | 1383 |
| 3 | 51/51 | 47.80 | 38.64 / 65.52 / 101.70 / 137.06 | 336 / 1040 | 55 | 6391 | 1064 |

三次均完成，八路端到端 P50 为 3.70–3.88 秒，P95 为 3.73–3.95 秒。八路吞吐中位数 131.54，较历史 llama.cpp 独立八路 125.98 高 4.4%，较上一阶段 compact 成功轮次约 142 低约 7.4%。两端量化和上下文容量不同。双路第二次略低于历史基线。冷首字中位数 350/1088 ms，仍落后历史 259/853 ms。主存余量偏低，三次短测仅验证了这一负载的重复启动表现。

第三次之后执行 `python -m scripts.check_coder`，10 次中 8 次答案与引用符合预期，GPU 查询超时问题缺引用，填充上限问题输出截断。服务压测成功率与源码质量单独记录。保留 80 道留出题。

### 重启复跑

按上文准备权重和 Worker。每轮启动前停止上一服务，项目根目录执行以下命令。等待 `Application startup complete`，另开终端执行压测，输出文件依次换为 `repeat1.json`、`repeat2.json`、`repeat3.json`。本机记录位于 `artifacts/inference-optimization/`，服务日志在 WSL `~/lcia-runtime/repeat*.log`。

```powershell
Get-Content -Raw scripts/serve_vllm.sh | wsl -e bash -lc 'cd ~/lcia-runtime && tr -d "\r" > next.sh && exec bash next.sh --compact-eager'
```

```powershell
./.venv311/Scripts/python.exe scripts/bench_serving.py 18542 repeat1.json --eight
./.venv311/Scripts/python.exe scripts/summarize_serving.py repeat1.json repeat2.json repeat3.json
```

汇总工具按每次运行计算指标，再取各次中位数。工具核对轮数、并发宽度、输入输出 token 数并拒绝重复数据。进程独立性由启动日志核实。保留失败报告，避免只统计成功启动。

## 冷输入预填充优化

2026-12-13 在 RTX 4060 Laptop 上增加可选 `--compact-prefill`。本次将短、长冷首字中位数相对历史 llama.cpp 各降低至少 15% 设为工程目标。每轮预热服务后，使用首块不同的 493 和 1693 token 输入，各发三次，固定输出 64 token，从客户端发出请求计至首段非空文本。共享前缀另测。三次独立启动共 153/153 个计时请求完成。

| 轮次 | 短 / 长首字 ms | 解码 token/s | 1 / 2 / 4 / 8 路吞吐 token/s | 共享首字 ms | 整卡峰值 / 主存最低可用 MiB |
|---|---:|---:|---:|---:|---:|
| 1 | 221.90 / 532.24 | 46.22 | 40.73 / 74.30 / 125.05 / 192.43 | 62.32 | 6977 / 2292 |
| 2 | 205.85 / 506.55 | 47.91 | 42.04 / 75.78 / 129.85 / 197.75 | 66.30 | 6989 / 1462 |
| 3 | 203.46 / 513.00 | 48.62 | 42.59 / 77.10 / 132.94 / 203.76 | 47.21 | 6850 / 1270 |

两档中位数 205.85 / 513.00 ms，相比历史 259 / 853 ms 降低 20.5% / 39.9%。第一轮短输入降幅 14.3%。llama.cpp 使用 Q4_K_M，vLLM 使用同基础模型的 AWQ 和自定义量化头，比较范围为本机服务栈。相对上轮 compact-eager，解码从 47.80 到 47.91，八路从 131.54 到 197.75，热首字从 58 增至 62.32 ms，最高整卡占用增加 428 MiB。启用解码图的实验前两轮短首字 204 / 206 ms，第三轮 CUDA 非法指令中断，最终配置关闭图回放。

`PrefillWorker` 在加载时计算逐输出通道缩放。Triton 每块处理同组的八个 Marlin tile，按需把 INT4 解包、去零点、缩放、转置并转换到 INT8。二维线性层输入达到 256 行时调用逐行动态激活量化和 CUTLASS INT8 乘法，包含混合批中的解码行。小批次沿用 Marlin。批次上限调至 1792，让单条长输入可一次处理。各改动收益按组合报告。

GPU 随机矩阵转换与独立未打包参考逐项相符。首版随机矩阵相对 Marlin 的输出误差最高约 2.9%，超过之前 1% 的数值等价检查线。最终版源码抽查 10 次中 9 次回答带引用且内容符合源码（含一道重复题），GPU 超时问题返回空答案。该实验档仍需扩大质量验证。三轮短测只覆盖上述负载。

### 复跑预填充实验

按前文准备 vLLM 0.11.2 和 coder7b-head4 后，在项目根目录运行。每次重启分别用上文的 `bench_serving.py --eight` 和 `summarize_serving.py`，本机报告在 `artifacts/inference-optimization/prefill1.json` 至 `prefill3.json`。另用 `python -m scripts.check_coder` 抽查。

```powershell
foreach ($file in 'coder_worker.py','prefill_worker.py','quantize_vllm_head.py','check_prefill.py','serve_vllm.sh') {
    Get-Content -Raw "scripts/$file" | wsl -e bash -lc "cd ~/lcia-runtime && tr -d '\r' > $file"
}
wsl -e bash -lc 'cd ~/lcia-runtime && env/bin/python check_prefill.py && exec bash serve_vllm.sh --compact-prefill'
```

2026-12-14 应用示例与 RepoQA 配对脚本默认使用 vLLM。函数定位复核使用同一预填充实现，切换到单并发长上下文参数，见 [评测配置](repoqa-generation.md#函数定位复核)。
