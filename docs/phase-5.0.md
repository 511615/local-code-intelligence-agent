# Phase 5.0 修改预览与测试环境核查

## 本轮交付

命令行 `edit-preview` 接受一个已提交的 UTF-8 Python 文件和一组新旧文本。旧文本须恰好出现一次。命令从 Git 读取当前提交中的文件，输出基线提交号、路径和修改差异。编辑前后的文件各限 256 KiB。预览过程只读取本地 Git 对象，工作区里未提交的内容也不会被覆盖。网页审批和实际回写留在后续阶段。

```powershell
./.venv311/Scripts/python.exe -m backend edit-preview ./example-repo src/example.py --old 'return 1' --new 'return 2'
```

## 本机隔离验证

2026-12-11 在 Windows 10 Home 22H2、WSL 2 Ubuntu 24.04.5 上完成。WSL 内安装 Podman 4.9.3，并以非管理员用户 `lcia-sandbox` rootless 运行，存储驱动为 overlay，cgroup v2 可用。为避免 Docker Hub 连接失败，使用 Ubuntu 软件源制作并导入约 121 MiB 的最小镜像 `localhost/lcia-phase5:noble`。镜像内 Python 为 3.12.3，固定 OCI 镜像 ID 为 `sha256:156726bbc8b95461603d2af7d5abb3613b1a574f2bc2aebebb8c4e0a00c90a9b`。该镜像保存在本机 WSL Podman 存储，不在 Git 仓库中。

用固定参数运行的最小探针已验证以下结果：

- **默认用户**为容器内 UID/GID 65532。关闭网络后，对外 TCP 探测失败。
- **文件隔离**通过。容器根目录只读；测试源码以只读绑定方式进入 `/workspace`。测试时在 WSL 临时目录放置标记文件，容器看不到它，也看不到 `/home/lcia-sandbox`、`/mnt/c/Users/1` 或 Windows 侧映射的文件。宿主机合成凭据和代理变量不会进入容器，代理转发显式使用 `--http-proxy=false` 关闭。
- **资源限制**通过。容器内 cgroup 显示内存上限 128 MiB、交换空间 0、CPU 配额 0.5 核、进程上限 32。CPU 压测期间观察到 cgroup 节流计数增加。内存探针触发 cgroup OOM，超限子进程被结束。进程探针在达到 32 个任务后收到资源不足错误。
- **临时磁盘**通过。只读根文件系统关闭隐式临时挂载，再显式提供 16 MiB 的 `/tmp` 和 16 MiB 的 `/dev/shm`。尝试写入 20 MiB 时写入量停在 16 MiB 并失败，其余系统目录不可写。
- **超时与取消**通过。12 秒容器超时后，容器主进程和 Python 子进程都已退出。显式强制取消另一个容器后，两个进程均在 1 秒内退出。
- **日志落盘**使用 `--log-driver=none`。确认该模式不保留容器日志，前台运行时 stdout 仍会返回调用方。试过的 `max-size` 参数不作为硬上限依据，产品接入时还需要宿主调用程序限制 stdout/stderr 的接收字节数。

探针使用的核心限制参数如下。真实测试入口尚未接入产品。

```bash
--http-proxy=false --network=none --read-only --read-only-tmpfs=false \
--tmpfs /tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777 \
--shm-size=16m --memory=128m --memory-swap=128m --cpus=0.5 \
--pids-limit=32 --cap-drop=all --security-opt=no-new-privileges \
--timeout=12 --log-driver=none --volume=<一次性副本>:/workspace:ro
```

以上是隔离和资源控制的实测，不代表真实项目测试已经运行。容器运行时目前是 WSL 内的临时验证镜像，项目 Python 3.11 测试依赖尚未打包进镜像，也没有绑定真实仓库。容器日志已关闭落盘，后续 API/CLI 仍需限制进程内接收的输出大小。容器与其他 Linux 容器一样共用 WSL 内核，这次只验证了文件、网络和资源边界。

临时 Git 副本上的原有机械验证也通过。通过、断言失败、模拟超时和显式终止后，副本均已清理，原文件和 Git 工作区不变。

```powershell
./.venv311/Scripts/python.exe scripts/phase5_copy_smoke.py
./.venv311/Scripts/python.exe -m unittest discover -s tests -p test_editing.py -v
```

## 下一工作包的验收条件

Phase 5.1 将实现受限测试执行入口，再逐步接入网页授权：

1. 测试只对固定基线和一次性副本运行；副本只读挂载，关闭网络，不传入宿主凭据。执行命令采用固定白名单及参数校验，不接受模型或仓库文件提供的任意 shell 命令。
2. 用户对显示的基线、测试范围和命令明确批准后才启动。运行记录包含基线、命令、退出状态和耗时。
3. 宿主调用程序对 stdout/stderr 做硬字节上限。超时和取消都强制结束容器及其子进程，并清理临时副本。
4. 自动化夹具覆盖通过、测试失败、超时、取消、子进程回收、网络和文件隔离、CPU/内存/PID/临时空间限制、输出超限及清理失败。
5. 任一安全条件不满足时拒绝运行。此次阶段不包含把改动写回用户工作区；回写单独复核基线并再次授权。
