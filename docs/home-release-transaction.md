# C3：受信侧普通源码事务状态机（source-only）

仅三个新文件：home_release_transaction.py、对应tests与本文。基线为backend
3bfcf7c2dd0b7066e751466184194149ac7b550b；它复用已有VerifiedRelease和C2
assess_release，不改core/IO/C2/launcher/guard/workflow/依赖/业务/schema。
本包没有OS、flock、文件切换、systemd、HTTP、SQLite、token、timer或安装实现。

## 权限边界

Window、WindowWitness、Scope、BackupAssociation及其构造器是数据/观察协议，
**不是人类批准、登录认证、签名或凭据授权机制**。测试显式伪造这些对象只模拟受信调用者，
不说明真实窗口已批准。真实adapter必须从候选之外的独立受信安装配置/审批记录核来源、
控制源码pin、安装代际、scope指纹、唯一grant与nonce、Selection、baseline和backup关联；
不得只echo输入、从候选manifest生成授权，或拿对象类型/permissions位当批准本身。
没有该真实provider与实际安装时，C3不能用于HOME。

C2兼容观察与Window是两个条件。assess_release返回compatible且activation_authorized
严格为false才继续；C3从不改该字段。Window同时绑定外部approval摘要、scope_fingerprint、
精确Selection与runtime/schema批次、backup-set/proof摘要、start_by和明确owned_recovery。
start_by授权在此之前开始一次有界事务及已批准的己方恢复，不是无限期standing权限。
旧CONFIRM/消费过的grant不能重用；一次消费失败也可能已产生外部副作用，不自动unconsume。

Scope无HOME路径、unit/配置或provider默认值。唯一定义允许的应用unit是
linlang-vision.service；current与20-release.conf路径、candidate真实位置、lock identity、
control source SHA、受信baseline/current/drop-in/loaded/进程身份、no-migrate合同、
candidate loaded规范与预算都须显式传入。它们必须来自受信安装者，不能由candidate选择。
control/导入路径必须在candidate之外、固定批准源码及全依赖pin；不能在candidate CWD/
PYTHONPATH中导入控制库。Scope指纹只是防漂移关联，不是对同UID恶意进程的强隔离。

## API与值域

```python
run_transaction(verified, approval, scope, window, *,
                ports, utc_now, monotonic, cancelled) -> Outcome
```

verified必须是已有核验器的VerifiedRelease。approval仍是原C2 RuntimeApproval；
ports.revalidate必须复用已审core/IO合同并返回同Selection/payload/workflow/files的
新核验证据，不得补造缺失attempt、使用候选Python预检或重写宽泛HTTP。C3自身不联网。
future准备器若复核原ZIP应受限缓存/同digest，不因本示意下载真实制品。

- Entry：受管value、不可复用的原生identity receipt与owner。恢复允许新inode receipt，
  不假称原字节/链接恢复后必然回到原inode。
- Loaded：唯一unit、WorkingDirectory、受信固定launcher精确exec identity、release SHA、
  load_state。必须loaded；exec identity必须是实际原生argv/固定launcher合同的匹配证明，
  不能只是candidate给的hash。APP_RELEASE_SHA有效值由受信launcher/原生窄匹配核实，
  不能dump Environment。
- Native：两Entry、Loaded、InvocationID/owner/运行SHA、同一lock identity。
  InvocationID不能用可复用PID充当；native/provider须核实际进程与listener/unit归属。
- Evidence：同Scope baseline的Native、原C2 runtime/schema与独立BackupAssociation。
  backup需同证据批次、已批准一致/非空隔离恢复以及精确backup-set/proof摘要；布尔值本身
  不认证实际备份，真实provider必须独立核对应原始批准/恢复证据。
- Lease：安装ID、锁identity与token。acquire报Busy/抛错须保证没有遗失的锁；成功返回
  即使超时也先保存lease再拒绝，最后release。原生fd关闭/inode验证仍由C4承担。
- Call：tx ID、固定stage、绝对单调deadline、最新expected_native。mutator必须在实际
  操作前按该snapshot比较归属，拒绝已变化的current/drop-in/loaded/InvocationID/lock。

## 注入端口合同（无默认实现）

所有端口统一为method(scope, Call, ...)，只由安装的受信代码提供。

| method | 作用/附加参数 |
|---|---|
| observe | 返回Evidence；外部runtime/schema/backup与当前原生身份，不读秘密或业务行 |
| authorize | (Window, Evidence)→WindowWitness；必须真正独立核窗口，不是echo协议 |
| acquire/release | 同一批准lock inode的非阻塞持有/释放；release附加Lease |
| pending | 严格False才无残留；True/unknown拒绝自动恢复 |
| revalidate | (VerifiedRelease)→同一候选的新完整核验对象 |
| consume | (Window)；一次持久消费，失败不回收nonce |
| record | (JournalEvent)；write-ahead intent和完成记录，C3不证明fsync/durability |
| inspect | 返回当前Native；未知/读错不是可恢复原生身份 |
| set_current/set_dropin | 只Scope指定目标及本tx marker；固定单应用unit/固定drop-in |
| restore_current/restore_dropin | 仅已证明本tx仍拥有的项，恢复baseline value并给新receipt |
| reload/restart | 固定唯一user unit；restart默认candidate规范，恢复时baseline规范 |
| health | (expected SHA, InvocationID)→合成/受信Health；真实adapter须关联本机HTTP与原生进程 |
| wait | 有界轮询让步，必须使单调时钟前进，不隐式重试/无限sleep |

callback必须合作遵守绝对deadline、固定操作与可观察副作用；mutator不得在返回/抛错后
遗留未归属的异步写/重启job。C3前后检查会拒迟到成功，但**不能抢占任意阻塞Python callback**。
未来原生进程取消、systemd job超时/归属解析与持久journal需C4单独验证；不能据fakes声称
真实socket/进程能硬实时取消。异常只保留stage和固定code，不转发异常原文/命令输出/secret。

## 顺序与预算

1. 纯输入检查（含Window身份/期限/恢复授权、显式scope/no-migrate与预算），所有必需端口
   缺失即拒。prepare_seconds和cleanup_seconds须显式且有限，均不超过120秒。
2. 受信observe→C2兼容/批次/backup→外部authorize；acquire同scope Lease。
3. 锁内pending检查→重新observe/gate/authorize→旧精确SHA/API/双模型与InvocationID健康。
4. revalidate相同VerifiedRelease；重新核C2 freshness与窗口；锁内再核baseline。
5. 先prepared journal，再消费grant，再核freshness/窗口；开始一次activation deadline。
6. 每项intent前后及实际操作前重读Native，依次set current、set drop-in、reload；核
   load_state/工作目录/exec/release规范后才能restart。两文件不是一项原子事务。
7. **单一120秒单调预算**从首个受管控制操作前开始，覆盖两项写、reload、restart、进程
   归属及所有健康轮询（更保守于仅restart后计时）。所有相关Call传同一deadline；
   ready必须在deadline之前，恰好120秒返回也失败。service active/start返回不能替代健康。
8. 只在精确candidate SHA、API/face/object均ready、当前epoch的native进程/配置/控制归属
   一致时请求commit。相同旧snapshot或过去见过的receipt不能作为当前epoch回流通过。
9. commit前记录失败/丢确认不盲目撤销一个可能已提交的事务：commit_uncertain→人工。
   若确认已返回但随后超时/接管/release失败，保留committed事实但status=needs_operator，
   不谎称及时成功，也不擅回退已提交状态。

Call次数有限，健康最多121轮；wait不前进立即失败，无限callback不在可保证模型内。
恢复另用显式cleanup_seconds预算，仅用于已授权的己方清理，不把它计作新版本成功时间。

## Partial、外部接管与回退

只对已经实际调用过的mutator考虑恢复。没有到激活步骤不会产生restore/reload/restart写。
每一项可处于baseline、pending己方目标或当前己方receipt；callback写后抛错仍需inspect
通过tx marker/expected value和原生identity证明发生了什么，不能按异常就假定完全未写。
只写了current时只恢复current；drop-in已写才恢复它；未启动candidate不为回退重启旧进程。

一旦本事务明确观测到ownership_lost（含恢复阶段），即永久锁存此事实；随后旧己方snapshot
重新出现也不恢复控制写权。禁止继续restore/reload/restart，仍尝试释放自己的Lease并保留
原primary及已发生的cleanup证据；该锁存不证明未被观测的外部变更具有原子隔离。

恢复按drop-in/current已发生项收口，再按需要reload、必要时一次旧版restart，核旧精确SHA/
API/双模型与进程归属。新inode恢复receipt可由本tx继续持有；callback不得把历史baseline
指纹直接当当前所有权。每次实际restore/restart前都要拒绝外部接管/ABA。

是否恢复启动按baseline与当前InvocationID/owner/SHA三元组判断，不能只比SHA。同SHA但已
产生候选新invocation时，也必须在恢复的baseline Loaded规范下受控restart，并确认新的己方
invocation与旧精确健康；若before-effect失败且原baseline invocation未动，则不额外restart。
恢复restart无副作用/仍留候选invocation不能标rollback_verified。

current、drop-in、loaded规范、lock inode或InvocationID被外部改变/读错时，不覆盖或杀未知
进程，保留primary与cleanup逐阶段failure并进入ownership_lost/needs_operator。
回退健康通过仍是新提升失败；rollback_verified只是本次观察，不回退SQLite或业务副作用。
SIGTERM/SIGINT未来应转成cancelled标记；激活后取消只做一次有界己方恢复，恢复阶段不因
同一cancel标记反复打断。SIGKILL/掉电/崩溃无法靠finally证明恢复，pending journal必须HOLD。

Outcome的status/primary/failures/stages与committed/commit_uncertain/rollback_verified/
grant_consumption_attempted均需一起解释。不能只看一个bool重新授权下一步或把failed_rolled_back
当发布成功。C3不提供unfinished事务自动resume、timer、数据回滚或迁移端口。

## 现场与独立维护分支

2026-12-07一次只读资料表明在服source仍7c7d89，unit active不证明新健康，DB有WAL/SHM，
真实head与一致backup-set/key/env关联未知；本包没有复连或查询DB。source0001–0003不是DB
revision。新的本地Git表示比对已经说明三个requirements的current=Git LF、legacy=同文本CRLF，
另两个JSON均Git LF，因此先前raw差异**不是依赖升级证据**；不偷偷修改C2字节规则，未来只
传真实观测bytes及独立批准的runtime来源，不能把归一化结果冒称现场raw bytes。

live WAL不得送C2；quiescent_snapshot=True/仅无sidecar/旧快照重标时间不能证明与当前DB关联。
缺独立、fresh、同批次schema/backup证据、0003→0004或依赖真正变更均maintenance_required，
0激活，无自动迁移/downgrade/覆盖旧快照。Scope中的路径及构造fixture不是生产批准pins。

## 备份、迁移、数据恢复清单（本包不实施）

- DEP另获具体人类窗口，确认全部writer、唯一unit/current/runtime/五依赖/真实head，建立
  一致backup-set ID；正确处理WAL，不直接把在线单.db复制当一致备份。
- 关联真实subjects/alerts/attachments和源/模型/迁移清单；.env/key分别加密，普通清单仅
  引用密文身份/摘要，不能向本状态机/日志传明文secret。
- 在隔离目录恢复同集合，验证integrity/FK/head、实际非空图片引用/文件hash及必要的账号/
  连接解密成功布尔。零引用/placeholder、旧备份或时刻接近不算当前完整关联恢复通过。
- 明确批准固定0003→0004及RPO/恢复策略后才由DEP独立执行受信迁移；普通C3没有此入口。
- 未修改DB时可恢复己方代码/控制；迁移后且确无任何writer新写才按另批恢复方案恢复DB/
  文件/source。关闭前端不等于无写，Runtime启动恢复DML/WAL及后台任务本身就可能写入。
- 已有新写后，旧快照恢复会丢数据，须另批RPO决定；0004 downgrade会丢分类/工号元数据，
  不自动downgrade，不把source rollback当无损数据恢复或保证旧0003可配新DB运行。

## C4及以后仍缺的真实边界

同一已有flock inode，LOCK_NB、不recreate锁、不二次锁死；fork/dup共享锁且exec可能保留，
实际fd须close-on-exec且应用/worker不继承。Native读/compare-before-write、fsync/rename、
marker receipt/InvocationID/完整单unit匹配、loopback健康、持久journal/nonce恢复都需真实Linux
临时夹具与stub的独立适配审查。C3内存fakes不证明断电可恢复或对同UID强隔离。

未来systemd Type=simple在fork后的started不等于服务ready；C3仍要独立进程证据和上述120秒
健康。timer的目标active不重复启动，周期oneshot不能RemainAfterExit=yes；Persistent仅适用
OnCalendar。manual/timer共享同一锁/入口，timer不是window授权，也不得绕过manager失败限制。
只使用现场支持的指令，不能把latest文档的新选项默认装到HOME。

不安装token/runner/timer/launcher/current/unit，不恢复自动部署。真实控制安装/凭据/迁移/
健康/归属回退必须再有具体人类维护窗口；旧CONFIRM已消费，C3全绿也不能代替。

## 仅合成的验证

新tests使用同一虚拟Scope、fake native/journal/authority/lock/clock与健康响应，不执行真实
HTTP/systemd/DB/模型或生产文件写。覆盖缺window/过期/错identity/未知schema/backup、迁移/
依赖差异/并发busy的0激活，正常顺序一次启动与精确健康，120秒边界、取消、partial、
intent间接管、ABA、原始失败保留、已消费重放、commit确认不明与release失败等。
只运行该新文件及必要适用语法检查；正常PR hosted CI自然执行既有测试，不重跑旧审计或下载包。

参考：[systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)、
[flock(2)](https://man7.org/linux/man-pages/man2/flock.2.html)、
[systemd.timer](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html)、
[SQLite Backup](https://www.sqlite.org/backup.html)。这些是合同依据，不声明现场版本/能力已确认。
