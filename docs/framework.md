# 海关缉私嫌疑人筛查综合系统架构说明（framework.md）

## 1. 系统定位与双入口形态

系统面向海关缉私筛查与研判场景，提供两套入口与一套实时指挥大屏；部署可按配置运行在受控公网或本地网络：

- **前台工作台（`/`）**：登录/会话退出（FR-01）、工作台首页（FR-02）、智能筛查（静态图片/视频抽帧/局域网摄像头实时，FR-03）、人流统计（FR-04）、筛查历史（FR-05）、缉私办通（FR-06）、缉私智能体（FR-07）、数智大屏入口（FR-08）、管理员账号管理入口。
- **后台合规管理端（`/admin`）**：管理端概览（FR-09）、用户管理（FR-10）、聊天审计（FR-11）、视觉语言大模型配置（FR-12）、数据标注与模型版本管理及系统名称图标配置（FR-13）、数智大屏入口。
- **数智指挥大屏（`/big-screen`）**：工作台与管理端共用同一套实时聚合指标与交互式全息数字人。

## 2. 技术栈与职责划分

| 职责 | 技术组件 | 说明 |
| --- | --- | --- |
| REST 接口与页面渲染 | Python 3 + FastAPI + Jinja2 | 账号会话、筛查任务、历史、大模型配置、聊天审计、数据标注、模型版本切换、系统配置 |
| 实时双向通信与推送 | Tornado WebSocket | 同进程共享 `asyncio` 事件循环，推送 `/ws/office`、`/ws/screening`、`/ws/flow`、`/ws/big-screen` |
| 本地持久化 | SQLite (WAL + 外键约束) + SQLAlchemy | 存储账号、会话、分频道在线、四类任务、命中抓拍、人流事件、办通消息、智能体会话、大模型配置、标注样本、模型版本与全链路审计日志 |
| 嫌疑人检测（XM 视觉模型） | Ultralytics YOLO11n / YOLO11l | 实时摄像头与人流默认 `YOLO11n`，静态图片与视频抽帧默认 `YOLO11l`；同一帧只跑生效的一档，目标类别「周sir」 |
| 人脸检测与人流去重 | OpenCV YuNet + MediaPipe | YuNet 输出人脸框与 5 关键点（不建人脸底库）；MediaPipe 辅助跟踪去重统计近 10/30/60 分钟人流量 |
| 智能研判 | OpenAI 兼容接口 + 视觉语言大模型 | 支持纯文字与最多 1 张图片的多模态辅助研判，强制附带人工核验提示 |
| 前端界面 | Bootstrap 5（离线托管于 `dist/bootstrap` 与 `app/static/vendor`）+ HTML + CSS + JS | 资源自带，可在受控网络或离线环境运行 |

## 3. 工程目录结构

```text
.env                        # 运行环境配置（参考 .env.example）
app.py                      # 唯一程序启动入口（同进程启动 FastAPI + Tornado）
app/
  application.py            # 服务容器装配、FastAPI 与 Tornado 应用构建
  config.py                 # .env 与目录路径配置
  controllers/              # FastAPI REST/HTML 控制器与 Tornado WebSocket 处理器
  models/                   # SQLAlchemy ORM 实体与 SQLite 会话管理
  services/                 # 安全、在线中心、XM视觉、筛查、人流、办通、智能体、大屏指标与管理端服务
  static/                   # CSS / JS / 离线 Bootstrap 5 静态资源
  templates/                # 工作台、登录页、数智大屏与合规管理端模板
data/                       # 运行期数据（SQLite、上传图片、命中抓拍、训练集导出、权重）
dist/                       # 第三方离线模块（Bootstrap 5）
docs/                       # 架构文档（本文件；codingPrompt.md 由人类维护）
tests/                      # 自动化测试用例（只增不删）
venv/                       # Python 虚拟环境
workspace/                  # 用户工作空间
```

## 4. 启动与测试命令

```powershell
# 0. 如需重建虚拟环境并安装依赖
python -m venv venv
venv\Scripts\python.exe -m pip install -r requirements-app.txt

# 1. 在项目虚拟环境中启动（默认 FastAPI :8000，Tornado WS :8001）
venv\Scripts\python.exe app.py

# 2. 运行 v1.0 与 v1.1 全量自动化测试
venv\Scripts\python.exe -m pytest tests/test_app_v1_core.py tests/test_app_v11_advanced.py -v
```

## 5.1 公网同源运行合同

生产部署使用独立数据目录和独立运行单元。部署方可将 HTTP 端口设为回环 `18000`，保留 Tornado WebSocket 回环 `8001`，由现有公网 origin 将 `/ws/*` 反代到 `127.0.0.1:8001`，其余请求反代到 `127.0.0.1:18000`。旧后端端口和数据目录不由本包覆盖。

必须显式配置：

```text
APP_HOST=127.0.0.1
APP_PUBLIC_MODE=1
APP_PORT=18000
WS_PORT=8001
APP_STORAGE_DIR=/approved/private/app-data
APP_WORKSPACE_DIR=/approved/private/app-workspace
APP_ORIGINS=https://vision.example.com
WS_PUBLIC_BASE=wss://vision.example.com
SESSION_COOKIE_SECURE=1
WS_TOKEN_QUERY_ENABLED=0
APP_SECRET_KEY=<private persistent value>
DEFAULT_ADMIN_PASSWORD=<private strong value>
YOLO11N_WEIGHTS=/approved/private/models/yolo11n.pt
YOLO11L_WEIGHTS=/approved/private/models/yolo11l.pt
YUNET_MODEL=/approved/private/models/face_detection_yunet_2026may.onnx
```

`APP_ORIGINS` 是不带路径的精确 HTTP origin 列表；配置后 Tornado 只接受这些 Origin，未配置时仅允许 loopback 本地开发 Origin。`WS_PUBLIC_BASE` 只能是 `ws://` 或 `wss://` 基址。公网浏览器使用 HttpOnly `smuggling_session` Cookie 认证同源 WebSocket，不把 session token 放进 URL；生产必须关闭 query token 且不得将其记录在日志中。仅本地兼容模式可显式允许 query token 和原 WS 端口。公网模式拒绝缺失 Origin 的握手。Cookie 的 `Secure` 属性由 `SESSION_COOKIE_SECURE=1` 打开。

所有服务端渲染 HTML 响应都带每请求随机 CSP nonce：`script-src 'self' 'nonce-<request nonce>'`，不启用 `unsafe-inline` 或 `unsafe-eval`；必要的现有内联样式仍由 `style-src 'self' 'unsafe-inline'` 覆盖。Worker/反代保留该响应头，不要用较宽的 CSP 覆盖它。

公网状态适配使用 `GET /api/health`（登录保护不在此纯状态接口上）：返回 `status`, `release`, `system_name`, `ws_port` 和 `models`。`models.target_label` 是目标类别；`models.yunet` 含人脸模型状态；`models.mediapipe_ready` 为布尔值；`models.modes` 对 `static_image`、`video_file`、`lan_camera`、`flow` 分别返回 `tier`、`version_name`、`ready`、`reason`。`ready` 只表示该应用当前能确认的模型配置，不把缺失权重冒充就绪。认证接口是 `GET /api/auth/me`，不是 `/api/me`；它返回 `ws_port` 和配置的 `ws_public_base`。WebSocket 路由为 `/ws/office`、`/ws/screening`、`/ws/flow`、`/ws/big-screen`。

## 5. 权重准备与离线训练闭环

- 在 `data/weights/` 中放入对应权重文件：`yolo11n.pt`、`yolo11l.pt`、`face_detection_yunet_2026may.onnx`，或通过 `/admin/annotations` 上传自定义训练的「周sir」权重并按模式切换生效。
- 标注闭环：筛查命中/误报 → `/admin/annotations` 标注「周sir」或「确认误报」 → 导出 YOLO 训练集 ZIP → 离线训练得到新权重 → 登记并切换生效（不影响历史结果）。


## 6. 本次固定源码来源、初始化与打包边界

新应用来源是训练 Git `e7fc07cc7795b5464ea2d43d340ee2a50d637899` 的 `app.py`、`app/**`、`requirements-app.txt`、两份 app 测试与本文档。GitHub 的旧 `backend/**`、release/control helpers、五依赖和 SQLite 0004 能力均保留，不用训练旧 backend 覆盖。必要增量是同源 WS、精确 Origin、Secure Cookie、公网配置校验和 CSP nonce/有限 data-action 委托。前端仓仅镜像最终 static/templates，运行时以本仓 app 为准。

在部署方明确批准的独立运行目录中，用其独立 venv 的解释器执行 `python app.py`，同进程启动 FastAPI HTTP 和 Tornado WS；只执行 uvicorn 不会启动 Tornado。`APP_PUBLIC_MODE=1` 时要求非空私有 APP_SECRET_KEY、至少 24 字符的私有管理员 bootstrap 密码、HTTPS origin、匹配 WSS、Secure Cookie、query token 关闭、独立绝对 data/workspace 路径。路径需由部署方配置，不使用文档示例当批准。

新应用启动 `create_container` 会在新 `APP_STORAGE_DIR/app.sqlite3` 执行自己的 create_all 与 seed；它不是只读预检、不是旧 Alembic 0004 升级。不得指向旧 `.app-data` 或旧 DB。`APP_DB_PATH` 可覆盖 DB，生产应省略它让 DB 跟随新 storage；不要从旧 env 继承旧 DB 路径。数据、上传、workspace、密钥、模型、venv 不进源码包。

`requirements-app.txt` 是训练来源的最低依赖声明，不是可在已有 GPU 环境无界升级的生产锁。CPU CI 另用 requirements-ci：新增 Jinja2 3.1.6、Tornado 6.5.4、uvicorn 0.54.0；不安装 torch/ultralytics/mediapipe。部署方可只读复用已验 GPU 包并在独立 venv 补缺，现场 Tornado 6.6.2 与其余包仍须现场健康验证。不要直接 pip install -U 全清单。YOLO 延迟在任务推理时加载；仅存在非空权重和 ultralytics 即可能显示配置 ready，未证明内容类别、自训来源或真实推理。YuNet 同样需真实推理验收。缺周sir n/l 时保留未配置，不能把通用 n 权重当周sir模型。mediapipe 未安装不阻止 HTTP/WS 启动，状态反映 unavailable。

main 成功 check 后，旧 `backend-<SHA>-<run>-<attempt>` 三成员/35源码协议原样保留；另传独立 `app-<SHA>-<run>-<attempt>`，内含 app-source.tar、app-source.tar.sha256、app-release.json，14 天不覆盖。tar 来自同 SHA 的 git archive，仅 `.env.example`、app.py、完整 app/、requirements-app.txt、本文档；包含 Jinja/static。JSON 绑定 source_sha/repository/id/ref/event/run_id/run_attempt 与 tar SHA256，PAX comment 为精确源码 SHA。部署方核绑定、digest 和安全解包后才消费；旧 verifier 不负责验证这个独立 app 协议。PR pack skip 不能当真实 main pack 成功或生产验收。

验证命令：`python -m unittest discover -s tests -p 'test_app*.py' -v`、`node --test tests/test_app_public.mjs`；两套训练测试和公网回归仅临时 DB/假模型、假 LLM、合成视频、owned loopback Tornado，未验证训练权重、真实摄像头、HOME 或公网生产。严格 CSP 的动作回归执行真实 base/admin/workbench JS 的合成 DOM，未替代生产浏览器验收。
