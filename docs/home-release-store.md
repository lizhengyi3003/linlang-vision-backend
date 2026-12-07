# NP1：真实 POSIX operation store 与 checked lease 薄桥

此包仅新增 `scripts/home_release_store.py`、对应测试、本文，从固定 backend main
`e6d7de699c7965bd5ef8b71dfbb4a6ebff8a8e0e` 起步。它实现临时真实 POSIX 文件系统上
可验证的 provider 原语；没有安装到 HOME，没有管理服务、网络、数据库或模型。
不是完整发布器，也不补人类窗口、因果 job witness 或生产安装证明。

## 信任与接口

```python
guard = bind_checked_guard(actual_posix_port, actual_acquired_lease, scope, call)
store = OperationStore(explicit_store_bindings, guard, call)
rows = store.read(scope, call)
store.commit(scope, call, exact_old_tuple, exact_new_tuple)
```

只接收固定已审 C4a 的精确 `PosixPorts` 类型和真实 `acquire` 返回对象。值相等的
Lease 复制品不算 acquire 能力；不接收用户自选 callback、capture_controls 或
always-True 作为 held-lease 证明。薄桥捕获固定 `_check(lease=True)`，同时用原有
只读 `_integrity/_load` 核 C4a journal 关联；不改变这些接口。

必须在实际 acquire、pending(False) **之后**、首条 C3 record **之前**绑定。
记录原 journal 的 inode/digest/phase/transaction 作为 predecessor，绑定原 Window
context、Scope、boot epoch、实际 token/借用 fd 与当前进程。每次检查调用原 `_check`，
复核实际 Lease 对象、fd 指向的锁 inode/UID/mode、原 journal 完整性和单调 deadline。
不 duplicate/close/unlock/reflock 借用 fd，C4a/C3 保留 finally 释放职责。

同一 PosixPorts 注册的 guard 不能重新构造清除 HOLD；同一实际 lease 只允许一个
store 会话。read/commit 有非阻塞进程内互斥，重入/同时调用使会话 HOLD，不等待重试。
fork 子进程关闭 NP1 自己的 catalog/namespace anchors 并拒绝操作；父进程 lease
继续由 C4a 拥有。调用者只在无在途调用时 close，不支持任意线程并发关闭 fd。

`REVIEWED_C4A_BLOB` 是接口版本声明，不是自我认证。真正安装者须在候选之外验证
整个受信控制模块和配置 pins，再隔离导入。构造器、Bindings、history/proof 的形状、
临时 fixture、namespace_id 都不是独立批准。C2 activation_authorized 仍是 false。

## 固定 namespace、初始索引与一次性 claim

C4a 的 state 目录只允许原 transaction.json，本包绝不向它增加 catalog。
NP1 namespace 固定为 `PosixBindings.lock.parent/manager-operations`：必须另行显式
pin 成0700、当前 UID、同 device 的目录，不能由新 tx 任意选择另一个空路径。
这里的相对位置只是固定协议；没有 HOME 默认根，也没有发现/安装目录的代码。

未来受信安装必须预置并独立批准：

- `StoreBindings.namespace`：目录及其完整祖先信任策略。继承 C4a 窄的 root/当前 UID
  非 group/world-writable 规则；sticky 例外必须精确 pin，不能泛放 /tmp。
- `initial_catalog`：固定 `catalog.json` 的 dev/inode/UID/0600/原始字节 SHA256。
  普通单链接文件，≤64KiB；缺失、软/硬链接、FIFO、错 owner/mode 均拒绝。
- `namespace_id`、`active_epoch`、`platform_digest` 和原 history：都无默认值。
  catalog 必须严格 canonical JSON，固定 version/Scope/control SHA/tx/window context/
  boot/lock/predecessor/history/unresolved/records 字段，不接受未知或重复键、NaN/Infinity。
- history 最多64个、epoch/tx不重复且只能是已批准 committed/rolled_back；若原 C4a
  journal 存在，最后 history 的真实 transaction、phase、terminal digest 必须与
  实际 pending 所核旧 journal 完全对应。原 journal 非空非终态时不允许绑定。
  历史 operation catalog digest 的外部批准/留存真实性由安装侧保证，本包不伪造或
  扫描任意历史路径。缺这种来源不能在生产自行填一个64位字符串放行。

构造器**不创建、补写或清空 catalog**，也不转换旧 epoch。初始 records 必须为空，
unresolved 必须为空；旧 intent/settled/uncertain 即使重新给一个匹配文件 pin 也拒绝。
不得换新 tx、另一个空目录、删除 catalog 或省略旧索引绕过未决事务。

成功打开合法预置 epoch 前，构造器会独占创建固定 `lease-claim.json`，完整写入、
fsync(file)、fsync(directory)、精确 readback 后才 ack 绑定。claim 绑定同 namespace/
epoch/tx/scope/原 catalog hash 和随机 session id，不保存实际 lease token。
它是本窗口受信控制元数据，不是新权限或候选 manifest。任何已有 claim（含空/损坏）
都使新 store 构造失败，因此即使旧会话只做过读取、catalog 仍为空，重启/新对象也
不能把已用 epoch 当作新会话。构造中故障保留 claim，不自动删除重试。

活会话只接受自身精确 claim inode/hash/metadata；claim 被移除/篡改不补建。
catalog、claim、已知的本次 pending 文件之外出现残留即 HOLD。没有 resume、reset、
clear、epoch rollover 或 journal 删除入口。未来轮换须另审 C3终态/全部operation结清/
新baseline/人类grant/旧证据留存与新安装 pins，不能仅改构造参数自动授权。

## 有限记录与落盘顺序

read/commit 前后都做 checked guard、namespace 逐级 NOFOLLOW、held-directory
inode、catalog/claim 和原 C4a journal 重核。所有 descriptor 仅由本对象创建、带
CLOEXEC；旧 catalog inode anchors 保留到 close，避免观测到的替换靠 inode 复用过关。
每次读取是有限普通文件读取，并前后比对路径/fd/大小/mtime/ctime/hash。

最多4个 C4b OperationState；完整 schema 解析 Intent/Loaded/Armed/Correlation。
严格核 tx/scope/platform、nonce唯一性、target、deadline、digest关联、unit/action、
整数jobID（拒bool）和 settled/exclusive/coalesced 标志。这里只持久化上层提供的
声明，不认证这些布尔值或代替未交付的真实 witness。

只允许：已settled前缀后追加一条 intent；或精确最后intent变为settled/uncertain。
既有前缀、nonce、intent、armed 不可变，不允许删除、rewind、no-op或跳过intent。
append/completion 的 Call阶段及deadline必须匹配本条操作；不会另给一次新的120秒。

commit 次序：

1. 核真实 lease、当前完整 tuple 与 exact_old；验证新有限状态。
2. 同目录用随机 pending 文件名 O_CREAT|O_EXCL|NOFOLLOW 独占创建0600普通文件。
3. 循环完整写入，短写有进度可继续；0进度、ENOSPC、超期/失权立即 HOLD。
4. file fsync，核原 catalog 未变，并读取临时文件验证字节。
5. 再核 checked guard，用 dir_fd 对同目录 catalog 作 replace。
6. 再核 guard，directory fsync，精确读回新 catalog/tuple/inode/hash，重核 guard，
   更新本实例已确认状态后才返回。C4b 自身随后 readback 也不被省略。

不在失败 finally 中 unlink：临时文件、旧/新catalog、claim都是证据。
任何 syscall/ack/lease/index/祖先不确定均锁存永久 HOLD；若 uncertain 已成功落盘，
本 store/guard 也立即停止后续读写。拒绝后即使A-B-A返回旧路径、权限恢复也不重授。
metadata失信后不尝试恢复控制文件或强行写一个外部位置的“成功/修复”记录。

## 有意保留的边界

- 同目录 replace 是单路径操作；catalog、claim、C4a journal、current、drop-in 不是
  一个多文件 CAS。创建 claim 或 commit 中途掉电可能留下部分证据，只能 HOLD。
- fsync 顺序和故障注入证明源码调用合同，不证明具体磁盘/虚拟机物理断电耐久性。
- 不提供同 UID/root 攻击隔离，不能检测完全未观察到的外部篡改历史。已经观察到的
  失权不会因新对象或旧空 catalog 重授；claim/外部批准 pins 被恶意同时重置不在保证内。
- 在初次合法会话 ack **之前**信任就失败时，没有 manager 操作许可。不得把这种
  失败当已安装的可自动恢复会话；新的安装/epoch批准仍来自外部。
- 不硬抢占任意 Python callback或阻塞内核fsync；前后deadline与真实checked lease
  拒绝迟到ack。此包不新增取消/manager job协议，也不把catalog ack当激活许可。
- 真实初始namespace/catalog/history pins、外部人类grant/nonce、因果witness、完整
  C3/C4a/C4b组合、安装、现场schema/一致snapshot/backup均未由此包交付。
  live WAL/0004迁移/源码与数据回退/真实窗口继续各自门禁。

## 定向验证

```sh
python3 -m unittest discover -s tests -p test_home_release_store.py -v
```

只用既有解释器、自己的临时目录与实际 C4a acquire/pending/lease；测试不连HOME、
不执行systemctl/busctl、网络/HTTP、真实DB/模型或凭据。覆盖借用fd/fork、原journal
predecessor正反例、单writer、durable claim、严格索引、路径/祖先/锁及A-B-A、完整短写、
ENOSPC、file/dir fsync/replace/readback前后失败与证据保留。CI自然验证当前head的
完整CPU套件；PR的pack skipped不等于main producer成功。三新文件之外源/依赖不改，
helpers不进入35应用源码制品白名单；待独立固定source审查，不自动ready/merge/部署。
