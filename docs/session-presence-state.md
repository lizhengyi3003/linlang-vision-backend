# R01-B 会话撤权、在线状态与回放就绪纯状态包

本包固定在 `class-r01b-session-presence-state:contract-bound-pure-source:v1-draft`，只提供标准库纯状态 reducer、定向测试和本合同。它消费已审 R06-A v1.0.1 的绑定和 replay barrier 语义，不新增 API、WebSocket、SSE、数据库、迁移、运行时接线或权限。

## 边界

`scripts/session_presence_state.py` 的 `SessionPresenceReducer` 需要调用方在每次操作时显式传入 `ContextBinding` 和当前时间。绑定包含 actor、auth epoch、permission revision、scope、stream epoch、subscription generation、lease、view 和 filter revision。构造器不会认证这些字段；真实服务必须从已有认证和授权层提供它们。这个包没有网络时钟、持久化、消息总线或生产授权能力。

`begin()` 只接受未过期且未撤销的新 subscription generation。旧 generation、已撤销 auth epoch、过期 lease、不同 actor/view/scope/epoch/lease 的回调都会拒绝。撤权和过期是单调的；旧 success/error/finally 回调不能清除新会话的 busy、投影或订阅。撤权会清除本 reducer 保存的 presence/metrics 观察值，真实私有投影清理仍由接入层负责。

## R06-A 回放闸门

一次 scope 从 `syncing` 进入 `fresh` 必须满足以下顺序和条件：

1. 用固定 `watermark=W`、`replay_through=H`（`H >= W`）和完整页数开始订阅。
2. ACK 只表示订阅建链。它不会提升状态，也不能当作回放完成。
3. 收齐固定 W 的所有快照页。
4. 收到 ACK 后，按 `W+1..H` 连续应用回放事件；重复位置只去重，缺段立即进入 `reset-required`。
5. 收到同一 binding 且 `through=H` 的独立 `replay_complete` 屏障。即使 H=W，也必须有屏障；静默、超时、连续 ACK 和“没有事件”都不能替代它。屏障不能补齐缺失 seq。
6. `finalize()` 再次检查完整 binding、当前 phase 和 `now < lease_expires_at`，然后才安装本 scope 的 `fresh` 状态。

`live_event()` 在屏障前拒绝；屏障后的 live 序列必须连续，并与固定的 `H` 分开记录。live 尾部不会改写屏障的 `replay_through=H`，因此不会把后续事件反算成回放证据。此 reducer 只表达有界纯状态约束，不证明生产者真的提供了无间隙的回放/live 原子切换。

## 状态和计量

`unknown` 表示没有可确认的观察；`stale` 表示已有上下文或数据因 lease/连接过期而不可作为当前值；`forbidden` 表示撤权；`syncing` 表示正在等待页、回放或屏障；`reset-required` 表示协议冲突或缺口；`fresh` 只表示这个 scope 的本轮上下文和回放闸门已通过。`summarize_readiness()` 要求 task、presence、metrics 每个 required scope 都是 `fresh` 才返回 overall `fresh`，否则返回 `partial`，撤权则返回 `forbidden`。

presence 和 metrics 初始是 `Observation(state="unknown")`。只有显式带 `as_of` 的观察才能成为 known；未知、断线、撤权或未完成同步不能变成 `0`。`confirmed_presence_total()` 对 unknown 返回 `None`，只有明确观察到的整数零才返回 `0`。任务 scope fresh 不会提升 presence 或 metrics，也不会生成全局在线人数或指标。

## 纯测试与后续接入门

`tests/test_session_presence_state.py` 覆盖 ACK/屏障分离、H=W、页完整性、连续 seq、重复与缺段、旧 actor/generation、撤权、租约等时、重入保护、live 交接、unknown/known 计量和三 scope 聚合。测试使用合成绑定和整数时间，不启动产品服务，不读 DB，不连接网络。

后续接入必须由后端唯一集成者另行提供：真实 session/auth/permission 来源、持久 revoke epoch、事务/outbox/replay producer、snapshot watermark、lease 保留、presence/metrics 读模型、API/WS/SSE DTO、审计和部署验收。纯 reducer 绿灯不能证明任何真实 endpoint、真实在线人数、跨设备撤权即时性、R06-A 产品接入或生产 E2E。
