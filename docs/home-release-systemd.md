# C4b：单 user unit 的受信读取与保守控制原语

此包只有 `scripts/home_release_systemd.py`、对应测试和本文。它从已审
C4a `adfc54af10d2f252229583d75242116f4bb3e1dc` 叠加；该依赖现已普通合入
main `d39ef86db680032bfb45142baaadd02e3be7ab9c`。相对当前 main 仅三个新增路径；
相对历史 `60f5400` 则累计包含 C4a/C4b 六路径，不能把依赖差异冒称本包独立实现。

这是 source/mock 包，没有 CLI、安装器、生产配置、D-Bus 订阅器或现场发现。
导入和构造不执行 systemctl、不读真实 proc、不连接用户 bus/健康端点。
只有显式调用才发生 I/O。测试只用临时文件、可执行 stub、合成 proc 树和临时
127.0.0.1 端口；不读 HOME、真实数据库、凭据、模型或业务内容。

## 尚未交付的三个受信依赖

1. `lease_guard(scope, call) -> True` 必须检查仍持有同一真实 lease、锁 inode、
   scope、文件祖先和 C4a 的单调 HOLD 状态。`capture_controls` 不是 lease 证明。
   后续受信组合可以包装固定已审 C4a `_check` facet；本包不改 C4a，也不实现此组合。
2. `store.read(scope, call)` 返回同 lease 作用域的不可变 operation tuple；
   `store.commit(scope, call, old, new)` 必须在同锁下检查 old 并持久提交新值，
   包含所需 file/directory fsync 和精确 readback。它必须遵守传入 deadline。
   本包没有原生 store、磁盘格式或安装；测试内存 Store 不证明 durability。
3. `witness.arm(scope, call, intent, before)` 必须在命令前建立独立受信的、
   已开始监测且能证明排他的关联；`complete(..., before, after)` 必须证明本次
   nonce/operation/manager epoch/boot/unit/前后观察的精确因果关联、结清且没有
   coalescing。restart 的真实 job ID 来自该证明，不能猜。reload 不伪造 job ID。
   **真实 witness 生产器及安装尚未交付。** 本包不会从 exit0、active、相同 SHA、
   历史 snapshot 或候选 manifest 自造证明。没有 arm 时零控制命令；可能已有
   manager 副作用却缺完整 proof 时永久 HOLD。

这些是受信代码接口，不是 JSON/candidate 可以提供的插件。`UnitBindings`、
`Armed`、`Correlation`、构造器和合成 fixture **都不是**认证机制、人类批准、
窗口授权、可信安装证明或生产 ready。外部安装者必须独立批准和 pin 控制源码、
工具/配置/解释器、平台能力与 witness 来源；本包不引入这种授权机制。

## 显式 bindings 与支持的窄 profile

`UnitBindings` 必须匹配 C3 Scope 的 installation/control SHA，显式给出
platform digest、当前 UID、祖先策略、用户 bus socket/proc 根的 dev/inode/uid/mode，
systemctl/busctl/bash/launcher/解释器/主 unit fragment 和静态 drop-in 的完整文件
pins，以及精确 manager unique bus owner、boot ID、cgroup、Restart policy、
drop-in 有序集合、baseline/candidate LaunchSpec。没有 HOME 默认路径或从环境推断
批准。祖先仅接受 C4a 的 root/当前 UID 不可由其它 UID 写策略；需要的 root-owned
sticky 临时目录必须逐路径/inode 显式 pin，不能把任意 /tmp 前缀全部放行。

支持一个固定 `linlang-vision.service` user unit、单 ExecStart、单 PID/IPv4
127.0.0.1:8000 listener、cgroup v2 和可被固定 JSON profile 解析的平台。
不支持的签名/字段/活动 job/平台/单位配置拒绝。主 fragment 和所有静态配置都
受 hash/inode pin；managed `20-release.conf` 内容与 Scope SHA 必须精确等于 renderer：
无引号绝对 `WorkingDirectory=<current>`，清空旧 ExecStart 后使用受信 bash `-p`、
固定 C2 launcher、显式 runtime/app/SHA/public 参数。legacy 启动方式不能默认视为
managed no-migrate baseline；需要后续独立证明/迁移窗口。

控制侧 pin 不得位于候选 app 下。实际 interpreter `/proc/PID/exe` 要匹配已批准
真实目标；uvicorn argv 按 C2 固定原语独立生成，含 loopback8000、单 worker、
固定 WS 限量、proxy-headers/forwarded127.0.0.1。Loaded 的 exec digest 由实际读取
的 control argv 比对批准模板后生成，Running 从真实 proc argv/cwd/exe 独立判定，
不靠 Environment、settings、Alembic 或 run.sh 求值。应用真正启动仍有既有 DML/WAL；
不是只读预检。C2 `activation_authorized` 永远 false，本包不改它或 C3/C4a。

2026-12-07 的一次脱敏现场记录只说明旧 release `7c7d89e` 在服；runtime/version、
live WAL schema/一致 backup-set、非空隔离恢复和安装配置仍需各自证据。本包既不补
现场探针，也不把旧路径/构造对象当新批准。0003→0004、依赖/迁移变化仍受独立维护
窗口和原兼容 guard；没有 DB/迁移/downgrade/备份代码。

## 固定客户端与类型化观察

`PinnedClient` 只允许两个控制调用：

```text
<pinned-systemctl> --user --no-ask-password --no-pager daemon-reload
<pinned-systemctl> --user --no-ask-password --no-pager --job-mode=fail restart linlang-vision.service
```

不使用 `--wait`（它等待服务终止）、`--no-block`、任意 unit、shell、CancelJob、
CancelAll 或任意设置命令。`job-mode=fail` 是额外约束，不等于没有 coalescing 的
归属证明。执行前重核文件 pins 和 user-bus socket/private0700 父目录；无继承的
HOME、PATH、LD/PYTHON/BASH/代理变量，只有显式 LANG/LC_ALL/user bus 地址和 runtime dir。
subprocess `shell=False/close_fds=True/start_new_session=True`，不传 lease fd。
stdout+stderr 合计上限64KiB；失败仅固定 code，不打印原始错误/环境/属性值。

固定 busctl 只取 manager owner/UID 和列明的 Unit/Service 属性，不取 GetAll 或
Environment。`ManagerReader` 严格解析每行 property subtree JSON 的 `type/data`，
拒绝重复键、非有限数字、错型、未知形状。它在前后核相同 unique owner/UID；检查
InvocationID、Job(uo)、ExecStart `a(sasbttttuii)` 的单命令/非 ignore-failure。
HOME 是否支持该工具/JSON profile 尚无本包现场证明。

`ProcReader` 只沿显式 pin 的 proc 根 NOFOLLOW 读取限量 stat/status/cmdline/cgroup、
exe/cwd/fd link、boot ID 和 tcp 表。前后核 start_ticks/boot，关联 manager MainPID、
四 UID、解释器、cgroup、实际 argv/cwd，以及唯一进程拥有的 loopback8000 listener。
拒绝 wildcard/IPv6/重复 listener、错 PID/UID/boot/argv 和 symlink 数据文件。
这是有限观察，不是跨 manager/proc/fs 原子快照或同 UID 攻击隔离。

## C3 facets 与控制顺序

`UnitPorts` 仅实现 C3 的 `inspect/reload/restart/health` 四个 facet；不是完整 ports
或可激活命令。未来可信 composition 还要组合 C4a、C2、窗口授权/consume/record 等，
并把 C4a full-native guard 绑定到这些受信读取。不能将 candidate 代码作为 callback。
同一实例仅在同一独占 lease 内同步调用，不支持跨线程或 callback 重入；未来组合器须
序列化调用，并与 manual/timer 共用 C4a 锁。store/witness 必须检查同一个操作作用域。

首次读取必须完整匹配 Scope baseline。之后 current/drop-in 可按 C4a 已证归属变化，
但 manager Loaded、当前 invocation/启动上下文必须匹配本实例目前唯一已证状态。
观察到 foreign 或 unknown 后锁存 HOLD；旧 A→B→A snapshot 不恢复控制权。

每个控制操作顺序固定：

1. 绝对 deadline/取消/scope/transaction 核验；真实 checked lease；store 必须等于
   本实例已确认的 tuple；双 manager/proc/controls 稳定观察和配置 pins。
2. exact `expected_native`、目标 current/drop-in/Loaded 检查。restart 必须先有
   对应的 checked reload。正向与 recovery 各自固定传入的共享 deadline，不能逐次延长。
3. 独立 witness arm；持久 intent + readback；再重核原观察和 checked guard。
4. 固定同步命令。任何异常、非0、超时、取消或未知效果均 HOLD。即使自认为是
   before-effect 错误也不猜“安全无副作用”；不会再发恢复/reload/restart 命令。
5. 读取精确 after。reload 必须保持同进程 identity；restart 必须有新 InvocationID
   和新(pid,start_ticks)，即使 source SHA 相同也不能跳过。Loaded 与 Running 分别匹配。
6. 独立 complete proof 精确关联 nonce、armed、前后 digest、manager/boot/unit/action，
   settled/exclusive=true、coalesced=false；再核 after 未被接管。
7. 持久 settled receipt + readback 后，才把新 invocation 归属交给本事务。

本 profile 要求控制后能读到稳定 active/running 且 listener 存在；若启动尚未到该
状态，保守 HOLD，**不**把 Type=simple/start/active 充当 ready，也不猜重试重启。
当前没有实际 witness/组合器，所以成功 fixture 不是生产启动时序可用性证明。
scope/事务 store 全新实例不重建旧 receipt 的控制权；非空旧 epoch（含 settled）
需另包可信人工 reconciliation/留存，不自动清除/恢复或重放。

## Deadline、健康、失败和永久 HOLD

所有客户端/读取/健康与 trusted callbacks 共用 Call 的单调绝对 deadline，最多剩余
120秒；不按 port/poll/重试重置时钟。C3 外层仍持有自己的整体120秒门。前后时间/
取消检查不可能硬抢占恶意 Python callback；这些 callback 必须可信且有界。
CLI 超时只杀本次客户端进程并至多额外0.2秒 reap；不杀服务/manager，不意味着
manager job 被取消。控制侧不确定后保存 uncertain；若保存失败，先前 durable intent
保留为重启后的 HOLD 依据。本实例 HOLD 永不清除，后续不发任何控制写。
lease 的 finally 释放由外层 C4a/C3 负责，不是恢复服务控制权。

取消后本 facet 不提供自动 rollback 的豁免：它会拒绝被取消的调用并锁存 HOLD。
C3 合成 state-machine 的 recovery 路径不能被外推为本 native profile 在不确定时
可自动恢复。只有本次操作完整 settled 且仍精确 owned、窗口允许 recovery 时，
外层 C3 正常 rollback 的新 reload/restart 才可能通过。恢复也需要新 invocation，
不能按 SHA 相等跳过启动上下文。无 CancelAll、旧 job ID 推算或“kill 等于 cancel”。

`LoopbackHealth` 显式 numeric127.0.0.1，生产 facet 固定8000；无 DNS/proxy/redirect、
cookie/凭据、外部 URL 或 TLS 改动。测试直接 helper 可用临时 loopback端口。固定 GET
`/_internal/health`，200、JSON content-type、严格 Content-Length≤4096、header≤8192；
拒绝 chunking/compression/set-cookie/重复头/重复 JSON 键及当前响应缓冲中的多余字节。
无重试，所有 socket 等待在同一 deadline 内。普通只读 HTTP 不可用可返回 unavailable
供 C3 有界 poll；本机归属未知或 deadline/cancel 不可当 transient ready。
健康前后必须是同一 Native/invocation/process；精确 release + api/face/object 三者 ready
才返回 ready，camera offline 不阻断。不会把本文的 source 测试解释为真实双模型验收。

## 未实现与下一关

本包无 installer、真实 witness/store、manual nonce/discovery、token、timer、持久
crash reconciliation、current/drop-in 安装切换、DB/0004、服务安装或实际部署。
不声称多文件 CAS、断电自动恢复、同 UID 隔离、硬取消或跨资源原子观察。file pins
与双读只能约束观察到的变化，未观察到的 A-B-A 无法靠轮询证明；可信 witness 不能省。
后续必须独立 pin 这类控制 helper，仍不进入35应用文件白名单；生产窗口/backup/schema/
运行时批准与 C2 compatibility 是不同对象。source/CI 通过不恢复自动部署。

可重复的本包 Linux 定向检查（使用既有解释器，不安装依赖）：

```sh
python3 -m unittest discover -s tests -p test_home_release_systemd.py -v
```

参考官方语义（固定 profile 仍需现场工具版本支持，不默认 latest 可用）：

- [systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)：Type=simple/start 不是应用 ready。
- [systemctl](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html)：同步 job、job-mode 与 wait。
- [systemd D-Bus API](https://www.freedesktop.org/software/systemd/man/latest/org.freedesktop.systemd1.html)：Unit/Service typed properties。
- [busctl](https://www.freedesktop.org/software/systemd/man/latest/busctl.html)：固定属性读取/JSON。
- [flock](https://man7.org/linux/man-pages/man2/flock.2.html)：fork/exec fd 继承不等于新 lease；本客户端不传 lease fd。
