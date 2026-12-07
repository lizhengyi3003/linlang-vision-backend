# HOME 受信发布控制侧源码（C1 / C2）

C1 I/O 已在 backend `8c47101216d5751dd16738831a16e3f2d8fb3570` 合入；
本文保留已审 C1 契约，C2 仅增加纯兼容 policy 与固定 no-migrate launcher 原语。
C2 为独立待审 source 包，不是安装、迁移或恢复自动发布的指令。

## 范围和信任来源

稳态设计是自有 GitHub hosted check/pack → HOME 主动 HTTPS 读取受信制品，
不要求用户电脑在线，不依赖 UU/2222，不新增公网 SSH 或源码仓 self-hosted runner。
C1 不连接 HOME、不接真实 token、不下载真实候选，也不修改 workflow/producer/
verifier、业务/schema 或应用白名单。B producer 已独立合入并完成一次真制品核验；
该历史 source 证据不表示任何 HOME runtime/schema、C1 安装或 C2 激活已获批准。

这三个文件及核验库属于**受信控制侧**，以后须从明确批准的控制源码 SHA 单独 pin/
安装；不能由待部署应用归档自行提供/更新其核验器。`home_release_*` 不在应用 tar
白名单，C1 不放宽白名单、不接受旧协议、不填造缺失 job.run_attempt。
源码 owner/main 和本地受信控制源码是信任根；字节一致不证明源码无漏洞或无秘密。
未来受信入口必须在应用候选目录之外启动并固定控制代码的导入路径，不能让候选 CWD/
PYTHONPATH 提供同名 `scripts` 包替换核验器；这是后续安装/入口审查的必要条件。

## 调用接口（示意，当前不要用于生产）

```python
from scripts.home_release_io import GitHubReaders, ExclusiveCandidateSink
from scripts.verify_release import verify_release

# token 由未来受信调用者以既有安全方式显式传入；C1 不读取 env/密钥文件。
# 下列调用放在受信入口的 main 函数中，并用 if __name__ == "__main__" 保护。
readers = GitHubReaders(token, total_timeout=60, request_timeout=15)
sink = ExclusiveCandidateSink(preexisting_private_parent)
verified = verify_release(
    selection, trusted_policy,
    read_json=readers.read_json, read_artifact=readers.read_artifact,
    now=utc_clock, emit_candidate=sink,
)
# 只有核验过的普通文件被写出；到此仍没有激活、安装、迁移或启动应用。
```

`read_json` 接受已审库实际使用的**固定相对 API 路径**
`/repos/lizhengyi3003/linlang-vision-backend/...`，返回 bytes，由原库 strict_json 解析。
仅允许本仓 root/main ref、固定 workflow442828060、整数 run/attempt/artifact、
指定 jobs/artifacts 完整列表查询以及精确 Git commit/tree；不接受任意 URL、其它仓、
编码/非规范路径、任意 query、写入端点或自动分页。核验库仍负责身份、时间、完整列表、
摘要、main/run/attempt/tree/workflow pin 和 archive 语义。

`read_artifact` 只接受正整数 ID。API 返回直接 ZIP200，或一次302到严格 HTTPS
`productionresultssa[0-9]+.blob.core.windows.net`，才继续读取。其它状态/域名/显式端口/
userinfo/fragment/第二次跳转一概拒绝；未来 GitHub 改下载域需另审，不自动扩域。
跳转构造全新头集合，不传 GitHub Authorization/Cookie/API header，也不记录签名 URL。

## TLS、大小、截止和失败

- 真实请求仅 HTTPS GET，`ssl.create_default_context()` 保留链和主机名校验；
  不读代理环境、不带浏览器 Cookie、不解挑战、不允许不安全 TLS 回退。
- API版本显式为2026-03-10；这不是当前生产已实测的声明。JSON上限4MiB、ZIP上限
  16MiB，均限制实际 bytes，不只信 Content-Length；声明长度和实际长度不符、
  CL/TE歧义、压缩编码、错Content-Type/状态或重复关键头均拒绝。严格JSON/ZIP摘要仍由原库核。
- 聚合响应头上限64KiB。标准库自身先有固定行长/头数边界，解析可能先分配至其更宽
  上限，再应用本模块聚合上限；解析处于一次性 worker，不声称在每字节分配前就强制64KiB。
- 所有回调共享一个单调总deadline，每次调用另有不超过剩余预算的deadline；不重试。
  成功字节必须在deadline前。默认真实网络在spawn子进程内进行，父进程等待到期即终止，
  因而DNS、慢头、慢body不会靠每次socket新timeout无限延长可接受响应。
- 超时不接受迟到成功；终止/kill后的清理另最多两个0.25s join，且受OS调度影响。
  这是明确的清理余量，**不宣称60s是包括OS清理的硬实时端到端上限**。控制器应预留余量。
- token经multiprocessing私有引导管道进入受信worker，不写文件/argv；临时目录仅存有限
  响应body和固定错误码，结束后清理，不是应用候选输出。未来调用方应使用main guard，
  且仅传入本仓 Actions/Contents 读取所需凭据。不要在真实激活进程中隐式继承模型秘密。
- `exchange`/`clock` 是受信合成测试注入 seam；任意自定义阻塞exchange不由本模块强杀，
  不可拿mock通过证明自定义真实transport可取消。生产默认worker才具有上述stall隔离。
- 错误只暴露 `ReleaseIOError` 的固定code，不转送HTTP body、Location、token或OS错误文本。

## Exclusive candidate sink

仅Linux/POSIX，缺O_NOFOLLOW/O_DIRECTORY/dir_fd则拒绝；Windows不做弱降级。
父目录须已存在、为当前UID拥有且mode0700，每层祖先用目录FD和no-follow打开，
不自动创建或规范化跨越符号链接。候选目录名由已验Selection的SHA/run/attempt/artifact组成，
`mkdir`必须独占成功。既有目录、文件或链接都不复用、不覆盖、不自动删除。

回调必须接收真正 `VerifiedRelease` 类型，重新防御检查普通文件bytes、允许路径、
大小/成员/大小写重复。只新建0700目录和O_EXCL/O_NOFOLLOW的0600普通文件，循环处理短写，
fsync文件/目录，收口核祖先路径、目录和全部文件命名入口与已打开inode关系及权限；
不解tar、不建链接/设备、不执行代码。
并发同一Selection只允许一个成功。输出可包含0004源码字节，**不表示获准运行迁移**。

返回路径仅表示这一次sink完整完成。失败可能留下私有不完整目录，永不作为成功结果返回，
后续同名仍拒绝；不能把目录存在当ready，不自动递归清理未知目标。仅在未来独立人工核实
所有权后处理残留。描述符/no-follow检查不构成对同Linux UID恶意进程的强隔离，
同UID仍是既有信任边界；C1不声称建立了容器、第二账号或主机隔离。

## 仍未实施／禁止由本包隐含执行

- HOME transport真网验收、凭据保管/注册、trusted sink实际落盘及单一提升控制器安装。
- C2 policy/launcher 的现场证据、受信安装和实际调用仍未实施；其源码边界见下文。
  flock/current/20-release.conf/单unit切换、120s精确release/API/双模型ready及源码失败回退仍属后续。
- 新backup-set的SQLite/WAL一致性、图片/.env/独立密钥关联及隔离恢复；现场五依赖/schema
  仍UNKNOWN。0004须单独停写/迁移窗口，downgrade丢分类元数据，源码回退不等于无损数据回退。
- timer、自动轮询提升、恢复自动发布、UU连接或开放公网SSH。原运行服务保持。

## 只用合成数据的验证

```sh
python -m unittest discover -s tests -p test_home_release_io.py -v
```

测试覆盖固定路径/凭据域、受控redirect、TLS默认校验、实际字节/头/帧限量、共享总预算、
真实spawn worker的合成成功/卡死/错误清理、临时私有目录竞态/链接/权限/失败残留，
以及原已审核验器到新reader/sink的合成接口。无真实key、网络制品、HOME、模型或DB迁移。
POSIX sink测试在Windows明确skip，Linux hosted/WSL才是完整sink证据；不要拿skip报全通过。

参考：Python3.12 `http.client`/`os.open`/multiprocessing官方文档，GitHub Actions artifacts REST文档。

## C2 纯 policy：显式批准信息与现场 UNKNOWN

新增 `scripts/home_release_policy.py` 和其定向测试；不调用 C1 网络或 sink，
不 import/执行候选 settings、Alembic、run.sh，不读 .env、口令、业务行或模型。
policy 无 CLI、默认根目录或默认数据库路径，不扫描当前机器。下述对象均由未来受信
控制方从候选之外构造；dataclass 类型/布尔字段本身不认证来源，候选不得自报这些批准值。

- `RuntimeApproval`：外部批准的精确 candidate SHA、已批准 runtime source SHA、五依赖
  和完整迁移字节、单一 schema head/schema metadata fingerprint、明确批准的 direct
  entrypoint 契约及五个 startup 文件 SHA256。不能从 release.json/候选自动授予 pin。
- `RuntimeEvidence`：受信方独立观察的五依赖、迁移字节、runtime source SHA、时间与
  evidence ID。只拿批准清单而缺实际观察不能放行。runtime/venv 根、实际 unit argv/env
  名集合在本轮均 **UNKNOWN**，历史个人路径不是默认值，也不是本轮批准数据。
- `SchemaEvidence`：同一受信 evidence ID 对应的独立一致/静止快照、单 head、schema
  fingerprint 和读取时间。与 runtime 不关联、未来时间或超过 30 秒的证据均拒绝。
- `assess_release(VerifiedRelease, approval=..., runtime=..., schema=..., now=...)`：
  完全纯读取/解析输入字节；兼容只返回 `source_compatible_only`，
  `activation_authorized` 永远为 false。它不是未来激活许可，也不保留/执行决定。

五依赖精确为 requirements.txt、requirements-gpu.txt、requirements-vm.lock、
runtime/dsh/package.json、runtime/dsh/package-lock.json。比较原始 bytes，**不做 LF
归一化**。迁移比较包含全部 versions/*.py 以及 alembic.ini、migrations/env.py 和
migrations/script.py.mako；只 AST 解析单线元数据，不 import 文件、不调用 Alembic。
声明子集要求 revision/down_revision/branch_labels/depends_on 四名各出现一次，且仅接受
顶层单目标 Name = 字符串或 None 的 Constant 字面量；缺名、链式/解构、AnnAssign、
AugAssign、删除、条件/循环/异常/match、全局映射写入、调用等不支持形式一律 metadata 拒绝，
不会默默跳过。其它模块顶层仅允许首个 docstring、规范 from alembic import op / import
sqlalchemy as sa，以及无参/无注解/无装饰器/无类型参数且不重复的 upgrade/downgrade 普通定义；
函数体不执行，定义时表达式和其它未知语句拒绝。仅此确定子集参与单线图校验；多 head、
缺父、环、重复/动态 revision 与分支依赖仍拒绝，绝不声称解释任意 Python 最终模块状态。
新/删/改迁移或支持文件要求独立迁移窗口；0003 runtime 对含 0004 的完整归档仍拒绝。
不能以归档完整、fresh fixture 或 source main 已含 0004 推定已准许数据库升级。

startup 契约 `direct-uvicorn-no-alembic-v1` 也必须外部审查批准，不能靠字符串或 AST
自动证明任意应用无 DDL。固定 8c 的已读来源：scripts/run.sh:5 先调用 CLI migrate；
backend/cli.py:18-23 执行 Alembic upgrade；backend/main.py:15-23 的 direct lifespan
调用 Runtime.start，backend/runtime.py:94-100 会恢复 TemplateJob 状态（既有 **DML**）；
backend/db.py:31-35 的连接钩子设 WAL 等 PRAGMA。直接 uvicorn 绕过 CLI 迁移，但
**实际应用启动不是只读预检**，仍有既有恢复写入、WAL 设置和后台任务。未知/改动的
startup 字节没有明确独立批准 pin 时拒绝，不能运行一次候选来“证明安全”。

## C2 SQLite：支持范围和明确拒绝

`inspect_schema(Path, evidence_id=..., quiescent_snapshot=True, timeout=...)` 仅接受
由受信调用方**独立确认来源、关联、一致性和静止状态**的 rollback-journal 快照。
候选声明、文件存在、仅无 sidecar 或传 true 都不是这种确认的证明；默认未确认即拒绝。
快照取得/备份/格式转换、live WAL reader 与生产文件映射均不在本包，本函数不会创建它们。

- 仅 Linux/POSIX，绝对规范路径、无 symlink/hardlink；先只读 100 字节 SQLite header。
  WAL 格式一律 `sqlite_wal_requires_snapshot`；任何 -wal/-shm/-journal 一律拒绝，
  不打开其 SQLite connection、不 checkpoint、不恢复/合并 journal。
- 支持范围内使用固定 URI `mode=ro&cache=private`、query_only、trusted_schema=OFF、
  有限 BEGIN/ROLLBACK 事务；authorizer 只允许 sqlite_schema 元数据及 alembic_version
  的 version_num，不允许业务表读取、函数、DDL/DML、ATTACH 或其它 PRAGMA。
- 限制 schema 行数/字节、SQL 长度、ATTACH 数量，busy timeout 为 0.01—1 秒，VM
  progress deadline；后查路径/inode/size/mtime/ctime 和 sidecar。异常只给固定错误码，
  不转发 SQLite/路径/SQL/OS 异常内容。文件锁等待有界，OS 文件 I/O 与调度不是硬实时保证。
- **不声称零 OS 元数据副作用**：读文件可能更新 atime，SQLite 会获取读锁；路径复核不
  构成对同 UID 的强隔离，也不能使仍在变化的文件变静止。受信快照/未来共享锁前置仍必要。
  本包以临时夹具证明支持路径下 DB/sidecar payload 不变，不把它外推为任意 live DB 的保证。
- mode=ro/query_only 不能自动证明 WAL sidecar 无变化。测试含原生只读连接创建 sidecar
  的临时反例，以及未 checkpoint 的已提交 revision 位于 WAL 时 policy 在 connect 前拒绝、
  主 DB/WAL/SHM payload 不变。**从不使用 immutable 或 nolock 跳锁/变更检测**。

官方依据：[SQLite WAL只读条件](https://sqlite.org/wal.html#read_only_databases)、
[SQLite URI/immutable限制](https://sqlite.org/uri.html)、
[Python3.12 sqlite3连接、authorizer和progress API](https://docs.python.org/3.12/library/sqlite3.html)。
未使用 Python3.15-only API；本地 Linux 与实际 hosted Python3.12 结果分开记录。

## C2 固定 launcher：原语而非提升器

`scripts/home_release_launcher.sh` 未来只能作为候选目录外单独批准/pin 的受信控制文件。
未来调用形式为 `/bin/bash -p <trusted-launcher> <trusted-runtime> <approved-candidate>
<approved-SHA> <public-mode> <approved-origins>`；本段不是现在运行/安装的指令。
五个值必须来自未来受信控制方的明确批准字段，不能由候选提供；没有 HOME 默认路径。

仅接受独立、规范的绝对 runtime/candidate 目录和精确 SHA，public mode 必须显式 1、
origins 非空；无任何附加启动 argv。解释器固定为受信 runtime 下 .venv/bin/python，
`-I -m uvicorn backend.main:app --app-dir <candidate>`；回环127.0.0.1:8000、单 worker、
ws限额/队列/graceful、proxy-headers/forwarded-allow-ips=127.0.0.1/no-access-log 与固定源契约一致。
不 pip/npm、不跑 run.sh/CLI/Alembic，不在控制侧 import settings，不 eval 输入或转储环境。
应用实际启动时自身会 import settings/读取已批准 .env，这是应用执行阶段，不是受信预检。

通过绝对 /usr/bin/env -i 只传固定 PATH/LANG 和显式 APP_DATA_DIR/APP_MODEL_DIR/
DSH_NODE/APP_RELEASE_SHA/APP_PUBLIC_MODE/APP_ORIGINS，清除可注入的继承 PYTHON*/
UVICORN*/NODE_OPTIONS/LD_* 等；列出的值不是秘密，不转发任意应用环境或凭据到 argv。
服务端其它 GPU/runtime env 的必要性仍 UNKNOWN；本模板和合成 stub **不授予现场可用性**，
未来需独立确认兼容，不暗中扩大 allowlist。-p 忽略 BASH_ENV/导出函数，但受信父进程本身
（尤其启动 bash 前的 dynamic-loader 环境）、runtime/interpreter 所有权及候选落盘完整性
仍是外部信任前置；本脚本不是沙箱、签名验证器或授权控制器，不读取 PolicyDecision。

临时可执行 stub 检查实际 argv/env/CWD/原退出码和 shell 注入拒绝，不启动真实
uvicorn/app/model。未来 same-flock 下重核全部证据、current/20-release.conf/单 user unit、
120s精确 release+API+face/object ready 与失败源码回退仍须另审/另窗口实现。
源码回退不等于数据无损回退；0004 downgrade 会丢分类/工号元数据。本包不提供备份、
迁移、恢复、flock/current/unit 切换、token/timer 或自动发布。

## C2 定向合成验证

分别执行 unittest discover 的 test_home_release_policy.py、test_home_release_launcher.py，
以及 bash -n；只用临时 SQLite、惰性 bytes 与伪 runtime/stub。Windows 的 POSIX skip
不能算 Linux通过；已有123+DSH8在 PR 正常 hosted CI 自然运行，不为本包重跑业务/模型。
C2与C1一样是控制侧源码，不扩35文件应用 tar 白名单；冻结PR/CI结果另交，不据测试合入或部署。
