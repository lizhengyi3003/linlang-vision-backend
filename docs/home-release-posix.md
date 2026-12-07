# C4a：受信文件／Lease／intent 端口

本包只有源码和临时 POSIX 夹具，不是安装器、提升命令或自动部署恢复。
它复用 `home_release_transaction.py` 的类型与顺序，不实现 systemd、HTTP、DB、
授权 provider、token、timer、迁移、备份或 unfinished transaction 自动恢复。
没有 HOME 默认路径、环境变量取配置、candidate import 或 subprocess。

## 受信数据与接口

`PosixPorts(scope, bindings, binding, *, full_native_guard, monotonic)` 需要：

- `Scope`：外部批准的安装/control pin、准确 current/drop-in 路径、candidate target、
  baseline Native 和 candidate Loaded。不能由待部署 tar 的 settings/manifest 自授。
- `DirectoryPin(path, device, inode, uid, mode)`：显式既有目录；逐组件 no-follow 打开，
  核 owner、精确 permission/dev/inode。目录不可 group/world writable。
- `LockPin(parent, name, device, inode, uid, mode)`：预安装、单 link、0600 普通 lock，
  不由本库创建、截断、unlink 或换 inode。`Scope.lock_identity` 为 `device:inode`。
- `AncestorPolicy(owner_uids, sticky_dirs)`：必填的独立受信祖先策略，非候选或环境发现结果。
  当前支持的owner集合恰为root UID0与当前应用UID（相同时去重），不是任意UID白名单。
  普通祖先不可group/world writable；根`/`还必须归UID0。
  必要的共享临时祖先仅接受显式`DirectoryPin`，严格root-owned、mode01777，
  精确固定path/dev/inode/uid/mode，不递归放行子树，最多两项且必须是真正的leaf前缀。
- `PosixBindings(lock, state, current_parent, dropin_parent, ancestors)`：state 独立且0700，
  两个 active basename 固定为 `current` 和 `20-release.conf`。普通 drop-in 也是0600。
- `TransactionBinding(window, boot_epoch, baseline_dropin, candidate_dropin)`：明确窗口引用、
  boot epoch 与独立批准的非secret配置 escrow；两份 bytes 有界并精确匹配 Scope 摘要。
  journal 只存这些 bytes 的摘要，恢复仍须独立可信 escrow，不从候选或任意 `.env` 读取。
- `full_native_guard(scope, Call) -> Native`：每次控制操作前核完整 Native，不能只回显参数。
  C4a再独立比对实际文件。未来 C4b 补齐真实 unit/process；缺此 guard 无法构造端口。

对象、JSON、摘要和构造器都不是认证或人类批准机制。本库不重新实现 C3 的外部窗口验证、
期限／nonce消费、C2兼容或健康判断，也不能绕过它们单独调用来证明有激活权限。
`PolicyDecision.activation_authorized` 未改，仍恒false。

| 端口 | 本包责任 |
|---|---|
| `acquire/release(scope, call[, lease])` | 同预装inode的非阻塞独占锁，不透明Lease |
| `pending(scope, call)` | 锁内先读持久状态；非终态True，损坏/未知/残留抛Hold |
| `record(scope, call, JournalEvent)` | 严格有界journal；intent时预分配替换项，终态清理准确己方未用temp |
| `set_current/set_dropin` | 仅对应durable intent目标，分开的两次替换 |
| `restore_current/restore_dropin` | 仅仍属于本tx的项，恢复批准baseline value并分配新identity |
| `capture_controls(scope, call)` | 只返回current/drop-in Entry与lock identity，绝不编造unit/process owner |
| `close()` | 关闭自身fd，不撤销文件、不清journal、不自动resume |

所有端口实例仅供一个单线程事务。`Call.expected_native` 必须来自C3已识别的当前epoch。
调用方不得让候选代码、任意回调或另一个线程重入这些端口。

预锁 `capture_controls` 可观察准确baseline，不能接受新replacement、消费窗口或授权写；
锁内必须先 `pending`，再由C3重新观察/批准。只持有一个实例不代表拿到了Lease。

## fd和合作锁

目录与lock都已有独立pins。每次从`/`逐级no-follow打开时，先核根再核每一级的owner/mode
与准确sticky例外，最后才比对leaf完整pin；不是只核四个leaf。
系统祖先可以归root，不要求全部改成应用UID。`/tmp`这个名字本身没有特殊放行权，
只有调用方独立批准的准确root-owned sticky pin才是例外，普通非sticky0777/0770仍拒。
这种数据策略仍不等于生产批准，也不能从candidate/env自动拼一份白名单。

公开端口及关键temp准备、journal文件写入／slot替换前重走祖先检查。
观察到任何一层失去信任就锁存HOLD，权限恢复也不重授本实例写权；finally仍可关闭己方Lease。
检查之间未观测的外部变化不因此具备原子隔离，真实安装仍须可信目录管理及权限边界。

lock使用 `LOCK_EX|LOCK_NB`，Busy不隐式等待/换路径。
Lease只返回token，不公开fd。每次操作复核路径仍对应批准父目录和lock inode。
lock路径被换后HOLD，释放时仍在finally关闭自己的原fd，不去解锁一个新路径。

所有本库fd均CLOEXEC/non-inheritable。受控Python fork的child hook只close子进程副本，
绝不LOCK_UN共享open-file-description；子进程不能使用父Lease。
未来exec调用方仍须 `close_fds=True` 且不传control pass_fds；应用应由manager启动，
不是继承controller fd。任意外部dup、外部扩展fork或恶意同UID代码不在这种封装的隔离保证内。
测试故意dup一次，证明不关闭所有副本确会保留锁，而不把这一内核事实隐藏掉。

manual和timer未来必须复用同一installed inode。flock只是合作锁，所有合法writer须遵守它；
guard+pin重查不是跨多个文件的内核CAS，也不能隔离恶意同UID应用。

## 持久intent与partial effect

1. C3先通过所有预检、拿锁、pending、锁内重核，才调用prepared journal。
2. 收到 `set_*_intent` / `restore_*_intent` 时，在批准父目录独占预建临时symlink或0600普通文件，
   对普通文件及父目录同步。保留其fd，捕获真实dev/inode、目标/摘要和当前expected Native。
3. 有界严格JSON写到独占0600临时journal，file fsync→replace固定slot→state目录fsync。
   全部确认后才把对应replacement标为durable；active路径尚未改。
4. active操作再核完整guard、Lease/目录、原entry与预建temp的准确inode/类型/bytes/目标，
   再核guard，然后单独replace一个路径、父目录fsync、写applied receipt。
5. 替换后抛错但journal未损坏时，只能按已durable intent中的真实replacement identity认己方partial；
   目标相等/摘要相等不能产生新的owner。恢复使用另一个先登记的新inode，不能假设旧inode返回。

`identity()` 仅为活fd固定的dev/inode，不是通用历史epoch。baseline及replacement fd保留到close，
防本事务内已删除inode立即回收复用。只允许当前accepted或本步骤durable replacement；
过去出现过的项不构成允许集合。外部项/父目录/guard变化一旦被观察即锁存HOLD，旧A回流也不放行。

current和drop-in永远是两个操作，不是一个原子事务。固定journal slot也是自己的单文件更新；
不把文件fsync当目录同步，不把合成fault当断电实测。OS syscall/fsync可能阻塞，
只提供合作deadline及C3前后检查，不承诺硬实时抢占。

## 失败、残留与terminal handoff

- journal schema/version/epoch/owner/mode/大小/重复键/未知字段/operation结构等不符即HOLD。
  数据≤64KiB、operation≤4、sequence≤32；目录扫描也有限。FIFO/链接/非普通文件拒绝，
  open使用nonblocking以免FIFO换入造成阻塞，不扫描应用数据。
- journal replace或fsync丢确认：锁存不确定状态，不能根据后续某一旧快照猜测恢复资格。
  非终态被新实例发现就pending/HOLD；不自动删slot、回收nonce或继续上次事务。
- active replace/父目录fsync后失败：若原durable intent和实际replacement仍精确可证，
  C3可作一次有界己方恢复；如果连journal完整性都不明，就停止而不是强行“回滚成功”。
- 正常terminal只由C3提出；C4a再核准确loaded/running SHA和控制值。健康和真实进程来源仍归C3/C4b，
  JSON内的native不是读取真实systemd的替代品。
- 下次事务只接受同安装/control/boot profile且严格结构正确的terminal；其完整Native须精确等于
  独立提供的新Scope baseline，后续full guard还要核实际文件/进程。新prepared仅记录前slot摘要链接。
  这是有限单slot handoff，不是完整不可篡改审计档案；历史归档保留需后包。
- 未用temp仅在准确己方identity仍匹配时清理；foreign temp不删除。close不清未决文件。
  SIGKILL/掉电后的恢复审查、原生job收口和一致备份仍需另外实现/批准。

## 验证与阶段边界

`tests/test_home_release_posix.py` 只创建临时目录/普通文件/symlink/FIFO、受控fork/exec和真实flock；
配置都是明确标注的fixture。C3组合测试只用现有inert manager/health/C2字节夹具，
不启动应用/uvicorn/模型，不访问HTTP/DB/HOME。EXDEV和fsync/replace错误为受控故障注入，
不声称在真实HOME做过跨盘/断电或服务演练。

定向运行（在现有Linux Python环境，不安装依赖）：

```sh
PYTHONPATH=tests PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v test_home_release_posix
```

Windows skip不是Linux证据；作者WSL版本和当前head hosted Python3.12结果分别记交付回执。
祖先修复回归仅chmod本轮临时私有夹具，不改真实`/tmp`或宿主目录权限；
foreign UID/root/current UID组合使用明确标记的合成stat元数据，未chown、提权或运行跨UID攻击。
正常Linux临时路径的root／私有祖先及显式sticky例外另有正例；不是用合成owner结果证明HOME已批准。
原测试/依赖/workflow/producer/35应用源码白名单未改；新helpers仍是受信控制侧文件，
不会随应用tar自动安装，安装位置/pin/权限必须另审。

C4b unit/真实进程/本机health、manual/config/provider、发现/timer、live WAL一致快照、
完整backup-set/非空恢复、0003→0004迁移、真实current/unit/服务切换和人类窗口仍未实现/授权。
当前现场未知值不能用这些fixtures填ready；0004 downgrade仍会丢分类/工号元数据。

语义依据：[flock(2)](https://man7.org/linux/man-pages/man2/flock.2.html)、
[fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html)、
[Python3.12 at-fork](https://docs.python.org/3.12/library/os.html#os.register_at_fork)、
[Python3.12 fd继承](https://docs.python.org/3.12/library/os.html#inheritance-of-file-descriptors)、
[rename父目录/sticky限制](https://man7.org/linux/man-pages/man2/rename.2.html)。
这些资料不证明HOME支持本profile或已经批准安装。
