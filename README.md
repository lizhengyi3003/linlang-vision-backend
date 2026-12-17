# 临澜港视觉分析后端

FastAPI、SQLite、人脸和物体模型加载及 DeepSeek Harness（DSH）桥接。前端由独立仓库发布。后端 API 和私有的 `/_internal/health` 按既有部署配置提供服务。

## 独立服务端 UI 应用

本仓另含训练固定 `e7fc07c` 来源的 `app.py` + `app/`，提供 FastAPI/Jinja 页面与 Tornado WebSocket。它使用独立 data/workspace/venv 和新 DB，保留上述旧后端。入口为 `python app.py`，生产配置、两服务反代、nonce CSP、模型缺失边界和独立 `app-<SHA>-<run>-<attempt>` 制品合同见 [docs/framework.md](docs/framework.md)。旧35源码制品协议继续保留；源码/CI完成不等于生产已切换。

v11 可在 Linux 主机上启用 [systemd 用户级自动发布与回滚](docs/v11-host-pull.md)。主机按当前 main 的成功 push 选取同一次 CI 的 app 制品。控制程序独立安装，默认不会随仓库提交运行。下文的旧后端发布限制继续适用于 `linlang-vision.service`。

## 本地检查

使用 Python 3.12 和 Node.js 24.19.0。以下命令可在 Ubuntu 24.04 的独立检出中复现 CI。Python 测试使用临时 SQLite 或模拟运行时，Node 测试覆盖 DSH 桥接和 provider 边界。GPU、模型权重和 DSH npm 安装由生产运行环境提供。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-ci.txt
bash -n scripts/run.sh
APP_DATA_DIR="$(mktemp -d)" VISION_DEVICE=cpu python -m unittest discover -s tests -v
node --test runtime/dsh/*.test.mjs
node --test tests/test_app_public.mjs
```

HOME 生产环境以部署方现场验证的 GPU-P、CUDA 运行时和 Python 3.12 venv 为准。依赖清单见 `requirements-vm.lock` 和 `runtime/dsh/package-lock.json`。全新环境单独创建 venv、安装与现场 GPU 运行时兼容的锁定依赖、在 `runtime/dsh` 运行 `npm ci`，按 `scripts/fetch_models.py --help` 取得清单内的模型，再从 `.env.example` 创建本地配置。仅在新建隔离数据目录、确认目标配置后，才可执行 `python -m backend.cli migrate` 初始化至该源码的迁移 head。现有生产实例由部署方维护，不能把本地初始化命令当作生产升级授权。`scripts/run.sh` 会先执行迁移；不得为了预检导入或运行候选配置、Alembic 或该脚本，以免隐式修改生产数据库。

## GitHub 与 HOME

当前 main 的 `.github/workflows/backend.yml` 使用 GitHub-hosted Ubuntu 的 **check → pack**。PR 执行 CPU 测试与 DSH mock 测试；`pack` 只在固定自有仓库、`refs/heads/main` 的 push 或手动事件且 `check` 成功后执行。它从精确源码 SHA 的 Git 对象生成归档，上传 `backend-<完整 SHA>-<run_id>-<run_attempt>`，保留 14 天且不覆盖既有制品。PR 的 `pack` 跳过是预期行为；绿色 PR 检查不代表真实 main 制品已产生。

制品 ZIP 根层严格只有以下三个普通文件，旧 `backend-<SHA>` 两成员制品不兼容：

| 文件 | 用途 |
| --- | --- |
| `backend.tar` | 未压缩 Git PAX 源码归档，global comment 绑定完整源码 SHA |
| `backend.tar.sha256` | 归档字节的严格 SHA-256 校验行 |
| `release.json` | schema 1；绑定仓库、workflow、源码 SHA、run、attempt 与 tar 摘要 |

受信消费者须在制品之外固定已审 workflow blob，并从精确 attempt API 核实 `check`、`pack` 均在同一完整 attempt 成功；缺失或不合法的 `job.run_attempt` 必须拒绝。ZIP 字节摘要同时匹配受信 selection 与 GitHub artifact API 的 digest，manifest、tar checksum、PAX 和逐文件 Git blob 是不同层的一致性检查，不能仅靠同包内的自报值证明来源。完整协议见 [源码制品协议](docs/release-artifact-protocol.md)。

**旧后端的自动部署目前暂停，仓库 runner 已退出。** 当前 workflow 没有 self-hosted 部署 job，`check`、`pack` 成功也不会更新 HOME。不要按旧说明重注册 runner、手动重试旧部署 job 或直接执行部署脚本来恢复自动发布。

[纯核验库](docs/release-verifier.md) 与 [C1 I/O helper](docs/home-release-runtime.md) 已合入源码；这不表示它们已安装 HOME、已接入运行服务或已恢复自动部署。核验库与 helper 属于受信控制侧，须由应用候选之外批准的控制源码单独 pin 和安装，不能混入应用 tar 后自行更新信任根。应用归档按候选 Git tree 的白名单取完整集合；35 个应用文件只是当前基线快照，不是永久协议数量。

已有一次 B 真实制品的本机只读核验使用未改核验核心和固定 C1 reader，`emit_candidate=None`；这只证明该次读取与制品验证，不是 HOME/POSIX sink 落盘、运行安装或业务验收。真实 HOME transport/凭据保管、受信 no-migrate launcher/schema、一致性备份及恢复、安装、timer 和激活流程仍有后续独立闸门。源码、hosted CI 与本机读验记录均不能替代当日现场在服 SHA、数据库版本或依赖核实。

`scripts/register_runner.sh` 和 `scripts/deploy_home.py` 仍保留为既有实现，存在这些文件不代表它们当前处于发布链中。未来接线由唯一部署负责人负责，不能自行新增第二个 system unit、恢复旧 runner 或绕过兼容守卫。

既有部署边界须继续保留：

- 持久配置、SQLite/WAL、参考图片、模型、GPU venv、Node/DSH runtime、加密密钥与 SSH 凭据留在批准的持久目录，不入 Git 或源码制品。不要把个人 SSH 地址、口令或本机凭据文件路径写入公开文档。
- 复用原来的单一 `linlang-vision.service` user unit、互斥锁、`current` 与 `20-release.conf` 切换约定；新的传输或源码核验本身不授予重启、迁移或部署权限。
- 新旧源码须与现场依赖、迁移集和真实 SQLite revision 兼容。不得执行候选 `settings`、Alembic 或带隐式迁移的启动脚本来充当受信预检。依赖变化或新迁移必须先有独立准备与恢复方案。
- 既有激活约定要求在 120 秒内从 loopback 健康端点核对精确 release SHA，且 API、人脸和物体模型均为 `ready`；公网验收另做。此项是后续集成需保留的验收契约，不表示新链路已实测。
- 源码或服务切换失败后的回退，不等于 SQLite、图片或分类数据回滚。强杀、断电及回退失败时由唯一部署负责人核对实际归属和恢复步骤，不能盲目重放。

main 提交、成功制品、已应用迁移与当前在服源码是不同状态。生产版本只以部署负责人核验的 release 标记与回执为准，不按本仓 main 推定。

## 人员分类源码与迁移边界

人员分类 API、四类受管字典、可重复的外部参考号和自动系统编号已进入源码；接口与权限合同见 [人员分类合同 v1.0](docs/personnel-classification.md)。档案仍以内部 ID 定位，外部参考号不是唯一键；岗位与分类不会授予账号权限。

`0004_personnel_classification` 仅新增分类附表，保留原档案、图片、模板和历史引用。它在源码或制品中存在，**不表示 HOME 已升级或允许升级**；当前兼容守卫须继续拒绝未经批准的新迁移。真实升级需要部署负责人在独立窗口核对当前数据库版本、完成一致性备份、确认新旧源码启动及恢复策略，再执行并验收。

降回 `0003` 会删除分类与外部参考号元数据，不能称为无损数据回滚；代码回退也不会自动恢复或撤销这些数据。前端 UI、后端 API、真实 schema 与公网端点必须分别验收，本 README 不声明 V1.1 全部功能或真实模型端到端完成。


## 项目维护

[开发与自动化约定](docs/DEVELOPMENT.md) · [项目导航](https://github.com/lizhengyi3003)
