# v11 主机自动发布与回滚

启用后，主机只发起出站 HTTPS 请求。首次检查在定时器启动约 30 秒后，每次任务结束约 2 分钟后再检查。GitHub 托管的 `backend.yml` 仍然只跑一次 `check → pack`。拉取器不触发工作流，不启动 runner、Webhook 或入站监听，也不操作旧的 `linlang-vision.service`。

## 运行前提

在目标 Linux 主机以 `f202500309` 的用户身份安装。控制程序使用系统 Python 3.12 或更高版本的标准库、Linux 本地文件系统、`/proc` 与 `systemd --user`。用户管理器需在无人登录时保持运行。主机时钟需同步，出站连接需能验证 GitHub API 和 Actions 制品存储的 TLS 证书。

初次安装以已验证且正在运行的 v11 服务作为回滚基线。检查现有布局，缺失时先由部署方准备。控制器不会引导空主机、安装依赖、初始化数据库或修改应用环境文件。

| 位置 | 要求 |
| --- | --- |
| `/home/f202500309/class-vision-app` | 下文的 `$root`。用户自有的真实目录，无组或其他用户写权限 |
| `$root/releases/<40位小写Git SHA>` | 已有完整 v11 应用源码，含 `requirements-app.txt` 和 `app/models/`。历史目录保留，以完整 SHA 命名 |
| `$root/current` | 直接指向上述目录的符号链接。接受绝对路径或相对路径 `releases/<SHA>` |
| `$root/deploy-control/scripts/` | 单独安装的受信控制代码。应用制品无权更新它 |
| `$root/deploy-state/` | 权限 0700。保存互斥锁、发布状态和最近被拒的制品身份 |
| `$root/shared/app.env`、数据、工作区、模型和虚拟环境 | 保持主机原有独立路径，全部在 `releases` 外。持久目录按 [应用运行合同](framework.md) 使用绝对路径 |
| `~/.config/class-vision-v11-pull/github-read` | 仅由主机预配的单仓库只读认证文件。父目录 0700，文件 0400 或 0600，当前用户所有，单个普通文件，不接受链接 |

认证文件只放一行 ASCII 令牌，可有末尾 LF。建议使用授权范围仅含 `lizhengyi3003/linlang-vision-backend` 的细粒度令牌，权限为 Actions 读取、Contents 读取与默认 Metadata 读取。主机也可在文件到期前原子轮换同等权限的短期令牌。不要把内容写入命令行、应用环境、仓库或日志。拉取器不查询现有 gh、Git、SSH 或其他环境中的凭据。请求制品时只接受受限的 HTTPS 存储重定向，第二跳不携带 GitHub 认证头。

本实现假定主机账号、主机预配的控制代码、已上线版本和受保护的 main 可信。文件权限、路径验证和协作锁无法隔离同一 UID 的恶意程序。其他发布工具与手工操作应在定时器停用且事务结束后进行。

## 安装

以下命令供主机部署方在独立维护窗口执行。先从已审查的后端检出根目录核对工作流 Git blob，再安装固定控制文件。使用 Bash，每一步失败都应停止。命令不复制任何登录信息。

```bash
set -eu
umask 077
root=/home/f202500309/class-vision-app
units="$HOME/.config/systemd/user"
test "$HOME" = /home/f202500309
test "$(git rev-parse HEAD:.github/workflows/backend.yml)" = 8be30355bec873fd8a97e1f6267f12d06e1e9192
test -L "$root/current"
test -d "$root/releases"
test -r "$HOME/.config/class-vision-v11-pull/github-read"
install -d -m 0700 "$root/deploy-control/scripts" "$root/deploy-state"
mkdir -p "$units"
install -m 0600 scripts/{home_release_io,verify_release,v11_source,v11_health,v11_deploy,v11_start}.py "$root/deploy-control/scripts/"
install -m 0644 deploy/v11/class-vision-v11-pull.{service,timer} "$units/"
systemd-analyze --user verify "$units"/class-vision-v11-pull.{service,timer}
```

现有 `class-vision-v11.service` 须使用 `WorkingDirectory=/home/f202500309/class-vision-app/current`，由实际工作目录的末级 SHA 设置 `APP_RELEASE_SHA`，并在每次启动时重新解析 `current`。主进程须保留实际发布目录作为 cwd。HTTP 与 WebSocket 分别只绑定 `127.0.0.1:18000` 和 `127.0.0.1:8001`。

**若现有启动器已满足以上条件，可跳过下面的适配步骤。** 如旧配置写死了版本号，先保留原 unit 和 drop-in 备份，确认原 unit 已通过 `EnvironmentFile` 加载 v11 的私有配置，且现有 Python 环境路径与样例一致。样例默认使用 `$root/venv/bin/python`，若现场不同只在安装副本中改为已核实的绝对路径。此步骤仅覆盖 v11 的工作目录和启动命令，不替换原环境文件。核对原 unit 的其他启动依赖与限制仍适用后再重启。

```bash
test -x "$root/venv/bin/python"
test ! -e "$units/class-vision-v11.service.d/20-current.conf"
mkdir -p "$units/class-vision-v11.service.d"
install -m 0644 deploy/v11/20-current.conf "$units/class-vision-v11.service.d/"
systemctl --user daemon-reload
systemctl --user restart class-vision-v11.service
```

启用前先只检查基线。以下命令不下载候选，不读取认证文件。基线通过后再启动定时器。首次轮询可能立即更新到符合条件的 main。

```bash
systemctl --user daemon-reload
cd "$root/deploy-control"
/usr/bin/python3 -I -B - <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, str(Path.cwd()))
from scripts.v11_deploy import ROOT, Service, current
Service(ROOT).check(current(ROOT))
PY
systemctl --user enable --now class-vision-v11-pull.timer
systemctl --user list-timers class-vision-v11-pull.timer
journalctl --user -u class-vision-v11-pull.service -n 30 --no-pager
```

## 选取与切换

1. 单实例持有 `deploy-state/deploy.lock` 的非阻塞独占锁。先处理未完成的本地事务，再读取当前 main。相同 SHA 或已回滚的坏 SHA 不下载。仅查看该 SHA 对应的最新 main push。若 CI 在途或失败，维持现状。被新提交取代的旧绿包不补发。
2. 仓库 ID 固定为 `1485550380`，workflow ID 固定为 `442828060`，路径为 `.github/workflows/backend.yml`。验证仓库和来源仓库、工作流启用状态、Git blob、run 及精确 attempt。该次 `check` 和 `pack` 都须成功。手动触发、PR、跨 attempt 拼接、旧 run、超过 24 小时的尝试和过期制品均拒绝。主机只接受最近一次记录的 run ID 之后的候选。工作流内容变动时，独立核对后再更新控制程序中的固定值。
3. 严格匹配唯一的 `app-<完整SHA>-<run_id>-<run_attempt>`。ZIP 摘要与长度来自 GitHub。根层仅收 `app-release.json`、`app-source.tar`、`app-source.tar.sha256`。核对 schema 1 的所有字段、tar 摘要、PAX comment 和逐文件 Git blob。ZIP 与 tar 各限 16 MiB，单文件限 2 MiB，至多 512 个文件。只写入通过检查的普通文件字节。允许四个固定根路径及 `app/` 下的 Python、HTML、JS、CSS。拒绝路径越界、重复名称、特殊文件与链接。
4. `requirements-app.txt` 及 `app/models/` 下的源码须与现有版本逐字节相同。出现依赖或数据库定义变化时暂停该制品，另行安排兼容性审查、备份和迁移。应用启动仍会调用已有的 ORM 初始化。发布器不执行 Alembic、安装依赖或恢复数据，无法从源码自动证明任意业务写入可逆。
5. 将候选写入 `releases` 内的私有临时目录，检查旧版服务，再核对最新选择和 main。记录 `switching`，发布目录原子改名，以原子替换符号链接的方式切换 `current`，仅重启 `class-vision-v11.service`。旧目录和数据保留，同名发布目录不覆盖。单服务重启期间可能短暂中断。
6. 默认等待约 90 秒，单次请求和 systemctl 调用另有超时。检查主进程 PID 稳定、实际 cwd、`/api/health` 的完整 SHA、状态和 WS 端口、`/ → /login`、登录表单、`/api/system/config`、匿名 `/api/auth/me` 返回 401，以及无 Origin 访问 `/ws/office` 返回 403。全程匿名 GET，不创建登录会话。未验证真实账号登录、模型推理、持久业务写入或公网流量。

## 故障处理与停用

| 状态或输出 | 主机行为 |
| --- | --- |
| `current`、`no_successful_push` | 保留原版，等待下一次定时检查 |
| `committed` | 新版已通过本地检查。核对 `deploy-state/state.json` 的 SHA、run、attempt、artifact ID、摘要和 previous |
| `rejected_artifact` | 最近一次坏包的身份与原因见 `deploy-state/rejected.json`。不重复下载相同制品。短时传输失败不写该记录 |
| `rolled_back`、`quarantined` | 新版启动或检查失败，已恢复旧版并复检。首次回滚以非零状态报告。后续轮询跳过该 SHA，包括同 SHA 的重新打包。修复后通过新的 main 提交发布 |
| `switching` | 事务中断。下一轮先按本地记录恢复旧版并复检，即使没有网络也可执行 |
| `restoring` 中断、`hold`、指针漂移或无法复检 | 停止自动切换。保留现场与状态文件，核对实际 PID、目录、上版 SHA 和健康状态，由部署方完成恢复与对账。不要删除日志或盲目重试 |

停用时执行 `systemctl --user disable --now class-vision-v11-pull.timer`，再检查 `systemctl --user status class-vision-v11-pull.service`，等待已经启动的事务自然结束。停用定时器不停止应用。需要撤销启动适配时，仅恢复安装前的 v11 drop-in 配置，重新加载用户管理器并验证 v11。发布器不会清理历史发布目录，定期检查空间，保留当前版本、可回滚版本和未结事务所引用的版本。

## 离线检查

在 Linux 后端检出根目录运行以下用例。它们使用临时 Git 仓库、合成传输响应、模拟服务和真实临时文件系统，不连接 GitHub 或生产服务。

```bash
PYTHONPATH=tests python3 -B -m unittest test_v11_source test_v11_deploy test_verify_release test_home_release_io test_release_pack
systemd-analyze --user verify deploy/v11/class-vision-v11-pull.{service,timer}
```
