# NP2：受信 D-Bus transport 与因果 witness 的 source 接口

本包只有 `scripts/home_release_dbus.py`、对应新测试、本文及
`requirements-release-control.lock`。基线是已含 NP1 的 main
`268315c80253522afadbba357af91de422ae5233`；不改 C4a/C4b/NP1、业务、schema、
应用五依赖、CI 或35文件应用包。control helpers 和 control lock 不进入 app tar。
没有 CLI、安装、发现、timer、人工 grant、管理域排他能力生产器或 HOME 默认值。

## G0：先有独立管理域能力，再导入/构造连接

`Provider` 接受现有 C4b `UnitBindings`、真实 NP1 `_CheckedLease` 与同实例关联的
`OperationStore`。fake guard、`capture_controls`、另一 lease 的 store 均拒绝。
构造本身不分配连接；模块导入不导入 `dbus_fast`。

外部受信 `domain` 必须提供三个有界同步代码接口：

```python
authorize(scope, call, bindings) -> DomainEvidence
check(scope, call, evidence) -> True
settle(scope, call, evidence, causal) -> Settlement
```

它们必须来自独立批准、pin 并安装的控制代码，不能是候选数据/插件。当前仓库没有
真实管理域能力生产器。`DomainEvidence`/`Settlement`、其构造器、proof_id 和测试
fake **不认证人类、凭据或排他能力**；代码无法凭一个 Python 数据对象完成认证。
受信调用者必须独立验证能力来源、有效期、事务/scope/platform、manager unique owner、
UID、boot/epoch、idle 前置状态和整个控制作用域，再使此接口可用。错误安装一个
总 True 的 domain callback 不在本模块能提供的隔离边界内。

每一步重核同一真实 lease/NP1、单调 deadline、取消和独立 domain.check。
缺失/过期/范围不足/epoch不同或失权均永久 HOLD；恢复旧值不复授。
**G0 不满足时零第三方 import、零连接 factory、零 arm 成功、零控制派发。**
manager-wide `Manager.Reload` 除 unit-exclusive 以外，必须另有
`manager_reload_exclusive=True`，证明覆盖该管理域全部 Reload 效果；只有 unit 锁
不够。该能力当前 UNKNOWN，因此没有可直接运行的生产组合。

## G1–G3：精确客户端、单 session 与有界监测

使用固定显式 `unix:path=<approved bus NodePin.path>`，沿 C4b 祖先策略核 socket
dev/inode/uid/mode，不读取环境 DBUS 地址。默认 `FastTransport` 只在 G0 后懒加载
精确 dbus-fast5.2.0；禁 FD 协商，连接后核 SO_PEERCRED UID。取 Broker 的
GetNameOwner 和 GetConnectionUnixUser，必须匹配外部已批的 owner/UID。
boot 身份来自独立 domain 与 C4b typed process observation，不通过环境猜测。

固定 AddMatch 两条（Manager signals 与该 manager 的 NameOwnerChanged）以及
Manager.Subscribe 全部 ACK 后才返回 Armed；不用 Monitor、eavesdrop、动态
introspection、任意 unit/方法/endpoint 或 FD passing。一个实例只有一个会话，
不在断线后重连。默认适配器的 owned 后台事件循环持续读取，避免在 NP1 fsync
期间停止监测；调用方本身必须在同一 PID/thread 中串行使用。

factory 返回后、open 前与 serial 准备返回后、exchange 前，均再核同一 Call 的
预算/取消、实际 lease/NP1 和独立 domain。默认适配器的调度续体、MessageBus/
Message 构造完成后也重核；受信组合只允许其确切 owned loop 在外层同步等待时
执行同一只读检查，domain callback 必须支持该受控调用方式，不能并发改 store。
这不保证 callback 内部可硬抢占或原生 CAS；检查后到真正发送间仍是合作边界。

底层 `_message` 在库的 serial 路由前检查所有 METHOD_RETURN/ERROR：每 session
最多64份固定 sender/signature/member 预期和 received serial，不淘汰旧serial来
重新接收重复回复，不保存raw帧或属性。精确5.2.0 fresh bus 的内部 Hello serial1
必须来自 Broker、返回本连接 unique name；正常 identity/ACK/job 回复必须匹配
pending预期、目的连接、类型、signature、0FD及body形状。错误/未知/已完成serial、
wrong sender/FD或ERROR锁存HOLD；合法帧仍交原库路由。随后正确帧不清除异常证据，
不能因此返回 Correlation 或跨到下一控制操作。该profile不认证管理域排他能力。

输入事件队列64、解码消息上限64KiB、有限深度与字段类型，0FD；默认库可能已在
回调前分配消息内存，**这些不是库解码前的硬内存安全限制**。严格部署还需独立
批准的 broker 资源限制。超限、断连或错误消息锁存 HOLD。

## G4–G5：C4b 精确 seams 与 durable intent 顺序

同一 `Provider` 注入 C4b 的 `client=` 和 `witness=`；它实现原有
`systemctl(action, call)`、`arm(...)`、`complete(...)`。名字 systemctl 只是旧接口，
本客户端不运行 CLI。C4b 的 manager/proc/health facets 仍独立，不在本包替换。

顺序是：

1. `arm` 核 G0、实际 lease/store、精确 OperationIntent/before、唯一 nonce，
   ACK 订阅并拒绝已有事件；返回原 exact `Armed` 类型。
2. **C4b** 写入 NP1 durable intent，完成其 fsync/old-compare/readback。
3. `systemctl` 重新读取完全相同 pending row，并拒绝 fsync 期间的外来事件。
   只有此后可发固定 `Manager.Reload()` 或
   `Manager.RestartUnit("linlang-vision.service", "fail")`；无 CancelJob/CancelAll。
4. 核本次实际 request serial/reply_serial、sender、signature/body/0FD。
   restart 的返回 job path 必须是规范非零 uint32 ID，且观测到严格单次
   JobNew→JobRemoved(done) 的同 ID/path/unit。early signals 可在 reply 前进入
   本次有限队列；原请求前/订阅前信号、重复、反序、其它 unit/owner、coalesced
   少 JobNew、失败 outcome 都不能变成授权。
   Reload 要求 Reloading(true)→Reloading(false)，不伪造 job ID。
5. C4b 独立取得 typed after。restart 必须新 InvocationID 和新(pid,start_ticks)，
   即使 SHA 相同；Reload 不能改变进程上下文。`complete` 绑定 nonce/session/epoch、
   serial/reply/job/events 与 before/after digest，要求独立 domain.settle 完整证明
   排他、settled 且无 coalescing，并重核 queued takeover。
6. 返回原 exact `Correlation`，**C4b** 再写 NP1 settled receipt/readback 后交归属。
   NP2 不抢写 settled，不把 pending 当结清，不重建旧 receipt 的权力。

systemd 方法不携带本地 nonce，signals 本身也不携带请求 serial。这里的本地关联
只把证据绑定到一个操作；**没有独立管理域排他和 no-coalescing 证明就不成立**。
`Causal` 不是独占证明。exit0、返回 job、active、相同 SHA、普通 asyncio queue 或
私有 fake 的串行性均不能代替外部能力。

## G6–G7：失败、预算与未实证边界

所有 RPC/auth/ACK/读取/信号等待/callback 使用同一 `Call.deadline`；原 C4b/C3
120s 健康预算和 C2 activation_authorized=false 不变。可信同步 callback 无法被
Python 硬抢占，必须由安装者保证有界；没有无限重试。取消/超时/断线/可能发送后
读错或独立 proof 不足，尝试以原 deadline 写 NP1 uncertain；若 ACK 无法完成，
已有 durable intent 仍作为以后 HOLD 的证据。保持第一固定失败 code，不输出
属性、环境、命令 raw stderr 或凭据。不猜测 manager job 被取消，不发恢复命令。

显式 close 仅关闭本 owned bus/事件线程，不关闭借用 lease、不停止服务。
默认适配器清理最多0.2s disconnect等待加0.2s thread join；它是有限资源清理，
不延长控制调用 deadline，也不能硬取消阻塞的第三方线程。外部未完成线程不能
被当作已安全激活/可再次使用的 session。

本地新 source 回归只用标准库假 transport/domain/clock、真实临时 C4a lease 和
NP1 文件；假库测试验证适配器调度和格式，不安装或连接真实库。已批准私有
CPython3.12.16 环境在本轮确定路径检查时已消失，本包没有重建、下载或复跑资格组。
本地纯测试使用既有 WSL Python3.14；PR hosted CI 自然执行 Python3.12，CI 不安装
control lock。无 skip 代表覆盖的说法。

已收口的旧私有资格记录是 v2历史6PASS/1FAIL/4NOTRUN + v3独立新5PASS，不是本包
新执行11项。它证明库的私有夹具能力，**不证明这个新 FastTransport 在真实 broker/
systemd 下可用**。默认适配器还使用 exact5.2.0 的 `_sock`/`_disconnected` 属性，
其 real-adapter/endpoint broker profile 必须另锁验证；生产管理域 provider、
manager-wide权限证明、callback可信安装、manual grant/nonce、launcher组合、timer、
0004/backup/schema 与实际部署仍未交付/未验。这里不发现场探针。

control-only lock 仅固定已验 cp312 Linux x86_64 GNU wheel/完整SHA256，不安装入
应用/GPU环境，不授权安装。不是全平台lock，其他目标应失败而非靠 marker 静默跳过。
本 source 通过/Draft PR 不能恢复自动部署；真实 G0 仍0arm/0dispatch。

定向命令（标准库；不安装控制依赖）：

```sh
python -m unittest discover -s tests -p test_home_release_dbus.py -v
```

协议语义参考：[systemd D-Bus API](https://www.freedesktop.org/software/systemd/man/latest/org.freedesktop.systemd1.html)、
[D-Bus specification](https://dbus.freedesktop.org/doc/dbus-specification.html)、
[Python3.12 asyncio](https://docs.python.org/3.12/library/asyncio-task.html)。生产必须核
实际已安装版本能力，不能把 latest 或 fake provider 当现场证明。
