# 临澜港视觉分析后端

FastAPI、SQLite、人脸和物体模型加载及 DeepSeek Harness（DSH）桥接。前端由独立仓库发布。后端 API 和私有的 `/_internal/health` 按既有部署配置提供服务。

## 本地检查

使用 Python 3.12 和 Node.js 24.19.0。以下命令可在 Ubuntu 24.04 的独立检出中复现 CI。Python 测试使用临时 SQLite 或模拟运行时，Node 测试覆盖 DSH 桥接和 provider 边界。GPU、模型权重和 DSH npm 安装由生产运行环境提供。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-ci.txt
bash -n scripts/run.sh
APP_DATA_DIR="$(mktemp -d)" VISION_DEVICE=cpu python -m unittest discover -s tests -v
node --test runtime/dsh/*.test.mjs
```

HOME 生产环境以部署方现场验证的 GPU-P、CUDA 运行时和 Python 3.12 venv 为准。依赖清单见 `requirements-vm.lock` 和 `runtime/dsh/package-lock.json`。全新环境单独创建 venv、安装与现场 GPU 运行时兼容的锁定依赖、在 `runtime/dsh` 运行 `npm ci`，按 `scripts/fetch_models.py --help` 取得清单内的模型，再从 `.env.example` 创建本地配置。首次初始化可执行 `python -m backend.cli migrate`。已有生产实例由部署方维护，GitHub 发布复用其依赖、配置和数据。

## GitHub 与 HOME

- PR 在 GitHub 托管 Ubuntu 上执行检查。受信任的 `main` push 或对 `main` 的手动触发在检查通过后打包该提交的后端源码，再使用 `self-hosted, linux, x64, class-home` 运行部署。手动重试当前 `main` 可使用 Actions 的 Run workflow。部署步骤会跳过已被更新的 `main` 提交。
- HOME runner `class-home-linlang-backend` 使用与 `linlang-vision.service` 相同的 Linux 用户，主动连接 GitHub。应将这个仓库的写入权限限于可在 HOME 执行代码的可信维护者，并保护 `main` 工作流。制品按 SHA 命名并保留 14 天，从同一次 run 下载并验证 SHA-256 及归档中记录的 Git SHA。
- Runner 注册由部署方操作。部署方校验官方 runner 安装包完整性，解包到 `$HOME/.local/share/linlang-backend-runner`，在 HOME 上以服务用户执行 `bash scripts/register_runner.sh`，从标准输入传入该后端仓库的一次性注册 token。凭据不经过命令行参数。脚本注册 runner 并启用其独立的 user unit `linlang-github-runner.service`。
- 部署将制品解包到 `$HOME/linlang-releases/<SHA>`，并链接到 `$HOME/linlang-vision` 内的 `.venv`、`.tools`、`models`、`.app-data`、`.env` 和 `runtime/dsh/node_modules`。现有 `10-cloudflare.conf` 继续提供生产配置。`20-release.conf` 切换原有的单一 user unit，并向应用提供本次 SHA。发布前确认旧版本 API 和双模型就绪。
- 自动发布限于共享 SQLite 和现有依赖可供新旧版本共用的代码更新。脚本比较已有部署源码的依赖文件和迁移版本文件，并只读核对现有 SQLite revision 等于候选 Alembic head。新的依赖或数据库迁移需要部署方单独准备和验证恢复方案。
- 只有当 loopback 健康端点在 120 秒内返回预期 release SHA，且 API、人脸和物体模型均为 `ready` 时，部署才成功。失败时恢复原 `current` 和 `20-release.conf`（首次发布则移除新增项），重启并复核原服务。此次 Actions 仍会报告失败。脚本回滚服务和源码版本，SQLite 及图片数据继续使用共享目录。
- 进程被强制杀死或主机断电时，自动回滚可能中断。若复核失败，部署方检查 `current`、`20-release.conf` 和 user unit 状态，恢复前者两项后 daemon-reload、重启并复核本机健康。公网端到端验收由部署方实测。
