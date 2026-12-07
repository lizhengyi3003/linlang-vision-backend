# Backend hosted source artifact protocol — schema 1

本 source 包基于纯核验库 A 已合入的 main `bc7bbb1679e6fb44558ba1c565c9343acfd4f041`。
它只实现 GitHub-hosted producer，不安装或调用 HOME 发布器。A 的历史说明见
`release-verifier.md`；本阶段新增的 `check → pack` 取代原 check job 内的旧打包步骤。
核验核心仍为已审 Git blob `613e5f0cb918077ea53c0a97d012366a47232470`，不在本包修改。

## 来源与运行边界

源仓固定 `lizhengyi3003/linlang-vision-backend`，repository id `1485550380`；
workflow 固定 `.github/workflows/backend.yml`，id `442828060`。

| job | 条件与用途 |
| --- | --- |
| `check` | 保留原 CPU Python/DSH 检查；PR、main push 和手动事件均走原检查逻辑 |
| `pack` | 依赖 check 成功，仅固定自有 repo/id、`refs/heads/main` 的 push 或 workflow_dispatch 产包 |

两个 job 均为 GitHub-hosted `ubuntu-24.04`，无矩阵或其它 release job，显示名保持 check/pack。
PR/fork/其它分支的 pack 跳过是预期行为；PR CI 成功不能冒称真实 pack 执行或新 main 制品验收。
不使用 pull_request_target/workflow_run、不使用 self-hosted、SSH、CF、production environment 或秘密变量。
GITHUB_TOKEN 仍仅 `contents:read`，checkout 使用 `persist-credentials:false`，不新增权限或凭据。
所有 action 继续固定原已审 immutable SHA，不因本包升级 action 或应用依赖。

pack 独立新 checkout `github.sha`，用环境变量接收平台 context，并验证：
repo/id、main ref、事件、check success、workflow ref、workflow SHA、正整数 run/attempt 和实际 HEAD。
ID 输入为最多20位规范正十进制串，source SHA 为40位小写十六进制；不把 context 插入可执行源码。
逻辑完整内嵌受审 workflow，不调用候选 helper；`python -I` 排除候选当前目录/PYTHONPATH 对标准库的遮蔽。
pack 不运行 pip/npm、GPU、模型、业务、settings、Alembic 或 run.sh，也不进入应用 lifespan。

## 精确源码归档

从该固定 commit 的 Git 对象读取完整 tree，按与纯核验库相同的白名单选取：

- `backend/` 下允许的 Python 源码，包括当前 `personnel.py`。
- `migrations/env.py`、`script.py.mako`、`versions/` Python 源码，包括当前0004。
- `alembic.ini`、三份 requirements，以及 `runtime/dsh/{bridge.mjs,provider.mjs,tools.mjs,package.json,package-lock.json}`。
- `scripts/{run.sh,fetch_models.py,models.json,smoke.py}`，只作为源码字节。

要求普通100644/100755 blob、规范 ASCII 相对路径、无大小写冲突/Windows设备名/链接；
最多10000个 tree 项、512个允许文件、单文件2 MiB、tar16 MiB。Git 输出读取有字节上限，
超限只终止本步骤启动的 Git 子进程，既不重试为旧包，也不触碰任何服务。
固定必需文件和至少一份迁移必须存在；35文件是原分类 main 的快照数量，不是未来硬编码数量。

`git archive --format=tar <source_sha> -- <精确允许文件集>` 生成未压缩 Git PAX archive，
global comment 必须等于完整 source SHA。随后重新解析 tar，核普通成员、路径/PAX/大小、
完整文件集合及每个 Git blob SHA1。Git attributes 的 export-ignore/export-subst 导致漏项或改字节时失败，
不能在更新 checksum/manifest 后掩盖与 Git tree 的差异。
脏工作树与未跟踪文件不参与归档。

`.env`、`.app-data`、模型权重、node_modules、SSH、备份均不入包。
文档/测试和 `scripts/verify_release.py`、`scripts/home_release_*` 也不自动入应用 tar；
未来受信侧 helper 必须独立固定与安装，不能由候选将自己升级成受信执行器。
路径/摘要一致性只证明来源字节，不能证明业务无漏洞或允许源码中没有误提交敏感内容；main 审核仍是上游责任。

## Artifact 与 manifest

精确名称：`backend-<完整source_sha>-<run_id>-<run_attempt>`。
在 RUNNER_TEMP 下新建独占随机目录，成功后只给 GITHUB_OUTPUT 写 `release_dir` 与 `artifact_name`。
目录恰有三个普通文件；失败时不发布输出，后续 upload 步骤不运行。
失败可以留下该 hosted job 的孤立临时文件，没有 current/生产目录或旧候选复用。

| ZIP根层成员 | 严格内容 |
| --- | --- |
| `backend.tar` | 上述未压缩 Git PAX 源码 tar |
| `backend.tar.sha256` | `<64位小写tar SHA256>  backend.tar\n`，双空格、LF结尾 |
| `release.json` | UTF-8 JSON对象，只含下列九字段 |

| 字段 | 值 |
| --- | --- |
| `schema` | 整数1 |
| `repository` | 固定仓名 |
| `repository_id` | 整数1485550380 |
| `workflow_id` | 整数442828060 |
| `workflow_path` | 固定workflow路径 |
| `source_sha` | 完整候选SHA |
| `run_id` | 正整数run ID |
| `run_attempt` | 正整数attempt |
| `payload_sha256` | tar字节的SHA256，不是ZIP摘要 |

upload-artifact 保持原 pin、retention-days=14、overwrite=false、if-no-files-found=error。
API 的 artifact ID/ZIP digest 在上传之后产生，必须由未来受信选择/读取取得并独立核；不塞回同ZIP自证。
manifest、tar checksum、PAX、Git blob与API ZIP digest是不同层的一致性证据，不互相替代。

同一 SHA 的不同 run/attempt 使用不同名称和 manifest；不得复用旧 run 的 artifact。
即使单job/失败job重跑产出了新名字，也不因此具备提升资格：消费者仍须从精确 attempt API 证明
check 与 pack 两个 job 都在同一次完整 attempt 成功，且 run_id/run_attempt/head_sha匹配。
`job.run_attempt` 缺失/错型/跨次一律拒绝，不能用producer的context或manifest补齐。
本阶段未声称真实完整重跑已验。

## 信任与尚未完成的验收

受信策略必须从制品外固定已审 workflow blob，不能只固定workflow ID或接受candidate自报批准值。
内嵌 producer 避免本地脚本调用链；若以后改为 helper/可复用workflow，须重新审查并固定传递依赖。
当前包不写入任何 HOME policy，不把 source provenance 当成激活许可。

离线测试从该 YAML 精确提取内嵌代码，在临时 Git 仓库用隔离 Python 执行；
包括惰性35路径、标准库遮蔽陷阱、完整tree/PAX/blob、脏工作树、Git导出属性、身份/事件/attempt、
链接/大小写/数量/大小限制、可复现性和工作流权限门禁。
成功样例只把 uploader ZIP 与 GitHub metadata 边界合成，再把真实临时 Git tar 送入未改的纯核验核心。
没有真实token、GitHub artifact下载、生产DB、模型、HOME或应用候选执行。

```sh
python -m unittest discover -s tests -p test_release_pack.py -v
actionlint .github/workflows/backend.yml
git diff --check
```

仅在此包固定审查并另获 source 合并授权后，才能等真实 main check→pack 最终成功，
再由独立、明确授权的只读步骤核 run/attempt、唯一 artifact、ZIP API digest、三成员与严格库相容性。
不能在 pack 内等待自身整个 run completed，也不能把 PR 的模拟成功充当真实产物通过。
旧 `backend-<SHA>`、无release.json或单check的旧成功制品继续拒绝。

本包不包含 transport/token/exclusive sink/受信launcher/schema预检/timer/HOME激活。
归档完整含0004不等于批准数据库升级；旧兼容守卫保持不变。
一致性备份、0004升级/降级元数据损失、旧源码启动回退、单flock/current/单unit与健康/唯一窗口由部署另审。
禁止执行候选settings/Alembic/run.sh充当受信预检，run.sh隐式migrate不构成回退承诺。
