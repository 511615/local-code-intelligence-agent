# Phase 0 本地推理基线

目标是确认 Windows 原生推理和 Python FTS5 能在目标设备稳定运行。

## 固定制品

- 已验证基线为 [llama.cpp b12644 Windows Vulkan x64](https://github.com/ggml-org/llama.cpp/releases/download/b12644/llama-b12644-bin-win-vulkan-x64.zip)，提交 `94f3af3d0`，ZIP SHA-256 为 `8ff3afebf1ee0d030c3f30450868f9177d0caf053b1aadcab1780067527c6f22`。使用 `--list-devices` 确认 RTX 4060 的设备名，本机为 `Vulkan0`。

- [llama.cpp b12644 Windows CUDA 12.4](https://github.com/ggml-org/llama.cpp/releases/tag/b12644)。主包 SHA-256 为 `b72264d4a3222828ce9c6a818e38766797948f8503742b217937bfc823929a5d`，CUDA 运行库包 SHA-256 为 `8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6`。
- [Qwen2.5-Coder-7B-Instruct GGUF](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF)，Apache-2.0，提交 `13fb94bfda8c8cf22497dc57b78f391a9acb426a`。单文件 `qwen2.5-coder-7b-instruct-q4_k_m.gguf`，SHA-256 为 `509287f78cb4d4cf6b3843734733b914b2c158e43e22a7f4bf5e963800894d3c`。

## 获取和校验

下载目录默认可放在 D 盘，也可选择其他本地目录。下面以单文件模型为例。按所用后端下载并验证模型与运行库。Vulkan 可解压到独立目录。CUDA 对照使用的主包和运行库解压到同一目录。下载中断可原路径续传，校验完成后将临时文件改为正式文件名。

```powershell
$file = 'D:/local-code-intelligence-agent/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf'
$url = 'https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF/resolve/13fb94bfda8c8cf22497dc57b78f391a9acb426a/qwen2.5-coder-7b-instruct-q4_k_m.gguf'
curl.exe --fail --location --retry 2 --connect-timeout 15 --continue-at - --output "$file.part" $url
if ($LASTEXITCODE -ne 0) { throw 'Model download failed' }
if ((Get-FileHash -LiteralPath "$file.part" -Algorithm SHA256).Hash -ne '509287f78cb4d4cf6b3843734733b914b2c158e43e22a7f4bf5e963800894d3c') {
    throw 'Model SHA-256 mismatch'
}
Move-Item -LiteralPath "$file.part" -Destination $file
```

Windows 主包文件名为 `llama-b12644-bin-win-cuda-12.4-x64.zip`，运行库文件名为 `cudart-llama-bin-win-cuda-12.4-x64.zip`。下载入口和哈希见上方固定制品。b12644 是测试候选构建，是否采用以实测为准。若当前无法取得制品，可从其他已验证网络下载相同文件再导入，本机以同一 SHA-256 复核。

## 验证方法

使用本机 Anaconda Python 3.11.3 创建的 `.venv311`。探针在回环地址以离线模式启动服务，自动校准长请求输入，禁用提示缓存，并保存逐次结果、日志和系统资源采样。每个档位运行三次短请求和三次长请求，运行时串行。下方输出目录应为新目录。

```powershell
$server = 'D:/local-code-intelligence-agent/runtime/b12644-vulkan/llama-server.exe'
$model = 'D:/local-code-intelligence-agent/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf'
& ./.venv311/Scripts/python.exe scripts/phase0_smoke.py --server $server --model $model --device Vulkan0 --context 4096 --output artifacts/phase0/repro-4k
if ($LASTEXITCODE -ne 0) { throw '4K probe failed' }
& ./.venv311/Scripts/python.exe scripts/phase0_smoke.py --server $server --model $model --device Vulkan0 --context 8192 --output artifacts/phase0/repro-8k
if ($LASTEXITCODE -ne 0) { throw '8K probe failed' }
```

## 本机实测

2026-12-10，RTX 4060 Laptop 8 GB，驱动 621.40，Windows 平衡电源方案。两个档位各通过 6/6 次，服务日志均确认 29/29 层卸载到 GPU。Python 3.11.3 和 SQLite 3.41.2 的 FTS5 快测通过。

| 上下文档位 | 长请求输入 | 长请求首段延迟中位数 | 长请求生成中位数 | 整卡显存采样峰值 | 系统可用内存采样最低值 |
|---|---:|---:|---:|---:|---:|
| 4096 | 3029 tokens | 2.090 s | 41.78 tokens/s | 5718 MiB | 2973 MiB |
| 8192 | 5959 tokens | 4.109 s | 45.24 tokens/s | 5942 MiB | 2492 MiB |

首版继续使用 4K 默认配置，8K 是已验证的长上下文对照。整卡显存包含后台占用，两轮起始值分别为 1150 与 1085 MiB。生成测速来自每次 9 token 的短输出。两轮使用简单代码样例，真实仓库问答质量及长输出吞吐留给 MVP 评测。CUDA 4K 对照见下节。

原始记录位于 `artifacts/phase0/vulkan-4096-final/` 与 `artifacts/phase0/vulkan-8192-final/`，各包含 `setup.json`、`server.log`、`results.jsonl` 和 `resource_samples.json`。

## CUDA 对照

本机已下载并校验 llama.cpp b12644 的 CUDA 12.4 主包与运行库，解压至 `D:/local-code-intelligence-agent/runtime/b12644-cuda/`。使用该目录下的 `llama-server.exe`，将复现命令的设备改为 `CUDA0` 并指定新输出目录，即可复跑 4K 对照。

同一模型的 4K 对照通过 6/6 次，29/29 层卸载到 RTX 4060。长请求为 3029 tokens，首段延迟中位数 1.730 秒，生成吞吐中位数 43.34 tokens/s。整卡显存采样峰值 5639 MiB，系统可用内存采样最低值 4032 MiB。原始记录位于 `artifacts/phase0/cuda-4096/`。


## RepoQA 16K 上下文初测

为检查公开 RepoQA 默认 16,384 代码 token 档位，本机 CUDA 探针增加 20,480 context 设置，使用 17,000 token 输入预算和单次合成请求。复跑命令如下，输出路径必须是新目录。

```powershell
& ./.venv311/Scripts/python.exe scripts/phase0_smoke.py `
    --server D:/local-code-intelligence-agent/runtime/b12644-cuda/llama-server.exe `
    --model D:/local-code-intelligence-agent/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf `
    --device CUDA0 --context 20480 --input-budget 17000 --repeats 1 `
    --output artifacts/phase0/repoqa-16k-context-probe-20261213
```

2026-12-13 单次运行实际输入 16,959 token，29/29 层卸载到 GPU，首 Token 13.15 秒，生成速度 12.42 token/s，整卡显存采样峰值 7,497 MiB，系统可用内存最低 337 MiB。请求能生成正确短答案，但这是重复注释填充的合成输入。低内存余量且只有一次测量，暂不能据此认定真实 RepoQA 上下文稳定可用。原始输出在本机忽略目录 `artifacts/phase0/repoqa-16k-context-probe-20261213/`。
