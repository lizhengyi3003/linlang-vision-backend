# HOME 受信发布 I/O（C1，待审 source 包）

本文件与 `scripts/home_release_io.py`、`tests/test_home_release_io.py` 同属 C1。
不是安装、迁移或恢复自动发布的指令；未来 C2 更新本文必须先交接文档锁。

## 范围和信任来源

稳态设计是自有 GitHub hosted check/pack → HOME 主动 HTTPS 读取受信制品，
不要求用户电脑在线，不依赖 UU/2222，不新增公网 SSH 或源码仓 self-hosted runner。
C1 不连接 HOME、不接真实 token、不下载真实候选，也不修改 workflow/producer/
verifier、业务/schema 或应用白名单。新 producer 尚须独立审查和真实成功制品验证。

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
- C2受信schema policy/no-migrate launcher、flock/current/20-release.conf/unit切换及120s
  精确release/API/双模型ready、源码失败回退。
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
