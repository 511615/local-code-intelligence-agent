# Phase 3 本地问答与 MVP 验收

## 交付范围

用户在本机浏览器导入授权的 Python Git 工作树，查看发布状态，提问并点击引用查看快照中的源码与行号。复用 Phase 1 的快照、证据和限制，以及 Phase 2 的检索、缓存和默认向量策略。应用提供 FastAPI 和最小同源页面，保留 CLI 作为问答回归入口。运维配置沿用现有 4K、单推理并发和本地 CPU Embedding。

## 仓库授权与界面流程

启动时指定一个授权仓库，浏览器确认导入或重建。首页显示仓库名称、索引版本和当前任务状态。切换仓库时重启服务，并为该仓库指定独立的数据库。

服务端绑定回环，校验 Host、Origin 和写入型请求的会话凭据。数据目录、模型端点和索引数据库均由启动配置决定。源码、路径、问题和生成文本按文本渲染。仓库内容作为证据传入模型，问答流程只调用检索、证据读取与本机推理接口。

## 请求、预算与引用

- 索引和问答共享单任务并发限制。重建成功后发布新版本，失败时沿用 Phase 1 的回滚语义。查询开始时固定索引版本，历史引用显示对应版本及历史状态。
- 用当前 llama.cpp 模型模板渲染消息，按实际 tokenizer 计算包含特殊 Token 的输入长度。先检验问题和固定提示，再按排名加入完整证据，超预算时跳过候选。将计算预算使用的同一组 Token ID 交给推理接口。4K 档最大输入 3072，预留输出 512。
- 问答返回流式文本和最终结果。最终结果公布校验过的引用、输入输出 Token 数、删减证据数与耗时。每条引用必须来自本次实际入模的证据集合。无证据、非法引用、预算不足、服务断开或超时均有明确状态。浏览器取消时关闭上游生成请求，任务清理后释放并发名额。

## 实施与验证

维护者负责推理适配器、问答、配置、API、最小页面、测试与验收记录。按推理及问答单元、单仓库进程与浏览器闭环、质量验收推进。现有 Python 3.11 环境作为基线，锁定新增运行依赖，制品路径留在本地配置。无 SQLite 格式迁移。

局部测试覆盖预算边界、非法引用、历史引用、超时及断开。集成验证使用本机 CUDA 4K 及固定提交的 Python 仓库，验证从导入到浏览器点击源码的离线闭环，并覆盖授权范围外的导入及证据访问。按现有验收标准准备至少 20 条人工标注题，覆盖中英文、符号定位、跨文件及证据不足。分开计分答案正确率、证据支持率和引用位置可验证率。保留逐题记录与运行参数。 [MVP 验收](acceptance.md)

## 就绪检查

CUDA Toolkit 12.5 已安装，本机 CUDA 推理包及模型均在。使用 RTX 4060 启动 llama.cpp b12644，离线探针验证模板渲染、Tokenizer、Token ID 直传及流式结束帧。预检与服务端计量均为 33 输入 Token，生成 2 Token，返回 READY。现有 7 项测试及依赖检查通过。 [llama.cpp b12644 接口](https://github.com/ggml-org/llama.cpp/blob/b12644/tools/server/README.md)

## 本机启动

在项目根安装依赖并准备 [BGE 制品](phase-2.md)。默认配置使用 vLLM，按 [INT8 预填充](inference-optimization.md#冷输入预填充优化) 准备 WSL 环境、量化模型与 worker。在第一个窗口的 WSL 中运行 `bash ~/lcia-runtime/serve_vllm.sh --compact-prefill`。推理及应用均绑定本机回环。

```powershell
.venv311/Scripts/python.exe -m pip install -r requirements-qa.txt
```

复现历史 llama.cpp 对照时，在 `configs/local.toml` 中将 `[inference]` 的 `engine` 设为 `"llama.cpp"`，`base_url` 设为 `"http://127.0.0.1:8080"`，给后续应用命令追加 `--config configs/local.toml`。先生成一个随机推理密钥，将同一值设置到两个 PowerShell 窗口的 LCIA_INFERENCE_API_KEY 环境变量。第一个窗口启动模型。

```powershell
$engine = 'D:/local-code-intelligence-agent'
& "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf" --host 127.0.0.1 --port 8080 --ctx-size 4096 --parallel 1 --device CUDA0 --n-gpu-layers 99 --batch-size 256 --ubatch-size 128 --offline --api-key $env:LCIA_INFERENCE_API_KEY
```

第二个窗口启动网页并打开 http://127.0.0.1:8000。将 REPOSITORY 改为本地 Git 工作树根目录，并将数据库放在该工作树之外。

```powershell
.venv311/Scripts/python.exe -m backend.server REPOSITORY ./data/qa-index.sqlite
```

首次导入后可使用 CLI 回归，两个入口共用快照和问答逻辑。

```powershell
.venv311/Scripts/python.exe -m backend ask ./data/qa-index.sqlite 'How does this function work?'
.venv311/Scripts/python.exe -m unittest discover -s tests -v
```

逐题验收用 [问题与预期答案](phase-3-questions.tsv)。从固定提交 b8149cec77d16357d11b08f86de3b13e6fe02fa0 的 Marshmallow 源码发布档案创建快照，再执行以下命令。用返回的源码分别核对答案与依据。

```powershell
.venv311/Scripts/python.exe -m scripts.evaluate_qa ./data/qa-index.sqlite ./artifacts/phase3/quality.json
```

## 本机验收结果

使用固定版本 Marshmallow 的 GitHub 源码归档。Git 抓取失败后，解压归档并初始化本地 Git 索引来走同一导入入口。归档 SHA-256 为 `2cfa7537c1554ebdab8ca55c56478d54983da098fe5b175c48e0528221ba56e7`。评测脚本校验实际快照的文件清单哈希。 [固定提交](https://github.com/marshmallow-code/marshmallow/tree/b8149cec77d16357d11b08f86de3b13e6fe02fa0)

- RTX 4060 Laptop、llama.cpp b12644 CUDA 4K、Qwen2.5-Coder-7B-Instruct Q4_K_M。最终跑分使用 grounded-v4。20 题端到端耗时中位数 2.38 秒，最大输入 3041 Token，最大输出 54 Token。
- 按预期要点逐题核对，答案正确 16/20（80%）。第 04 题遗漏完整模块路径提示，第 13 题遗漏共享常量的具体用法，第 14 题异常类型错误，第 16 题注册键错误。第 17–20 题均正确拒答。问题与代码可由本项目独立复核。
- 已作答的 16 题中，14 题的实际陈述得到引用内容支持（87.5%）。第 14、16 题出错。32/32 条引用均与快照证据的版本、路径和闭区间一致。第 08 题附了多余引用，部分中文题返回英文。依据评分按回答的陈述核对，答案评分要求覆盖标注要点。
- Chromium 实测完成仓库导入、流式回答、点击源码和取消后释放任务。1440、1024、768、390 像素宽度下通过横向溢出检查。自动测试覆盖来源边界、失效引用、重建后查看历史证据、令牌预算、流中断和取消时关闭上游连接。
- 原始记录位于 `artifacts/phase3/browser-final/quality-grounded-v4.json` 与 `artifacts/phase3/browser-final/result.json`。这批题也用于调提示词，成绩代表当前验收集表现，独立留出集仍待评估。

复跑数据可从 [固定源码归档](https://codeload.github.com/marshmallow-code/marshmallow/zip/b8149cec77d16357d11b08f86de3b13e6fe02fa0) 下载并按上述 SHA-256 核验。解压后，如果目录尚未有 Git 元数据，可用 `git init` 和 `git -c core.autocrlf=false add -f -- .` 准备索引。启动应用时指定解压后的仓库根目录，在页面点击导入后再运行评测脚本。
