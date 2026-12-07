# 后端制品提升核验器（纯验证阶段）

本次 A 将纯核验库分支的 source 基线刷新到公开 backend main `0dd887aed272aedbaa216215898b002ff5bb2b3d`，延续两个公开源码仓方案。核心 `scripts/verify_release.py` 保持原已审提交 `8f54feb0507d779531860b1f9f8762e20715c3f1` 的 Git blob `613e5f0cb918077ea53c0a97d012366a47232470` 不变；本次只补测试与说明。它只证明一份固定来源制品在读取时符合策略，不主动下载真实制品、不激活应用、不恢复自动部署。相对此 main 不修改 workflow、deploy_home.py、业务、依赖、schema 或生产数据库；生产状态与升级仍由部署方另验。

## 入口与边界

`scripts/verify_release.py` 是可导入的标准库模块，没有网络客户端、token 读取、命令执行或 CLI 发布入口：

```python
verified = verify_release(
    Selection(source_sha, run_id, attempt, artifact_id, "sha256:" + selected_zip_digest),
    TrustedPolicy(workflow_blob_sha=locally_approved_workflow_blob,
                  manual_actors=frozenset({"lizhengyi3003"})),
    read_json=bounded_get_json_bytes,
    read_artifact=bounded_get_artifact_zip_bytes,
    now=trusted_utc_clock,
    emit_candidate=optional_isolated_candidate_sink,
)
```

`read_json` 接收模块生成的固定 `/repos/lizhengyi3003/linlang-vision-backend/...` 路径，仅返回对应 GitHub REST API 的 UTF-8 JSON **bytes**；`read_artifact` 只接收选定 artifact 的整数 ID，返回 ZIP bytes。两者均是后续需要实现的受信、限量、限时、GET-only 传输适配器，不能把候选 manifest 的 URL/endpoint 直接交给它们。适配器必须验证 HTTPS/TLS、HTTP 200、固定 API 主机、响应大小与超时；下载签名地址不转发 API Authorization。此次只有测试中的本地合成适配器。

模块不获取任何真实凭据。后续传输最小权限仍为仅选 backend 的 `Actions:read` 与 `Contents:read`，凭据只在部署侧受控 `0600` 文件/`0700` 父目录，本模块与测试不接触值。传输异常仅返回固定错误码，不能把响应正文、Authorization 或签名 URL带入错误输出。

`VerifiedRelease` 是 frozen dataclass，包含选定身份、payload SHA-256、本地批准 workflow blob、验证时间与排序后的 `(相对路径, bytes)` 元组。所有校验及最后一次 main/run/artifact 重查成功后才调用可选 sink 一次。默认无磁盘输出；sink 不返回部署成功状态，也不能执行文件。

sink 是受信磁盘边界：调用方必须独占一个新建、隔离、空的候选目录，拒绝已存在目标/符号链接与异常父目录、以 exclusive 普通文件写入并设定权限。禁止传入 current、生产 release 或原 checkout 作为输出。内核只交普通文件字节，不调用 `extractall`、不应用 tar/ZIP 的权限、所有者、链接或设备元数据。测试 sink 仅向 `TemporaryDirectory` 新子目录输出，退出后清理。

验证结果是读取时刻的快照，不能充当未来激活许可。GitHub API 没有把 main、run 和 artifact 多次读取变成原子事务。后续集成仍须在同一部署 flock 下、紧邻切换时重核当前 main 与候选，并保持失败不重放/人工暂停策略。

## 固定身份与受信 policy

- 源仓固定为 `lizhengyi3003/linlang-vision-backend`、repository id `1485550380`，同时核对仓库及 run 的 head_repository id/full_name。
- workflow 固定 id `442828060`、path `.github/workflows/backend.yml`、active；**只有 ID 不足以信任工作流**。候选提交的 Git tree 中对应 workflow blob 必须等于部署方离线审阅并保管的 `TrustedPolicy.workflow_blob_sha`。不从制品、候选代码或 API展示名自动产生 policy。
- 后续被批准的 workflow 必须在受信 hosted `pack` job 内从固定 Git SHA 打包，并让 `check` 与 `pack` 两个 job 在同一次完整 attempt 成功。打包命令须在已批准 workflow 中自包含，外部 action 固定到已审 immutable SHA。若后来改用仓库本地打包脚本/可复用工作流，必须额外固定其传递依赖；本版本不宣称只 pin 顶层 workflow 即审完任意调用图。
- 只接受 main 的 `push` 或 `workflow_dispatch`；手动事件的 actor 和 triggering_actor 都须在本地白名单。PR、fork、pull_request_target、workflow_run、同 SHA 的非 main run 均拒绝。
- 必须选择完整 SHA、正整数 run/attempt/artifact ID 与 `sha256:<64hex>` ZIP 摘要。整个 API run、指定 attempt 及最后重查的 run 均 completed/success 且 attempt 未变化。必需 jobs 在该 attempt 的 API下必须恰好是成功的 `check` 和 `pack`，run_id/run_attempt/head_sha 一致；部分重跑缺作业证据拒绝。

GitHub 官方 OpenAPI `job` 包含 `run_attempt` 字段但未将其列为必返字段；此版本在缺失、非整数（包括字符串/浮点数/布尔值/null）或跨 attempt 时拒绝，不从 artifact 名称、manifest、其它 job 或 latest 列表补齐。两个 job 都必须独立提供有效证据，失败发生在调用 artifact 字节读取器之前。

已存 2026-12-06 的真实 GET 证据：API version `2026-03-10`，run `47652428905` 的 run、`attempts/1`、`attempts/1/jobs` 均 HTTP200，job `146091280429` 当次含整数 `run_attempt=1`。官方 OpenAPI 固定提交 `b92256ce46b5b43d8b43e016c9a8158167a23b0a` 的 `job.required` 未列此字段。这只能证明该次响应实际可用，不能保证字段未来必返，也不是新 check+pack、真实重跑或完整下载验收；字段不再提供时应停止提升，不能降低拒绝原则。

## 新制品协议：当前旧制品明确不兼容

本 PR **没有让现有工作流产出新协议**。当前 `backend-<SHA>`、单 `check` job、无 `release.json` 的成功制品不兼容，本核验器应拒绝；不能为让旧 run 通过放宽合同。workflow 新协议要另行拿文件锁、审查与实施。

未来精确名称：`backend-<source_sha>-<run_id>-<run_attempt>`。ZIP 恰好包含下面三个普通文件，无目录、重名、链接、加密、未知压缩法或多余路径：

| 文件 | 内容 |
| --- | --- |
| `backend.tar` | 未压缩的 Git PAX tar，global `comment` 为完整 source SHA |
| `backend.tar.sha256` | 严格单行 `<tar_sha256>  backend.tar\n` |
| `release.json` | 下表全部字段，无其它字段/重复 key/非有限数字，UTF-8 JSON对象 |

| JSON 字段 | 值 |
| --- | --- |
| `schema` | 整数 `1`，不接受布尔值 |
| `repository` / `repository_id` | 固定源仓名与整数 `1485550380` |
| `workflow_id` / `workflow_path` | 整数 `442828060` 与固定路径 |
| `source_sha` | 选定完整 main SHA |
| `run_id` / `run_attempt` | 选定正整数 |
| `payload_sha256` | `backend.tar` 字节的 64 位小写 SHA-256 |

选择来源是受信操作者/后续提升器，不能把同 ZIP 内 checksum 当作来源证据。ZIP 的 SHA-256 要同时匹配 selection 与 GitHub artifact API 的 digest；tar checksum、manifest、PAX 只作为多层一致性检查。

按指定 run 列表核唯一 artifact 的 id/name，再按 ID读取；要求关联 repo/head repo/main/SHA/run 全匹配、未过期、创建/更新时间位于该完整 attempt 时间范围，结束输出前再核同一 API metadata 未变。GitHub artifact 对象没有独立可信 attempt 字段，因此绑定还依赖受信打包逻辑、attempt级 job、名称/manifest和时间门槛；不能凭manifest自称某attempt就接受。

API JSON 最大 4 MiB；ZIP/tar 最大 16 MiB，单源码文件最大 2 MiB，源码文件最多 512 个、tar成员最多1024。作业/制品列表最多100项，`total_count` 必须等于返回项数；Git tree最多10000项且 `truncated=false`。当前实现不自动翻页或接受截断，超过边界明确失败，由后续受信适配扩展并审查，不能丢项继续。

## 源码白名单与安全拆包

候选 commit 的完整 Git tree 由固定 SHA绑定。只允许普通 `100644`/`100755` blob：

- `backend/` 下 Python 源码。
- `migrations/env.py`、`migrations/script.py.mako`、`migrations/versions/` 下 Python 源码。
- 当前五个依赖文件。
- `runtime/dsh/{bridge.mjs,provider.mjs,tools.mjs,package.json,package-lock.json}`。
- `scripts/{run.sh,fetch_models.py,models.json,smoke.py}`、`alembic.ini`。

固定的依赖/运行时文件、`backend/{__init__.py,main.py}`、迁移入口及至少一个迁移版本必须存在。全部允许路径的 tar 文件集合须与 Git tree 完全一致；逐文件计算 Git blob id 与 API tree相符，不能只改 PAX SHA 冒充源码。路径必须规范相对ASCII路径，拒绝空/点/父目录、反斜杠、绝对路径、隐藏段、Windows设备名及大小写折叠重名。只接受预期目录与普通非 sparse 文件，拒绝 symlink/hardlink/设备、特殊权限、未知PAX元数据及超量文件。解析到所有字节且通过整包检查后才输出，不存在解到一半才发现坏文件而覆盖现代码的默认路径。

白名单中的 `run.sh`/迁移只是待验证源码字节，不被执行或导入。Git blob匹配不能检测源码中的业务漏洞或凭据，main合入审核和制品无运行数据/密钥的检查仍是上游责任。

### 分类 source 基线兼容

固定 main `0dd887a` 的 approved 应用源码路径集合有35文件，包含 `backend/personnel.py` 及 `migrations/versions/0004_personnel_classification.py`；两者已匹配原白名单，无须扩白名单或修改核心。35是该固定 tree 的观察值，不是永久协议数量。归档必须包含候选 tree 的完整允许集合；只要这两个文件在该 tree 中，缺任一个或 blob 字节不符均应拒绝，即使 tar checksum、manifest 和 ZIP digest 自洽。

A 的完整35路径夹具使用逐路径合成惰性字节、合成 Git blob/tree 与合成 run/job/ZIP，不读取或导入该 main 的业务实现。Python 候选字节带有执行即失败的内容，仅作为返回字节核对；仓内文档、测试、`.env.example` 和核验器自身不随应用候选输出。这个成功用例不冒充真实 main 制品已经通过新协议。

归档纳入0004只证明源码完整，不等于授权或兼容生产数据库升级。不得导入/执行候选 settings、Alembic 或 run.sh 来预检；run.sh 的隐式 migrate 不能用于承诺升级或旧源码回退。未来 transport/sink、受信 launcher/schema 检查、备份/激活/回退必须另锁另审；受信 HOME helper 也不因加入仓库就自动进入应用归档或获得执行许可。

## 明确留给下一阶段的工作

1. 新协议的 hosted打包工作流、同attempt真正的制品产出、本地受信workflow pin和完整新协议run验收。没有这些，当前核验器只能通过合成证据，不能恢复持续发布。
2. 有界 GET传输/凭据轮换及候选sink落盘，实际下载API的字段/压缩字节digest与网络失败行为在隔离集成阶段验证。不会把mock通过冒充真实下载成功。
3. 五依赖与生产基线 LF规范化比较；候选当前四份迁移与现场已验迁移集、只读实际 SQLite Alembic head 分开比较。此模块仅检查它们属于该SHA，不证明它们与HOME兼容；兼容守卫继续拒绝未经批准的新0004，不import候选settings、不加载Alembic Python、不接触DB。0004降级会丢分类/工号元数据，源码回退不代表数据无损回滚。
4. 受信本地launcher、同一 `$HOME/linlang-releases/.deploy.lock`、current/20-release.conf/单userunit、120秒精确release+API+face/objectready、失败源码回退和人工暂停/防旧候选重放。均仍由部署方下一阶段集成，不从此结果直接调用现 `deploy_home.py`。
5. 保持公开源码仓无生产runner授权的既有边界；不安装puller/timer、不注册runner、不改CF/BFM，不将main的 `0dd887a…` 描述为已上线。本次不做HOME复核，自动发布未因此恢复。

## 本包验证

本次 A 只定向运行新增 source/attempt 回归：

```powershell
python -m unittest discover -s tests -p test_verify_release.py -k source_refresh -v
```

原纯库完整命令仍是 `python -m unittest discover -s tests -p test_verify_release.py -v`；本次不在本地重复已绿的原24纯库或分类业务测试，更新 PR 后由现有 hosted CI 自动发现完整套件。

新增测试全部使用代码构造的固定 JSON/ZIP/tar/mock与临时输出目录，不读取token/真实账户/样本/SQLite，不启动GPU或服务，不请求GitHub API。成功路径和来源/attempt/摘要/过期/路径类型/大小上限/JSON错误/最终main漂移/输出失败均应覆盖。PR默认既有hosted Python3.12检查会自动发现这些测试，不改workflow。

依据：[GitHub run/attempt API](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run-attempt)、[attempt job API](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt)、[固定官方OpenAPI](https://raw.githubusercontent.com/github/rest-api-description/b92256ce46b5b43d8b43e016c9a8158167a23b0a/descriptions/api.github.com/api.github.com.json)、[artifact API](https://docs.github.com/en/rest/actions/artifacts)、[Python tarfile 提取边界](https://docs.python.org/3.12/library/tarfile.html#extraction-filters)。本模块不用提取过滤器替代业务路径/大小/来源检查，也没有默认真实文件提取。
