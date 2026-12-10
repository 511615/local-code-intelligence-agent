# Phase 1 Python 仓库快照与索引

本阶段交付 G01、G02、G05 的只读索引底座。依赖 Git 与 Python 3.11 标准库，由 backend/snapshot.py 负责采集、解析及发布，backend/__main__.py 提供命令行入口。

## 使用

从项目目录运行以下命令。请将示例仓库和索引路径替换为本机路径，索引数据库放在被索引仓库之外。每个数据库对应一个仓库。

```powershell
$python = './.venv311/Scripts/python.exe'
$repo = 'D:/repos/example'
$db = './data/example.sqlite'
& $python -m backend index $repo $db
& $python -m backend list $db
& $python -m backend evidence $db <# 替换为 list 返回的 id #> 'EVIDENCE_ID'
```

可用 `list --version VERSION` 浏览旧快照。证据始终从对应版本的 SQLite 记录读取。编辑或删除工作树文件后，重新运行 index 发布更新。

## 采集与一致性

- Git 枚举已跟踪文件和未忽略的未跟踪文件，实际读取工作树内容。快照包含可空的 Git HEAD 和按路径排序的原始文件 SHA-256 清单。逐个文件采集时应让工作树保持稳定。
- 只纳入仓库内的 Python 普通文件，过滤隐藏路径、依赖目录、约定的凭证文件、符号链接及重解析点。导入可信本地仓库，索引包含源码副本，请按源码权限管理数据库。
- AST 提取类、函数、异步函数和方法。以修饰器为定义起始行，无法解析时用文本片段保留证据。长区域按最多 80 行切分，行号为 1 起始的闭区间。
- 文件数量、大小和片段数量读取配置文件的 index 段。超限或中途失败回滚本次重建。SQLite 同一事务发布快照、文件清单和证据。历史快照继续可读。
- Phase 2 复用版本和证据 ID 实现三路检索。增量更新和依赖重算在后续阶段交付。

## 验证

```powershell
& ./.venv311/Scripts/python.exe -m unittest discover -s tests -v
```

测试使用临时 Git 仓库，覆盖源码行号、解析失败回退、同名符号、忽略规则、文件删除、重建失败、历史证据、越界链接和 CLI 读写闭环。
