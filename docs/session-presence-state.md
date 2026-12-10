# R01-B 会话撤权、在线状态与回放就绪纯状态包

本包固定在 `class-r01b-session-presence-state:contract-bound-pure-source:v1-draft`，只提供标准库纯状态 reducer、定向测试和本合同。它消费已审 R06-A v1.0.1 的绑定和 replay barrier 语义，不新增 API、WebSocket、SSE、数据库、迁移、运行时接线或权限。

## 边界

`scripts/session_presence_state.py` 的 `SessionPresenceReducer` 需要调用方在每次操作时显式传入 `ContextBinding` 和当前时间。绑定包含 actor、auth epoch、permission revision、scope、stream epoch、subscription generation、lease、view、filter revision 和共同的 `view_generation`。构造器不会认证这些字段；真实服务必须从已有认证和授权层提供它们。这个包没有网络时钟、持久化、消息总线或生产授权能力。

`begin()` 只接受未过期且未撤销的新 subscription generation，并要求显式 `StateLimits`。旧 generation、已撤销 auth epoch、过期 lease、不同 actor/view/scope/epoch/lease 的回调都会拒绝。撤权和过期是单调的；`forbidden` 优先于 `reset-required` 和普通过期，`expire()` 不会把撤权降级为 stale，也不清协议 reset。旧 success/error/finally 回调不能清除新会话的 busy、投影或订阅。撤权会清除本 reducer 保存的 presence/metrics 观察值，真实私有投影清理仍由接入层负责。

## R06-A 回放闸门

一次 scope 从 `syncing` 进入 `fresh` 必须满足以下顺序和条件：

1. 用固定 `watermark=W`、`replay_through=H`（`H >= W`）和完整页数开始订阅。
2. ACK 只表示订阅建链。它不会提升状态，也不能当作回放完成。
3. 收齐固定 W 的所有快照页。
4. 收到 ACK 后，按 `W+1..H` 连续应用回放事件；重复位置只去重，缺段立即进入 `reset-required`。
5. 收到同一 binding 且 `through=H` 的独立 `replay_complete` 屏障。即使 H=W，也必须有屏障；静默、超时、连续 ACK 和“没有事件”都不能替代它。收到屏障时必须已连续应用完整 W+1..H，否则立即锁存 `reset-required`，后到缺失 seq 或同代次屏障不能补救。回放位置完整而快照分页未齐时，可记录屏障，等待最后一页与最终复核。本纯库不另建 received/applied 双队列，也不会把未收到的位置解释为待应用。
6. `finalize()` 再次检查完整 binding、当前 phase 和 `now < lease_expires_at`，然后才安装本 scope 的 `fresh` 状态。

`live_event()` 在屏障前拒绝；屏障后的 live 序列必须连续，并与固定的 `H` 分开记录。live 尾部不会改写屏障的 `replay_through=H`，因此不会把后续事件反算成回放证据。此 reducer 只表达有界纯状态约束，不证明生产者真的提供了无间隙的回放/live 原子切换。

## 状态和计量

`unknown` 表示没有可确认的观察；`stale` 表示已有上下文或数据因 lease/连接过期而不可作为当前值；`forbidden` 表示撤权；`syncing` 表示正在等待页、回放或屏障；`reset-required` 表示协议冲突或缺口；`fresh` 只表示这个 scope 的本轮上下文和回放闸门已通过。

`readiness()` 完整导出本 scope 的 `ContextBinding`。`summarize_readiness(scopes, config=..., now=...)` 只按独立提供的当前 `ReadinessConfig` 核对，不从证据彼此一致推断“当前”。配置采用不可变 `((scope, expected_binding), ...)`，固定非空 required 集合，要求共同 actor/auth/permission/view/filter/view_generation 一致；各 scope 的 stream epoch、subscription generation、scope ID 和 lease 可以不同，但必须逐项匹配配置中的完整 binding。共同 view generation 与每个 scope 的 subscription generation 分开，不用一个 task 代替 presence/metrics。

缺配置、缺当前时间、缺 binding、缺 scope、旧账号/旧 view/旧代次/错 lease、到期或未来 `as_of` 都不能整体 fresh。相同 scope 输入重复（包括 forbidden 与 fresh 的任意顺序）、冲突的 mapping key、重复 required 和擅自缩减配置的 required 集合明确拒绝；空 required 返回 partial，不通过 `all(empty)` 生成 fresh。获准的 task-only 视图须独立配置仅含 task。保守遇 required forbidden 返回 forbidden，不能被后到旧 fresh 覆盖。三个 scope 就绪也不证明跨流的全局一致 cut 或任何真实计数。

presence 和 metrics 初始是 `Observation(state="unknown")`。只有显式带 `as_of` 的观察才能成为 known；未知、断线、撤权或未完成同步不能变成 `0`。`confirmed_presence_total()` 对 unknown 返回 `None`，只有明确观察到的整数零才返回 `0`。任务 scope fresh 不会提升 presence 或 metrics，也不会生成全局在线人数或指标。

## 输入和资源策略

所有 `now`、`as_of`、租约期限、seq/through、水位、页数和版本字段使用非布尔整数，不做隐式转换；时间字段须在同一调用方时间域。范围为 0..2^64-1，事件 seq 和容量/页数为正数，快照水位允许 0。拒绝 bool、float（含整数等值 1.0）、NaN、Inf、负数、字符串和越界数，且先验证再改变状态；时间等于 lease expiry 已过期。调用方须统一时间单位、时基和来源；本库不读取系统时钟或认证时间。metric 的值本身保留有限 float 支持，也允许绝对值不超过2^64-1的整数或至多256字符字符串，拒绝 bool 和非有限值；metric 值不作时间/seq证明，未知仍为 None。

`StateLimits(max_replay_span, max_snapshot_pages, max_live_events, max_context_keys)` 四项必须由受信调用方显式提供有限正整数。本包没有生产容量默认值，测试中的 `StateLimits(8, 4, 4, 4)` 仅是合成夹具，不是上线批准。缺策略时 begin 拒绝；页数或 H-W 超策略时不安装候选上下文。回放只允许下一个连续位置，因而屏障/finalize 用连续插入数量验证覆盖，不构造 `set(range(W+1,H+1))`；复杂度不依赖目标区间的枚举。回放集合不超过 max_replay_span，页集合不超过 max_snapshot_pages；live 集合达到 max_live_events 后下个唯一位置锁存 reset，同位置重复不额外耗容量，H始终固定。

generation/revocation ledger 共享最多 max_context_keys 个 `(actor_id, scope_id)`，标识符最多256字符，不静默淘汰旧 generation 或撤权证据。普通 begin 超历史容量拒绝候选，保留原上下文；无法记录一个新的撤权键则永久锁存本 reducer 的 history-exhausted HOLD、清观察并阻止所有后续 begin/完成，保留既有 ledger。容量HOLD不能靠更换 actor/scope/auth/generation 逃过；新的实例也不自动继承旧实例的持久撤权，生命周期及外部ledger由后续受信接入独立管理，不能把重建对象当解除授权。普通 reset/过期只允许调用方显式提供新的合法 generation/lease 后重新开始，并不会自动重试。整体汇总最多读取四条来识别超出三种 scope 的输入，不无界收集 iterable。

## 纯测试与后续接入门

`tests/test_session_presence_state.py` 保留原38个测试方法及原断言语义，必要夹具显式增加容量策略、当前ReadinessConfig/time和合法绑定。新增定向回归覆盖原五项P2的失败交错：缺段屏障不可后补、回放齐全而页未齐正例、跨账号/共同view及各scope binding错配、重复/空required、撤权和expiry交错、每个公共入口非法时间/整数别名、精确大整数及容量limit/limit+1、历史耗尽不丢撤权。测试使用合成绑定和整数时间，不启动产品服务，不读 DB，不连接网络。作者绿灯不自行关闭原审查finding，仍须同一reviewStableKey必要增量复核。

后续接入必须由后端唯一集成者另行提供：真实 session/auth/permission 来源、持久 revoke epoch、事务/outbox/replay producer、snapshot watermark、lease 保留、presence/metrics 读模型、API/WS/SSE DTO、审计和部署验收。纯 reducer 绿灯不能证明任何真实 endpoint、真实在线人数、跨设备撤权即时性、R06-A 产品接入或生产 E2E。
