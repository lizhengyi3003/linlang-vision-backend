# NP5：有界发现与惰性准备

本分支已同步 backend main `8096e2e84021280e2b1f937f81a784315d0ecf9e`。
本包仅新增 `home_release_discovery.py`、对应测试及本文档；没有 CLI、后台循环、
真实网络请求、凭据发现、候选磁盘输出或安装动作。旧 A/B/C1/C2/C3/C4/NP1/NP2、
workflow、应用五依赖和应用归档白名单保持原样。

## 受信输入及最小接口

`DiscoveryBindings` 必须由独立批准的受信调用方提供：固定自有 repo/full_name/id、
workflow id/path、main ref、外部批准 workflow Git blob、独立 installation/configuration
pin、显式允许的手动 actor 集合、配置生效/失效时间、成功 run 的最大新鲜期与制品数上限。
没有默认 HOME 根、token、配置文件路径或自动推断的批准值。

`SourceRequest` 显式提供完整 source SHA、run id、完整 attempt 和外部 request nonce。
本窄版本不新增“列出所有 workflow runs”的 API：调用方先明确选定 run，本模块只枚举
该精确 run 的制品。它检查**当前 main SHA 与选定 run 的当前完整 attempt 成功**，
不声称已经比较整个仓库的全部成功 run 或自动选择最新 run。若将来需要自动搜索 run，
必须另审发现策略及 C1 的固定 GET 路径，不在本包放宽传输器。

```python
session = DiscoverySession(
    trusted_bindings, explicit_source_request,
    store=trusted_discovery_state_provider,
    read_json=bounded_c1_readers.read_json,
    read_artifact=bounded_c1_readers.read_artifact,
    monotonic=trusted_monotonic_clock,
    now=trusted_utc_clock,
    cancelled=trusted_cancellation_check,
    total_timeout=remaining_budget,  # 0 < budget <= 120 seconds
)
try:
    discovered = session.discover()  # metadata only, no ZIP read
    prepared = session.prepare(discovered)  # same session/object, strict byte verification
finally:
    session.close()  # abandon pending discovery; never retry/refund a request
```

所有构造器、dataclass、configuration digest、claim token、测试 fixture 只表达数据和
接口；不认证操作者、不建立生产配置来源、不是人类授权/密钥机制，也不证明当前已安装。
callback 和模块必须从候选之外的受信安装 pins 组合。不得从候选 release.json、仓内默认值
或历史现场路径自行生成这些批准值。

## 发现与准备分别证明什么

`DiscoveredRelease` 是元数据观察，包含 Selection、configuration/request key、
观察/失效时间与精确 artifact metadata 指纹。它没有已核验 files，也不写候选目录。
发现只读固定 repo、main、workflow、精确 run、attempt 和至多100项的完整制品列表及
唯一 artifact by-id。列表 total_count 必须与实际项数一致并在显式较低上限内；重复
id/name、旧 `backend-<SHA>` 名称、过期、跨 repo/head repo、错误 run/attempt、非成功
或非 push/受批准 workflow_dispatch、未来/过旧时间、metadata 改变均拒绝。

同一运行可以同时生成后端和应用制品。发现与核验共用从受信请求计算的
`backend-<SHA>-<run_id>-<attempt>` 名称。只有 `app-…` 时拒绝准备，不替换后端包。

发现不能独自证明 workflow 内容 pin、job 完整性或 ZIP 正确；这些只在准备阶段由
旧 `verify_release.verify_release` 全量检查。`prepare` 只收本 session 返回的同一个
对象；反序列化的缓存、复制或外部构造的同值对象不能直接准备。配置/请求在 session 中
被替换也会失效。即使同对象尚新鲜，prepare 仍先重新读取全部发现元数据；离线或
错配不使用缓存、不回退到历史结果、不改选其它成功 run。

随后旧核验器从同一受信回调读取原始 bytes：核当前 main、外部 workflow blob pin、
同 run/attempt 的 check+pack 两 job、精确 ID/名称/expiry/digest、ZIP总字节 SHA256、
三普通成员、九字段 manifest、tar checksum/PAX/full tree/逐文件 Git blob。它的完整
末次 main/run/artifact 重查保留；本包之后再复查发现元数据、新鲜期、取消/预算及状态
归属，最后精确 ACK 成功才能返回 `PreparedRelease`。仅一次 ZIP 读取；无 sink 回调。
返回的 `verified.files` 是旧核心产生的原始惰性普通文件 bytes，不执行/import
settings/Alembic/run.sh 或任何候选源码。

`PreparedRelease.activation_authorized` 固定默认 false；返回准备结果不调用 C2、不消费
grant、不构造管理域排他证明、不触服务/current/unit。C2 activation_authorized=false
保持不变。GitHub 多次 API 读取不是原子快照，远端可在最后读取之后变化；准备结果更
不能当作未来激活许可。相邻阶段仍须在独立受信激活窗口/同锁内重核来源与现场条件。

## 有界性、并发与失败

注入 `DiscoveryStore` 的三个精确接口是 `claim(scope_key, configuration_key,
request_key) -> DiscoveryClaim`、`check(claim) -> bool`、`finish(claim, outcome) -> bool`。
它是受信状态边界，必须独立安装并证明以下合同；本包未交付生产状态 provider：

- 单一固定 repo/workflow/main scope 的原子排他 claim；旧未知/未决 claim 不能用新 nonce、
  新 session、另起路径或自动超时清空来绕开。configuration key 必须匹配独立批准配置。
- request key 绑定精确 SHA/run/attempt，**不包含可更换 nonce**；claim 即消费该请求。
  prepared、failed、abandoned 均不退款，不离线重放。同 run/attempt 即使换 nonce
  也拒绝。不同 run 的批准/单调选择策略仍属于受信调用方，不从无序哈希推断新旧。
- check 只接受实际已发、仍属同 scope/config/request/token 的 claim，观测失权不得靠
  token 相等或状态恢复重授。callback 内实际状态发生的未观测 A-B-A 不在本模块能力内。
- finish 必须精确比较 owner、保留历史并 ACK；异常或 ACK 不明保留未决/HOLD，不能删除
  旧 journal。失败收尾只释放自己的发现 claim，不是服务恢复写或控制 lease。

测试 provider 只在新 TemporaryDirectory 保留普通 JSON 事件并提供合成原子门，
不冒称生产 durable store、断电恢复或 NP1 operation store 已安装。NP1 的 store 接口
属于控制操作，不能直接拿它的 `capture_controls` 或任意 true guard 充当发现 claim。
后续人工组合/安装需单独提供适配和审核，当前不扩第四路径。

一个 session 共用一个有限 monotonic deadline（上限120秒），每个回调前后核取消、
配置有效期及 claim；wall/monotonic 倒退、NaN、错类型都拒绝。同步受信回调必须遵守
传入的剩余预算；本层不能硬抢占任意 Python 回调。C1 reader 仍拥有自己的总/请求预算，
组合方须保证不超过本 session 的剩余预算；默认 C1 网络 worker 既有硬停滞隔离不变。
没有 sleep、无限轮询、自动 retry、任务接管或异常后继续 prepare。

关闭和失败是不可复活的终态。外部 API、clock、cancel、claim/check 回调返回后，
须仍是同一个 operation phase 和原始已发 claim；None 或同值替换对象不能充当活 claim。
在 read 回调中调用 close 会只结算本次 abandoned，原 discover/prepare 续体不能再读 API
或返回成功。claim 回调内关闭但新 claim 尚未交回时，不猜归属或二次结算，未决留给 store。
这些检查是同步合作边界，不声称任意线程硬取消或原子 CAS。

所有异常只露固定 code；API/HTTP/JSON/OS 异常正文、URL、凭据都不透出。已知 callback
失败在本 session 内锁存，旧核心的异常清洗不会让已知取消/失权消失。失败时保留 primary
code，若状态收尾也失败，`state_release_failed=True` 单独标注，不以收尾错误覆盖 primary。
最终 finish ACK 若迟到/取消，已消费请求仍不退还，且不返回 prepared；安装方需保留
这种“状态可能已终结但调用未接受结果”的证据，不能据事件文本自动激活。
prepared 结算必须来自本次原 claim 的精确 True ACK；结算前分离活 claim，防止 close/
失败重入而重复 finish。ACK 与结果接受是两件事：ACK 后重新读取 timegate，严格小于
同一个选定 expiry（artifact/config/run-age 最早值，相等亦拒）；成功 prepared_at
采用这次 ACK 后的时间。即使已 ACK prepared，期间 close、期限越界或其它接受门失败
仍不交结果，不退款/重 claim/补写 failed ACK；原 ACK 记录与终态拒绝证据保留。

## 验证与未交付门

本包用合成 JSON、惰性35路径 Git tree/PAX/ZIP、假时钟、现有 C1 synthetic exchange
及真实私有临时文件做定向验证：metadata-only 与严格 prepared 类型隔离、并发 busy、
同 attempt 换 nonce 重放、离线/缓存、时间边界、wrong source/attempt/config、完整列表、
cancel/claim 丢失/ACK 不明、旧核心精确字节和 job/pin 拒绝。测试不连接真实 GitHub、
CF、D-Bus、HTTP 服务、HOME、DB、模型或 SSH；fixture token 不是凭据。

```sh
python -m unittest discover -s tests -p test_home_release_discovery.py -v
git diff --check
```

本地现有 Windows Python 3.14 可运行无第三方的定向套件；目标 Linux/Python3.12 的
证据以本 fixed-head 正常 hosted CI 实际日志为准，不用 skip 或旧资格组代替。
无依赖安装/更改，无第三方 import。应用 pack 仍排除本 helper，不扩原35文件白名单。

真实只读 credential/config 安装、DiscoveryStore provider、独立 issuer/grant/nonce、
管理域排他与 manager-wide witness、manual 组合、runtime/schema/一致 backup-set 与
非空恢复验证、0003→0004窗口、controller/timer/current/unit/服务激活均未由本包交付。
源码归档含0004不代表可迁移；代码回退不等于数据无损回退，不自动 downgrade。
