# Phase 4 调用关系与只读分析

## 首个工作包

实现 G06 的静态关系底座。用户通过 `python -m backend calls DATABASE --path pkg/service.py --symbol handle --direction outgoing` 查看指定函数的直接调用。`incoming` 查询直接调用者，`--version` 查询历史快照。结果按调用点路径、行和字节列排序，每条包含解析状态、来源与目标身份、调用范围、表达式及同版本证据 ID，可用现有 `evidence` 命令核对。查询采用仓库相对 POSIX 路径及大小写敏感的限定名，重名定义可用 `--definition-line` 消歧。省略 `--symbol` 只列出指定文件的模块作用域调用。入边查询必须指定唯一目标符号。无匹配符号或多义选择返回可操作的错误。默认返回至多 100 条，`--limit` 支持 1–500，并返回 `truncated`。

## 复跑静态调用查询

从项目目录运行。先按 [Phase 3 固定样本说明](phase-3.md#本机验收结果) 准备 Marshmallow 源码归档。复用已有数据库时，`index` 会产生含调用关系的新快照，旧证据仍可按原版本查询。

```powershell
$python = './.venv311/Scripts/python.exe'
$repo = './data/acceptance/archive/marshmallow-b8149cec77d16357d11b08f86de3b13e6fe02fa0'
$db = './data/phase4-calls.sqlite'
& $python -m backend index $repo $db
& $python -m backend calls $db --path src/marshmallow/utils.py --symbol from_timestamp_ms
& $python -m backend calls $db --path src/marshmallow/utils.py --symbol from_timestamp --direction incoming
& $python -m backend evidence $db 'EVIDENCE_ID'
```

将 `EVIDENCE_ID` 替换为 `caller`、`site` 或 `callee` 返回的 `evidence_id`。`start_col` 和 `end_col` 是 UTF-8 字节偏移，结束位置为开区间。`site.expression` 在简单名称和点号限定名时提供文本，其他表达式可按 `expression_range` 到对应证据位置查找。

## 解析范围

- 从同一批已采集的 Python 源码提取片段和调用点，按文件构建模块事实，再通过完整快照中的模块及定义索引解析。取证仅使用已收录的源码。待索引代码不会被导入或执行。
- 首批正例覆盖顶层普通函数和异步函数的同模块名称调用、顶层显式 `from … import …`（含 `as`）、显式模块导入后的限定调用，以及包内相对导入。模块名按仓库根与存在时的 `src/` 推导，包路径要求快照中有相应 `__init__.py`。当多个路径对应同名模块时标记歧义。包属性与子模块竞争时也保留歧义。
- 调用按实际求值作用域归属。模块、函数、方法和类体可留下调用点。默认参数、装饰器表达式和基类表达式归外层，lambda 和推导式中的调用记录但标记 `unresolved`。模块和类体中须检查调用发生时的绑定顺序。局部参数、赋值、条件绑定、重复定义、删除和星号导入可能遮蔽名称。函数作用域中的后置赋值同样可能遮蔽全局名称，`global` 和 `nonlocal` 声明在静态规则未涵盖时降级。解析器遇到任何可能覆盖候选的未建模绑定时必须拒绝 `resolved`，优先标记 `ambiguous` 或 `unresolved`，不得以名字相同作为唯一依据。仓库外模块、被装饰的目标及多级重导出按未解析处理。规则 `python-calls-v4` 将可见的 `globals()`、`vars()`、`locals()`、模块 `__dict__` 访问及导入 `__dict__` 视为可能暴露可变命名空间。即使后续写入经过别名，也会保守降级。直接调用 `module.__dict__.get()` 时保留解析资格。函数内的全局名称按模块初始化后的静态绑定分析，复杂运行时替换、跨作用域别名及动态分派仍有覆盖限制。
- 状态使用 `resolved`、`ambiguous` 和 `unresolved`。只有规则能证明唯一绑定时才写入 `resolved`。`ambiguous` 表示存在多个静态候选，`unresolved` 表示证据不足、运行时绑定可能变化或超出规则。后两者的目标字段均为空并提供稳定原因码。入边及后续问答扩展只使用 `resolved`。语法错误继续保留文本证据，关系构建标记仍记录该快照的解析过程已成功完成。

## 数据与版本契约

| 字段 | 含义 |
|---|---|
| `version` | 关系与证据所属的快照 |
| `caller` | 来源路径、作用域限定名、定义行和证据 ID。模块作用域的限定名与定义行为空 |
| `site` | 源码路径、1 起始的起止行、0 起始的 UTF-8 字节列区间、调用点证据 ID 与被调用表达式位置。同一行的多个调用分别保留 |
| `callee` | 唯一目标的路径、限定名、定义行与证据 ID，仅在 `resolved` 时有值 |
| `status`, `reason` | 解析状态及规则或未解析原因 |

定义身份由路径、限定名与定义行组成，跨版本查询必须带快照版本。证据只引用同版本的真实片段。跨 80 行片段的调用使用覆盖首行的证据 ID，完整调用范围另行返回。CLI 支持 `--direction incoming|outgoing`，省略 `--symbol` 时列出文件模块作用域调用。入边必须指定唯一目标符号。结果包含 `version`、`available`、`truncated` 与 `calls`。旧快照返回 `available: false`，成功构建且没有匹配调用的快照返回 `available: true` 和空列表。

- 在现有 SQLite 同库只新增调用关系表、成功构建标记及所需索引，不改变 `snapshots`、`active`、`manifest` 或 `evidence` 的列布局，以保持旧版程序的固定列数写入兼容。当前迁移仅为新增对象，不通过 `CREATE TABLE IF NOT EXISTS` 升级既有同名表。DDL 在显式发布事务前初始化，失败后允许留下空的新增对象。证据、关系、成功标记和 `active` 切换在同一显式数据事务中提交，任一写入或解析异常都回滚数据并保留上一代活动版本。缺少关系表或指定版本缺少成功标记时，查询返回 `available: false`。只有存在成功标记的版本才返回 `available: true`，即使没有匹配调用也返回空列表。读取先确定一个版本，再在同一只读事务内读取构建标记、关系和证据。关系所引用的证据使用 `(version, evidence_id)` 复合外键，避免指向其他快照。
- 首次用新程序执行 `index` 会产生新版本，版本摘要加入关系解析规则版本、索引限制及其他影响产出的配置，保留历史快照 ID。活动快照仍可通过旧程序读取证据。旧数据库可只读查询，缺少关系表或成功标记时关系结果降级为 `available: false`。旧程序可在新库中按原有固定列布局重新发布快照，新程序对该版本同样降级为不可用。重复构建同一版本应返回相同关系结果。
- 在现有文件及片段上限之外增加明确的调用点总量上限，首版计划为 100,000。超过上限返回索引错误并回滚。解析阶段逐文件释放 AST，只保留解析事实或通过现有 staging 暂存。应用仍维持当前单任务并发，关系工作包使用 Python 3.11 标准库与现有 SQLite。

## 实施顺序与归属

| 工作包 | 负责文件与复用点 | 完成条件 |
|---|---|---|
| 4.1 解析与发布 | 维护者负责新增 `backend/call_graph.py`、`tests/test_call_graph.py`，接入 `backend/snapshot.py` 与 `backend/__main__.py`，更新 `README.md` 及本页。复用 Git 文件枚举、源码采集、片段切分和证据查询 | 用 CLI 从新旧数据库查询双向关系，核对降级、历史、失败回滚与空快照 |
| 4.2 问答与评测 | 维护者负责 `backend/answer.py` 和对应测试，沿用问答预算、引用和本地模型，补充固定题集及评测入口 | CLI 与网页问答在同一版本内使用源码证据，A3/A4 完成同预算复跑 |
| 4.3 增量重建与向量复用 | 已验收 | 单文件事实按内容与规则版本复用，跨文件边按当前快照重算，重复片段的向量跨版本复用。范围和本机实测见 [Phase 4.3](phase-4.3.md)。工作流、历史状态与完整计量另按实际需求评估 |

4.2 的 A4 仅在问题中有一个可唯一解析的限定符号起点时触发，扩展同一快照中已解析边的一跳出边和入边。候选顺序固定为起点、出边邻居、入边邻居、A3 原排序结果。出边与入边分别按调用点路径、行和字节列升序排列。以证据 ID 去重并保留首次出现项，结构邻居优先占用共同的 `top_k` 候选上限，剩余位置由 A3 候选按原顺序补齐。A3 与 A4 使用相同 Token 预算、提示词、模型、运行时和混合检索配置。报告逐题保存完整候选顺序、来源及预算裁剪后的实际入模证据 ID。评测入口必须记录实际策略和配置标识，核对模型制品与运行时，不能核验的字段标记为未验证。最终留出集需与 Phase 3 已用于提示词调整的 Marshmallow 20 题分离，并冻结仓库提交、题目清单和标签哈希；提示词和策略冻结后才运行留出评测。调用边精确率以所有标注的 `resolved` 结果为分母，覆盖率以全部人工标注且存在仓库目标的调用点为分母，正确匹配目标数为两者的共同分子，`ambiguous` 和 `unresolved` 数量单列。标注集包含规则支持范围外样例。4.4 按 G06 验收有界调用链。G07、历史状态和 G13 完整计量分别定义多步任务恢复、历史查询及端到端计量验收。独立图界面和可恢复流程取决于后续产品范围。只有出现需要暂停恢复的工作流时才评估 LangGraph。

## 验证标准

- 4.1 局部快测为 `./.venv311/Scripts/python.exe -m unittest discover -s tests -p test_call_graph.py -v`。覆盖同模块、异步、直接导入、别名、相对导入、重复模块名、重复定义、调用前后绑定顺序、参数和后置赋值遮蔽、条件绑定、`global`、`nonlocal`、星号导入、类作用域与闭包边界、动态调用、同一行多个调用点、长函数、语法错误、旧库缺表与缺标记、旧版固定列布局写入、空快照、关系部分写入后失败、删除或重命名被调用文件后的历史读回。测试使用临时 Git 仓库和数据库。
- 4.1 合入前运行 `./.venv311/Scripts/python.exe -m unittest discover -s tests -v`，在固定本地 Python 仓库运行一次真实索引与 CLI 双向查询，记录调用计数、未解析比例、索引耗时及峰值进程内存。
- 4.2 先冻结人工标注调用点与跨文件题集。标注样本覆盖支持范围外的调用。精确率以全部输出 `resolved` 的标注调用点为分母，覆盖率以人工标注存在可定位仓库目标的调用点为分母，两者的分子均为正确解析到目标的调用点数。单列 `ambiguous` 和 `unresolved` 的数量。A3 与 A4 使用同一快照、混合检索、问题、模型、提示模板、候选上限和 3072/512 输入输出预算，唯一变量为是否加入结构证据。记录答案正确率、证据支持率、位置可验证率、输入输出 Token 和延迟。评测入口显式启用混合检索，核验实际启动的模型制品和运行时，并保存逐题候选、排序及最终入模的证据 ID。复用固定 Marshmallow 仓库版本，另行冻结留出题及标签哈希，Phase 3 调参题用于开发回归。冻结提示词及候选策略后运行留出集，按结果决定默认问答策略。
- 4.3 用目标删除、改名、模块冲突及配置变化验证增量结果与全量重建等价，并核对缓存重用和失败回滚。
- 4.4 用自调用、两节点环、共享下游和深度边界夹具验证链路终止、边级证据可读、稳定排序和精确截断。用旧快照、无关系快照和多定义起点验证降级与错误契约。

## 4.1 本机验收

2026-12-11 在 Windows 和 Python 3.11 下完成专项回归 8/8、全量测试 21/21。`pip check` 通过。独立评审发现 `globals().update(...)` 可重绑定导出，原索引仍标为 `resolved`。已用先失败后通过的回归用例验证修复，覆盖直接改写、映射别名、`from module import __dict__`、`vars(module)` 与 `module.__dict__`，并核对只读 `.get()` 不造成误降级，并核对正常导入仍可解析。

固定 Marshmallow 提交 `b8149cec77d16357d11b08f86de3b13e6fe02fa0` 的本地归档以文件清单 SHA-256 `e21182583d75b8696b8aa1b90f428471f31afbc7cdca0edac8ea484760d4c3a2` 核验。新建临时数据库，索引 37 个文件、2,022 条证据及 5,583 个调用点。`resolved` 32 个，其中 3 条跨文件，`ambiguous` 11 个，`unresolved` 5,540 个（99.23%）。索引约 0.46 秒，Python 进程峰值工作集约 38.1 MiB。外键和调用点证据路径及位置检查均为零异常。CLI 双向结果及证据一致，核对了 `src/marshmallow/utils.py` 第 210 行的 `from_timestamp_ms → from_timestamp` 和 `tests/test_utils.py` 第 228 行的 `test_from_iso_date → tests/base.py::assert_date_equal`。原始报告为 `artifacts/phase4/marshmallow-calls.json`。调用边精确率和目标覆盖率将在 4.2 使用独立标注计算。

## 4.2 留出评测

采用同一固定 Marshmallow 源码归档。冻结 [12 道问答题](phase-4-holdout.tsv) 和 [24 个调用点](phase-4-call-labels.json)。问答含 8 道跨文件题、2 道单文件题和 2 道证据不足题，与 Phase 3 的 20 道调参题分开。样本由维护者根据固定源码选取，包含超出解析规则的例子。`target` 为空表示没有可唯一确认的仓库内目标。样本用于本阶段对照，精确率及覆盖率只适用于本批标注。

| 冻结项 | SHA-256 |
|---|---|
| 问答题 | `1b878344c3104de202f7d06224cb55d80605c140fff73ca1d3c1c3efdf95e113` |
| 调用点 | `8f4f1e88ba25cde5eaf3ac48d20415960999c1fd5b4c2085943f8236aa17d738` |

采用 `grounded-v4`。A3 和 A4 共用混合检索及 3072/512 输入输出上限。A4 区分大小写地匹配限定符号，可使用模块名加符号或类名加方法。无法唯一匹配时直接使用 A3 的候选。用户可在 CLI 和网页的启动配置中将 `[features].call_evidence` 设为 `true` 试用。

```powershell
$python = './.venv311/Scripts/python.exe'
$engine = 'D:/local-code-intelligence-agent'
$repo = './data/acceptance/archive/marshmallow-b8149cec77d16357d11b08f86de3b13e6fe02fa0'
$db = './artifacts/phase4/holdout-index.sqlite'
& $python -m backend index $repo $db
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/call-qa-run.json --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

脚本核验题目、标签、快照文件清单、模型哈希和实际运行时版本，另起一个回环 CUDA 服务。交替两组的执行顺序并记录候选、实际入模证据、引用及耗时。使用新的报告文件名可复跑。问答正确率和引用对答案的支持度按冻结答案及返回源码逐题评分。

## 4.2 本机验收

2026-12-11 在 RTX 4060 Laptop 上完成 12 道题的 24 次对照。两组均使用 Qwen2.5-Coder-7B-Instruct Q4_K_M、llama.cpp b12644 CUDA 和 `grounded-v4`。首次向量编码完成后再计入逐题耗时。对照进程出现在 NVIDIA 计算进程列表中，服务器日志未打印完整卸载行。独立入口复验使用相同模型和推理参数，日志确认 29/29 层卸载到 GPU。

| 指标 | A3 混合检索 | A4 混合检索加调用关系 |
|---|---:|---:|
| 全部题正确，含正确拒答 | 6/12 | 7/12 |
| 跨文件题正确 | 2/8 | 3/8 |
| 引用完整支持回答中的实质陈述 | 4/10 | 6/10 |
| 跨文件题引用完整支持回答 | 2/8 | 4/8 |
| 引用位置可验证 | 15/15 | 17/17 |
| 首 Token 耗时中位数 | 1.47 秒 | 1.62 秒 |
| 端到端耗时中位数 | 3.97 秒 | 4.13 秒 |
| 输入 Token 中位数 / 最大值 | 2863.5 / 3072 | 2838.5 / 3059 |
| 输出 Token 中位数 / 最大值 | 34.5 / 80 | 35 / 80 |

正确性要求回答覆盖所问的要点，保留正确拒答。引用支持度按回答实际写出的内容计算，分母为给出实质回答的题。引用位置核验按条计数，确认片段进入了提示、属于同一快照且路径与行号一致。

| 题号 | A3 正确 / 支持 | A4 正确 / 支持 | 评分依据 |
|---|---|---|---|
| 01 | 是 / 否 | 是 / 是 | 两组都答出年月日，A4 引用包含三个字段的辅助函数。 |
| 02 | 否 / 否 | 是 / 是 | A3 错称未调用辅助函数。A4 按源码答出类型断言和四个比较字段，并引用两处。 |
| 03 | 否 / 否 | 否 / 否 | 两组都答对输入时间，却都声称辅助函数不比较微秒。A4 已引用包含微秒断言的源码。 |
| 04 | 否 / 否 | 否 / 否 | 两组都把存储键和负责处理点号的函数认错，引用显示实际调用为 `set_value(ret_d, key, value)`。 |
| 05 | 是 / 是 | 是 / 是 | 两组都答到接收的类型、无效字节触发的异常以及准确的报错文本。字段的捕获分支和消息表支持这些陈述。 |
| 06 | 否 / 否 | 否 / 否 | 两组都错判字典会通过集合检查。引用缺少排除映射的 `is_collection` 实现。 |
| 07 | 否 / 是 | 否 / 是 | 两组都答对默认值与 `None` 的区别，测试引用支持这部分。均漏答下标及属性访问的实现。 |
| 08 | 否 / 否 | 否 / 否 | 两组都给出正确的嵌套结果，但用直接拼接解释匹配键，遗漏递归和标量分支。引用只覆盖测试结果。 |
| 09 | 是 / 是 | 是 / 是 | 两组都列全四种回退异常，引用对应异常元组。 |
| 10 | 是 / 是 | 是 / 是 | 两组都答对 `ValueError`，引用覆盖检查与抛错。 |
| 11 | 是 / — | 是 / — | 两组都返回证据不足。 |
| 12 | 是 / — | 是 / — | 两组都返回证据不足。 |

24 个标注调用点中，7 个解析正确，17 个未解析，0 个歧义。对已解析结果的精确率为 7/7，对存在仓库内目标的覆盖率为 7/19。A4 有 4 道题将调用邻居放入提示，共 5 个邻居位置。其中 3 道跨文件题新增了 A3 提示中缺失的辅助函数。第 09 题的两个邻居已在 A3 提示中，A4 调整了排序。

从真实 CLI 和 FastAPI 网页入口用第 01 题复验，两个入口均回答并引用 `tests/base.py`。网页返回 32 个流式增量，引用链接取回的 ID、版本、路径和行号一致。全量测试 22/22，`pip check` 通过。原始对照为 `artifacts/phase4/call-qa-final.json`，入口报告为 `artifacts/phase4/call-qa-smoke.json`，同目录保存本机服务日志。

保留向量检索为默认，`features.call_evidence` 继续通过显式配置试用。本轮对照只比较两种混合检索设置，调用图在所选的 Marshmallow 样本中补齐了部分引用，跨文件正确答案增加 1 道。4.3 的增量重建、向量复用及本机验收见 [Phase 4.3](phase-4.3.md)。多步任务、历史状态与完整计量仍待验收。

## 4.2 默认向量检索复测

2026-12-12 使用冻结的 12 道题单独复跑默认配置，检索为向量、`top_k=10`，调用关系增强关闭，输入上限 3072 Token。沿用上节的本机 Qwen2.5-Coder-7B-Instruct Q4_K_M 与 llama.cpp b12644，并请求服务使用 CUDA0。本次日志未记录 GPU 层卸载数，GPU 实际卸载状态未验证。`--default-baseline` 保留配置文件指定的检索方式和调用关系开关，不强制切换到 A3/A4 对照的混合检索。逐题原始记录在本机 `artifacts/phase4/default-qa-rerun-20261212.json`，不会提交源代码仓库。

按冻结答案逐项核对，默认配置完整回答正确 6/12，其中包含 2/2 道证据不足题的正确拒答。其余 6 题至少漏答一项要求。其中 01、02、03、04、05、06 题的必需源码未进入前 10 条候选。07、08 题检索到的测试代码含有期望值，但没有检索到解释实现机制的源码。09、10 题答案与源码一致。位置核验覆盖全部实际返回引用，但引用可回读不等于引用足以支撑答案。

| 指标 | 默认向量配置 |
|---|---:|
| 完整正确，含正确拒答 | 6/12 |
| 完整回答且引用充分支持 | 3/10 |
| 证据不足题正确拒答 | 2/2 |
| 必需源码未进前 10 条候选 | 6/12 |
| 测试证据命中、实现证据缺失 | 2/12 |
| 引用位置可回读 | 15/15 |
| 输入 Token 中位数 | 3008 |
| 首 Token 耗时中位数 | 1.74 秒 |
| 端到端耗时中位数 | 3.25 秒 |

严格按完整答案得分时正确率为 6/12。输入 Token 中位数已接近 3072 上限。后续先分别统计“正确证据进入候选”和“正确证据最终入模”，再按结果优化证据选择。所有策略定稿后，重新冻结独立留出题再作最终验收。

### 候选深度与调用关系补证

保持同一题集、模型、输入预算及默认向量检索，分别把候选数增至 20 和 50。额外候选没有扩展提示词预算，因此排序靠后的条目大多没有进入模型输入。A3/A4 之外另测默认向量加调用关系证据，观察已有调用图能否补齐测试调用的辅助函数。

| 配置 | 完整正确 | 提示证据总数 | 候选总数 | 正确辅助源码进入提示的题号 | 输入 Token 中位数 | 端到端耗时中位数 |
|---|---:|---:|---:|---|---:|---:|
| 向量 top-k 10 | 6/12 | 95/12 | 120/12 | 无 | 3008 | 3.25 秒 |
| 向量 top-k 20 | 5/12 | 106/12 | 240/12 | 03 | 3048 | 3.30 秒 |
| 向量 top-k 50 | 5/12 | 109/12 | 600/12 | 03 | 3052 | 3.68 秒 |
| 向量 top-k 10 加调用关系 | 6/12 | 97/12 | 120/12 | 01、02、03 | 3015 | 4.38 秒 |
| 向量 top-k 50 加调用关系 | 6/12 | 109/12 | 600/12 | 01、02、03 | 3052 | 4.47 秒 |

完整正确按每题全部要求评分，证据不足题的正确拒答计入正确。top-k 20 和 50 都没有提升整体答题正确数。top-k 50 的 600 条候选中有 491 条没有进入模型提示。它在第 02 题找到辅助函数，但该证据未进入提示。调用关系补证把前三题的测试辅助函数带入提示，并让第 01、02 题答对；第 03 题即使已看到微秒比较的源码，模型仍答错。把向量候选从 10 增至 50 后，调用关系配置仍为 6/12，输入 Token 中位数由 3015 增至 3052，端到端中位数由 4.38 秒增至 4.47 秒。第 04、05、06、08 题需要的实现证据仍未进入提示。生成服务请求 CUDA0，但服务日志没有记录 GPU 层卸载数，故本组实际 GPU 卸载状态未验证。完整逐题记录在本机忽略目录 `artifacts/phase4/default-topk50-calls-20261212.json`。

查看调用图索引后确认，这些遗漏与解析器的保守边界有关。`backend/call_graph.py` 把类中的方法作用域记为 `nested`，当前解析器只解析 `module`、`function` 和无继承的 `plain_class` 作用域，因此 `Schema._deserialize`、`String._deserialize`、`List._deserialize` 等方法内的调用统一记为 `unsupported_scope_or_expression`。此外，`fields.py` 和 `test_utils.py` 使用 `from marshmallow import utils`。固定归档的 `marshmallow.__init__` 定义了动态 `__getattr__`，当前解析器无法证明 `utils` 一定指向仓库中的 `utils.py`，因此把 `utils.xxx` 标为 `dynamic_binding`。这仍会挡住第 05、06、07 题的辅助函数边。该状态表示静态解析器不能安全确认目标，不表示源码没有这些调用。

### 类方法显式导入调用实验

规则升级到 `python-calls-v5`。类方法中的直接调用现在可以沿用所在模块的显式函数导入解析，例如 `from helper import imported` 或 `import helper`。参数和局部变量遮蔽、`self`/`cls` 属性调用、普通同文件全局函数及嵌套函数仍标为未解析。动态包属性依旧降级处理。原数据库会因规则版本变化生成新快照，旧版本仍可查询。

在同一 24 个标注调用点中，`resolved` 从 7 条增至 11 条，新增的 4 条均命中标注目标。精确率从 7/7 保持 100%，新规则为 11/11；目标覆盖率从 7/19 增至 11/19。以新规则重建固定归档后，用默认向量 `top_k=10` 加调用关系复跑 12 道题，完整正确 8/12；旧规则同配置为 6/12。新增的正确题是第 04、08 题，分别补进 `set_value` 和 `merge_errors` 实现。第 05、06、07 题仍因动态包属性规则没有带入对应 `utils` 实现。

新旧两次均是单次运行。v5 输入 Token 中位数 2979.5，端到端中位数 3.07 秒；旧报告为 3015 和 4.38 秒。机器负载和缓存状态没有做重复交替控制，因此只记录观测值，不将延迟变化归因于代码改动。运行日志未记录 GPU 层卸载数，GPU 实际卸载状态未验证。原始 v5 报告保存在本机忽略目录 `artifacts/phase4/default-vector-calls-v5-20261212.json`。全量测试 79/79、`pip check` 及网页脚本语法检查通过。

### 类方法绑定边界修正

随后审查发现，类定义之后才执行的模块级显式导入同样可供方法调用，因为方法体通常在模块初始化后运行。解析器因此只对方法读取完整模块绑定表，普通模块函数仍按调用位置检查绑定是否已生效。新回归覆盖类定义后导入和别名模块导入。固定 Marshmallow 的 24 个标注调用点仍为 11/11 精确命中，目标覆盖 11/19。

独立审查还发现，函数内部定义的类方法可能捕获外层函数局部变量。解析器现在从 AST 遍历时记录方法是否处于外层函数，并对这类方法保留未解析状态。该信息写入格式 2 的单文件解析缓存，规则版本升级为 `python-calls-v6`，旧缓存会因规则键变化而重建。新增回归验证外层导入遮蔽和无关同名函数两种边界。固定 Marshmallow 的 24 个调用点仍为 11/11 精确命中、11/19 目标覆盖。全量测试 82/82、`pip check`、网页脚本语法检查和 `git diff --check` 均通过。动态包属性仍保守标为未解析。

在最终 v6 快照上重跑同配置的 12 道题。12 题模型输出与前次 v5 实验逐题相同，人工全项评分仍为 8/12。输入 Token 中位数 2,979.5，端到端中位数 3.08 秒。固定索引版本为 `bbd4f5ac8ce28b332f65fc4afdd0623919cdaff3ac33e7400858fb1ee91adc13`；运行报告保存在本机忽略目录 `artifacts/phase4/default-vector-calls-v6-20261212.json`。日志未记录实际 GPU 卸载层数，故本次 GPU 卸载状态未验证。

下一步在开发题上实验多证据召回和预算内证据组合，优先判断漏答来自实现候选缺失还是候选未能进入提示；默认检索策略和上下文上限保持不变。
```powershell
$python = './.venv311/Scripts/python.exe'
$engine = 'D:/local-code-intelligence-agent'
$db = './artifacts/phase4/holdout-index.sqlite'
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/default-qa-run.json --default-baseline --top-k 20 --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

候选深度和调用关系补证复跑时，可把上面的命令分别替换为 `--top-k 20`、`--top-k 50` 或增加 `--call-evidence`。`--top-k` 只改变检索候选数，不提高输入 Token 上限。

### 开发题检索策略对照

在同一 v6 快照上复用 Phase 3 的 20 道开发题，逐题交替运行两种检索。两组都开启调用关系补证，取 10 条候选，使用同一模型及 3072/512 输入输出预算。按预期答案的全部要点人工评分，证据不足题须正确拒答。引用位置由脚本逐条核对。

| 检索 | 完整正确 | 正确拒答 | 实际入模片段总数 | 输入 Token 中位数 | 端到端中位数 | 引用位置可核对 |
|---|---:|---:|---:|---:|---:|---:|
| 语义 | 12/20 | 4/4 | 162 | 2730 | 2.74 秒 | 32/32 |
| 语义加关键词 | 12/20 | 3/4 | 144 | 2804 | 3.32 秒 | 32/32 |

两组共同丢分题为 04、06、12、13、14、15、16。第 04、06、12 题的关键函数已入模，回答仍遗漏提示使用完整路径、返回列表及其顺序、子类检查前验证输入为类型等要点。第 13 题只提及共享常量，第 15 题漏答抛出异常的条件。第 14、16 题的 `class_registry.get_class` 和 `class_registry.register` 都没进候选。加入关键词后，第 01 题补齐了字典包装与合并步骤，第 19 题却把示例代码中的密码字段当成特定生产环境的证据。两组各跑一次，耗时仅作观察，实际 GPU 卸载层数未从日志确认。

回看前一轮 12 题报告，第 05–07 题需要的 `ensure_text_type`、`is_collection`、`get_value` 都没进候选。第 03 题的 `assert_time_equal` 已入模，模型仍答反了微秒检查。下一轮在开发题上测试给跨文件实现留候选位置，并追踪其是否在同一 Token 预算中入模。策略定稿后另行冻结独立验收题。

```powershell
$python = './.venv311/Scripts/python.exe'
$engine = 'D:/local-code-intelligence-agent'
$repo = './data/acceptance/archive/marshmallow-b8149cec77d16357d11b08f86de3b13e6fe02fa0'
$db = './artifacts/phase4/holdout-index-v6-20261212.sqlite'
& $python -m backend index $repo $db
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-retrieval-comparison.json --compare-retrieval --top-k 10 --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

报告记录两组检索设置、开发题摘要、逐题候选位置、实际入模 ID、回答和可回读的引用。复跑时使用新的报告文件名。

### 跨文件实现补证实验

在 Phase 3 的同一组 20 道开发题上交替比较向量检索和增加跨文件候选后的结果。两组均开启已有调用关系补证，使用 10 条候选和 3072/512 Token 输入输出预算。实验读取前 3 条候选源码范围内标为 `dynamic_binding` 的调用表达式。如果表达式与同一快照中另一个文件的唯一函数定义匹配，就优先加入该定义，最多补 2 条。这个匹配只用于检索提示，动态绑定仍由原调用图记录为未解析。匹配优先级、候选来源和实际入模 ID 均记入报告。

| 配置 | 完整正确 | 正确拒答 | 引用位置可核对 | 输入 Token 中位数 | 端到端中位数 |
|---|---:|---:|---:|---:|---:|
| 向量加已有调用关系 | 12/20 | 4/4 | 32/32 | 2730 | 2.65 秒 |
| 增加跨文件候选 | 13/20 | 4/4 | 32/32 | 2676.5 | 2.65 秒 |

两道题的回答发生变化。第 14 题补入 `class_registry.get_class`，模型将异常类型答对为 `RegistryError`。返回的引用能核对异常类型，调用方源码虽已入模，却未在答案中引用。第 16 题补入 `class_registry.register`，模型仍未说出类名和完整模块限定名这两个注册键。两组各运行一次，GPU 实际卸载层数未从日志确认。策略目前通过评测开关使用。

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-cross-file-comparison.json --compare-cross-file --top-k 10 --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

复用上一节的索引和运行参数。报告位于本机忽略目录 `artifacts/phase4/dev-cross-file-comparison.json`。

### 逐项答题提示词对照

沿用跨文件实现补证实验的向量检索、调用关系和跨文件候选。两组交替运行，共 40 次本地推理。候选上限为 10，输入输出预算为 3072/512 Token。新版系统提示要求逐项答题、写出有源码支持的具体名称和值，并在对应结论后标注出处。20 道题的候选和实际入模证据 ID 顺序在两组间逐题相同。基线原始回答与上轮跨文件组逐题一致。

| 提示词 | 完整正确 | 正确拒答 | 引用位置可核对 | 输入 Token 中位数 | 端到端中位数 |
|---|---:|---:|---:|---:|---:|
| 原版 | 13/20 | 4/4 | 32/32 | 2676.5 | 2.84 秒 |
| 逐项回答 | 15/20 | 4/4 | 31/31 | 2687.5 | 2.99 秒 |

按冻结答案逐题人工核对，新版答全了第 12、15、16 题，分别说清了子类检查失败时的处理、有错误时才抛出异常，以及注册模块和两个注册键。第 03 题退步，回答只列出 `classname` 和 `fullpath` 两个变量名，未解释完整路径的组成。第 06 题补答了返回列表，仍未说明按输入顺序。第 04 题仍漏异常提示里的完整模块路径，第 14 题仍缺调用方引用。新版的未完整答对题号为 01、03、04、06、13。位置检查核对引用的快照、文件和行号。GPU 实际卸载层数未从日志确认。

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-prompt-comparison.json --compare-prompt --top-k 10 --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

复用开发题检索对照的索引和运行参数。新版提示词通过评测开关启用。原始报告保存在本机忽略目录。

### 提示词细节复测

在固定开发题上比较逐项提示与要求解释含义、条件、顺序并补齐跨文件调用引用的提示。全量复测的前两种“详细提示”运行到第 8 题时输出达到 512 Token 上限，评测按设计中止且未生成完整报告；将上限改为 256 后仍发生截断。两次中断的日志保存在本机忽略目录，截断结果不计分。

随后针对第 03、04、06、13、14、16 题完成 12 次同预算对照。严格版修正了第 03 题对 `classname`、`fullpath` 的回答，解释两者代表类名和模块限定路径，但第 04 题仍未引用提示信息，第 06 题未说出按顺序返回列表。第 14 题虽答对调用和异常，仍只引用定义、没引用调用方；第 16 题退化为只说用了类名键。针对跨文件引用的要求没有稳定转成引用行为，故不替换目前 15/20 的开发提示基线。

复跑命令：

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-prompt-focused.json --compare-prompt-strict --question-ids 03,04,06,13,14,16 --top-k 10 --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

逐题报告位于本机忽略目录。全量提示词对照时完整正确从 15/20 降至 13/20；结果和 Token 截断限制说明本轮详细提示不宜定稿。

### 覆盖清单提示词对照

在同一 v6 快照上比较现有逐项提示和要求按问题分点、逐点引用并检查是否答全的提示。完整复跑 20 道开发题，两组均启用向量检索、调用关系及最多两条跨文件候选，保持 3072/512 Token 预算。

| 提示词 | 完整正确 | 正确拒答 | 引用位置可核对 | 输入 Token 中位数 | 输出 Token 中位数 | 端到端中位数 |
|---|---:|---:|---:|---:|---:|---:|
| 现有逐项提示 | 15/20 | 4/4 | 31/31 | 2687.5 | 32 | 2.88 秒 |
| 覆盖清单提示 | 15/20 | 4/4 | 30/30 | 2666.5 | 30 | 2.90 秒 |

覆盖清单提示补全了第 03 题的两个注册键，并把第 14 题的调用和异常分开说明。第 01、04、06、13 题仍未满足全部答案要点。第 10 题用英文回答中文问题，未遵循问题语言。两组完整正确数没有变化，因此不替换当前基线。第 04、05 题的候选列表相同，但预算内实际入模证据不同，因此这两题不能视为完全相同证据下的纯提示词对照。所有返回引用均由评测入口按快照版本、路径和行号回读校验。GPU 实际卸载层数未从服务日志确认。

复跑命令：

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-coverage-prompt-full-20261212.json --compare-prompt-coverage --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

逐题记录保存在本机忽略目录 `artifacts/phase4/dev-coverage-prompt-full-20261212.json`。

### 答案生成后复核实验

在同一 v6 快照和 20 道开发题上比较单次回答与两次生成。复核组先按现有逐项提示生成草稿，再把原问题、草稿和第一遍实际入模的同一批证据交给模型检查并重写。两组使用相同检索、调用关系、跨文件候选和 3072 Token 单次输入上限。

| 流程 | 完整正确 | 正确拒答 | 引用位置可核对 | 每题总输入 Token 中位数 | 每题总输出 Token 中位数 | 端到端中位数 |
|---|---:|---:|---:|---:|---:|---:|
| 单次回答 | 15/20 | 4/4 | 31/31 | 2687.5 | 32 | 2.80 秒 |
| 回答后复核 | 15/20 | 4/4 | 31/31 | 5391.5 | 64 | 4.93 秒 |

人工按同一完整要点标准评分，复核后的最终答案与初稿在 20 题上没有改变答题完整性，答全数没有增加。两遍流程的中位耗时约为单次的 1.76 倍，输入 Token 中位数约为 2 倍。复核只能检查第一遍入模证据，没有新增检索，因此不适合解决缺证据问题。当前结果不支持把双遍流程加入日常问答。GPU 实际卸载层数未从服务日志确认。

复跑命令：

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-answer-repair-20261212.json --compare-answer-repair --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

逐题初稿、复核答案和计量保存在本机忽略目录 `artifacts/phase4/dev-answer-repair-20261212.json`。

### 显式导入定义补证实验

在评测脚本增加 `--compare-import-expansion`，只在实验组中扫描已入选源码的顶层显式导入，并尝试把导入模块中唯一可确认的符号定义补入证据。模块路径或符号定义存在歧义时跳过。本实验没有改变产品问答默认流程。

在同一 v6 快照和 20 道已公开开发题上交替比较基础组与补证组。按每题全部要点人工评分，两组均为 **15/20**。第 13 题新增拿到了 `SCHEMA` 常量源码，答案补充了常量定义位置，但仍把 `field_name=None` 描述成使用 `_schema`，且没有说明 `ValidationError.normalized_messages` 对字典消息的处理，因此不计为完整正确。其余题没有改善为完整正确。两组对 4 道证据不足题均正确拒答。

| 方案 | 完整正确 | 正确拒答 | 引用位置可核对 | 每题输入 Token 中位数 | 端到端中位数 |
|---|---:|---:|---:|---:|---:|
| 基础组 | 15/20 | 4/4 | 31/31 | 2687.5 | 2.677 秒 |
| 显式导入补证 | 15/20 | 4/4 | 32/32 | 2748 | 2.719 秒 |

补证增加了第 13 题的源码证据和一条可回读引用，没有提高完整正确率。输入 Token 中位数增加 60.5，端到端中位数增加约 42 毫秒。该方法目前只适合作为评测实验，不能据此认定 RAG 答案质量已提升。GPU 实际卸载层数未从服务日志确认。

复跑命令：

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-import-expansion-verified-20261212.json --compare-import-expansion --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

逐题记录保存在本机忽略目录 `artifacts/phase4/dev-import-expansion-verified-20261212.json`。开发题已公开，不作为最终验收题。下一步应改进多要点答案的核对方式，并用先冻结的新题集复验。

### 独立验收题集首次运行

新建 20 道题，12 道单文件问题、4 道跨文件问题、4 道源码无法作答的问题。覆盖中英文，按人工标准答案另存每题必需的源码位置。题目与先前 Phase 3 开发题及 Phase 4 问题的原句没有重复。题目和证据清单的 SHA-256 分别为 `f7b731235110710bb0d936c2a729b119ebeb2465ea0be1918191aa97a8a682b5` 和 `08538e07c1da766c4b5e1a20480b98833c724ddbc0068fcd77afeef377f61d7d`。评测入口在运行前校验两项哈希。

使用逐项回答提示词、向量检索、top-k 10、调用关系补证和最多两条跨文件候选，3072/512 Token 预算，共运行 20 次。人工按题目全部要点评分：答全 **7/20（35%）**，未达到建议的 80% 门槛；4 道证据不足题 **4/4 正确拒答**。模型返回 30 条源码引用，评测器对版本、路径和行号回读校验，**30/30 位置有效**。该位置校验只说明引用指向存在的源码，不能代替答案正确或证据支持评分。输入 Token 中位数为 2843.5，问答端到端中位数约 3.14 秒。GPU 实际卸载层数仍未从日志确认。

本轮在提交题目与证据清单之前就执行了验收。虽然这批题与开发集问题不同且没有原句重叠，结果适合作为一次新的独立抽测，不能作为严格预冻结的最终验收结论。题目答案现已公开在仓库，不能拿它继续调参。后续先回到开发题修复答题完整性和源码召回，再另行编制一套新的验收题，并在运行前提交冻结。

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/acceptance-run-20261212.json --acceptance --top-k 10 --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

完整逐题回答、候选、入模证据和回读引用保存在本机忽略目录 `artifacts/phase4/acceptance-run-20261212.json`。题目及其必需证据位置见 [`phase-4-acceptance.tsv`](phase-4-acceptance.tsv) 和 [`phase-4-acceptance-sources.json`](phase-4-acceptance-sources.json)。

### 2026-12-13 独立验收题集冻结

本轮新增独立题集，评测固定的 Marshmallow v6 源码快照和当前本地模型。20 道题包含 12 道单文件题、4 道跨文件题和 4 道源码无法回答的问题，题目覆盖字段默认值、序列化/反序列化、类型转换、校验器组合、Schema hook 和字段集合。它们与此前两套验收题没有相同题干。

题目和评分位置清单已在首次推理前提交冻结，SHA-256 分别为：

- 题目与标准答案：`a9bbfc28a2c0b1d29d197ce4d06ebbde71eab134011d426ce3dbfb3d621e33b9`
- 每题必需源码位置：`4850c3bfc203130740de02be038e7002e471c8a6f2ca5aabdc8878096a4b8f08`

每道可回答题的评分清单列出回答必须包含的行为和源码位置。完整正确要求答案覆盖所有要点且没有与源码矛盾的说法。证据不足题只有明确拒答才算正确。另单独统计引用位置是否能按当前快照、文件路径和行号回读；回读成功不等于引用足以证明答案。

本题集用 `--acceptance-20261213` 启动，与旧的 `--acceptance` 题集入口并存。首次运行采用原有验收参数：向量检索、top-k 10、最多两条跨文件候选、调用关系补证、4096 上下文、3072 输入 Token、512 输出 Token、单并发，以及固定 Qwen2.5-Coder-7B-Instruct Q4_K_M 和 llama.cpp b12644 CUDA。正式门槛为至少 16/20 题完整正确，且所有引用位置均可回读。

复跑命令：

```powershell
$python = './.venv311/Scripts/python.exe'
$engine = 'D:/local-code-intelligence-agent'
$db = './artifacts/phase4/holdout-index-v6-final-20261212.sqlite'
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/acceptance-run-20261213.json --acceptance-20261213 --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

逐题标准答案和源码位置见 [`phase-4-acceptance-20261213.tsv`](phase-4-acceptance-20261213.tsv) 与 [`phase-4-acceptance-20261213-sources.json`](phase-4-acceptance-20261213-sources.json)。原始运行报告写入本机忽略目录 `artifacts/phase4/acceptance-run-20261213.json`。

### 2026-12-13 独立验收结果

首次运行使用上节冻结的题集和设置。完整正确 **6/20（30%）**，未达到 16/20 的门槛。单文件题答全 1/12，跨文件题答全 1/4，4 道证据不足题正确拒答 4/4。16 道可回答题中只有 2 道答全。19 条已返回引用均能按快照、路径和行号回读（19/19）；第 15 题回答没有引用，按评测结果作为证据不足处理。

第 11、14、15 题有关键源码没有进入候选，第 08、09 题的定义在候选中但没有进入最终提示。第 04 题的必要证据已经进提示，模型仍拒答；第 03、05、07、10、12、13 题也有相关代码但答案漏要点或有错误。这轮同时暴露出召回、输入预算选择和答案覆盖问题，不能靠扩大候选或单独增加提示词解决。

输入 Token 中位数为 2,946.5，端到端中位数为 2.947 秒。GPU 请求指定 CUDA0 与 99 层卸载，但日志没有实际卸载层数，故 GPU 卸载状态未验证。逐题人工判分和候选/入模证据诊断见 [本轮评分记录](phase-4-acceptance-20261213-score.md)。本题集已公开，不再用于后续调参或验收。

### 2026-12-13 开发题证据预算顺序对照

为排查候选代码进不了模型输入的问题，在评测脚本增加 `--compare-budget-selection`。两组使用相同向量 top-k 10、调用关系和跨文件候选，只改变送入预算前的顺序。一组保持检索相关度排序，另一组按源码片段长度从短到长排序。该选项只用于评测，不改变产品默认问答。

| 顺序 | 完整正确 | 正确拒答 | 引用位置可回读 | 输入 Token 中位数 | 端到端中位数 |
|---|---:|---:|---:|---:|---:|
| 检索相关度优先 | 15/20 | 4/4 | 32/32 | 2676.5 | 3.033 秒 |
| 短片段优先 | 14/20 | 4/4 | 23/23 | 2460 | 2.677 秒 |

短片段优先少用了约 217 个输入 Token，耗时中位数少约 356 毫秒，但完整正确少一题。它补全了第 12 题的 `issubclass`/`isinstance` 条件，却让第 14 题拿到无关的集合判断代码；第 07 题也没明确说除以 1000。第 16 题仍漏掉注册时使用的类名键。短片段顺序没有带来准确率提升，因此不进入产品问答流程。

复跑命令：

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-budget-selection-20261213.json --compare-budget-selection --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

逐题输出、候选来源、入模证据与引用保存在本机忽略目录 `artifacts/phase4/dev-budget-selection-20261213.json`。两组要求的拒答都正确，所有返回引用位置均通过回读校验。GPU 层卸载数未从服务日志确认。下一轮应优先保留与问题中明确符号匹配的证据，再对其余候选按预算筛选做开发集对照。

### 2026-12-13 问题点名符号优先的证据预算对照

在评测脚本增加 `--compare-question-symbol-budget`。两组使用相同的向量 top-k 10、调用关系补证和最多两条跨文件候选。实验组把名称与问题明确匹配的候选符号排在前面，其余候选保持检索顺序。该入口只用于开发题评测，不改变产品默认问答。

使用相同的 20 道开发题和 v6 Marshmallow 快照交替运行。问题点名符号优先组人工完整正确 **16/20**，原检索顺序基线为 **15/20**。提升来自第 15 题，答案明确补上“存在错误时才抛出 `ValidationError`”这一条件。第 09 和第 11 题改了措辞或引用数量，正确性没有变化。4 道证据不足题两组均正确拒答。

两组最终送入模型的证据 ID 集合在 20 题中完全一致，只有 3 题的证据先后顺序变化。基线和实验组输入 Token 中位数均为 2676.5，端到端中位数分别为 2.937 秒和 2.910 秒。基线引用 32/32 条、实验组 33/33 条均通过快照、路径和行号回读校验。GPU 层卸载数仍未从服务日志确认。

这是一项开发集结果，不能替代新冻结的最终验收。它说明预算顺序可能帮助模型把条件说完整，但没有扩大模型实际看到的证据范围。公开验收题仍不用于调参。逐题结果在本机忽略目录 `artifacts/phase4/dev-question-symbol-budget-20261213.json`，复跑命令如下。

```powershell
& $python -m scripts.evaluate_call_qa $db ./artifacts/phase4/dev-question-symbol-budget-20261213.json --compare-question-symbol-budget --server "$engine/runtime/b12644-cuda/llama-server.exe" --model "$engine/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
```

下一步应检查开发题里标准答案要求的源码是否已经进入候选，再区分“检索没找到”和“模型没能概括证据”，据此决定下一项 RAG 改动。

## 参考

- [Python 3.11 名称绑定](https://docs.python.org/3.11/reference/executionmodel.html)、[AST 源码坐标](https://docs.python.org/3.11/library/ast.html)、[模块导入](https://docs.python.org/3.11/reference/import.html)
- [SQLite 事务隔离](https://www.sqlite.org/isolation.html)

## 4.3 增量索引验收

Phase 4.3 已在 2026-12-11 完成本机实现和验收。固定 Marshmallow 归档上，一个单文件变化和一个跨文件调用目标改名场景中，增量与空缓存冷构建的快照、证据及调用关系逐行一致。增量索引分别重新解析 1/37 和 2/37 个文件，目标改名后的跨文件调用继续正确解析。使用 BGE 实测了首次编码和一个新增向量的跨快照复用。实现范围、缓存兼容、失败恢复、并发及测试结果见 [Phase 4.3 本机验收](phase-4.3.md#本机验收结果)。

## 4.4 有界调用链

`python -m backend trace DATABASE --path pkg/service.py --symbol handle` 从唯一函数定义向外追踪已静态解析的调用。默认深度 2，`--depth` 允许 0–8，0 只核验起点。默认输出 100 条调用边，`--limit` 允许 1–500。可用 `--definition-line` 选择同名定义，`--version` 指定历史快照。歧义和动态调用可用 `calls` 查询。

查询在同一个 SQLite 只读事务中锁定快照和起点。输出按层展开，同一个调用者的调用点按源码位置排序。每条边保留 `caller`、`callee` 和 `site` 的证据 ID，可用 `evidence` 命令回读。`depth` 从 1 开始，`parent_index` 为引入当前调用者的前一条边在 `calls` 数组中的零起始下标，第一层为 `null`。共享下游沿各个分支显示。若边回到当前分支已访问的作用域，则标记 `cycle: true` 并结束该分支。

结果返回 `depth_limit`、`call_limit` 和 `truncated`。只有在指定深度内还有边因条数上限被省略时才置 `truncated: true`。旧快照缺少调用索引时返回 `available: false` 与空列表。查询不要求重新索引已具有调用关系的快照。

复用本页的固定 Marshmallow 归档和索引命令。跨文件样例为 `python -m backend trace ./data/phase4-calls.sqlite --path tests/test_utils.py --symbol test_from_iso_date`。结果在 `tests/test_utils.py` 第 228 行调用 `tests/base.py` 第 65 行定义的 `assert_date_equal`。三个证据入口均已回读并核对快照版本及路径。此样本追踪返回一层。两层跨文件、递归与分支合流由测试夹具覆盖。全量测试 38/38 通过，`pip check` 通过。
