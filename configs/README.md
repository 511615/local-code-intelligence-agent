# 配置约定

[mvp.example.toml](mvp.example.toml) 是首版应用配置契约，Phase 1 的索引 CLI 已读取其 `[index]` 段，可通过 `index --config 配置文件` 显式指定其他模板。Phase 2 的搜索 CLI 读取 `[retrieval]` 段和 `project.data_dir`。可用 `search --config` 指定其他配置，使用 `--strategy`、`--top-k` 和 `--model-dir` 覆盖本次查询参数。详见 [检索接口](../docs/phase-2.md)。Phase 3 的 ask 和服务入口读取 inference 段，浏览器服务读取 server 段。推理密钥可通过 LCIA_INFERENCE_API_KEY 提供。详见 [本机启动](../docs/phase-3.md#本机启动)。将个人路径写入被 Git 忽略的 configs/local.toml。相对路径以项目根解析。超出文件或片段上限时索引任务报错且保留已发布版本。输入上限包含模板和特殊 token，输入与输出预算合计须小于等于上下文窗口。推理构建、模型及其校验值见 [Phase 0](../docs/phase-0.md)。

`[features].call_evidence = true` 在 CLI 和网页问答中启用一跳调用关系证据，默认关闭。问题需要含有唯一匹配的限定符号，例如 `test_utils.test_from_iso_date`。没有唯一匹配或快照没有调用关系索引时，直接使用基础检索。评测脚本单独固定混合检索和 4K 预算。参见 [Phase 4.2](../docs/phase-4.md#42-留出评测)。

`[features].allow_test_execution = true` 启用本机网页中的隔离测试，默认关闭。启用前需构建 Phase 5.1 测试镜像，配置变更随网页服务重启生效。 [Phase 5.2](../docs/phase-5.2.md)

`[features].allow_edit = true` 在已启用网页隔离测试时开放写回，默认关闭。写回需要单独确认。 [Phase 5.3](../docs/phase-5.3.md)
