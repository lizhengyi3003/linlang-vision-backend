# 人员档案分类合同 v1.0

本增量包基于 backend `faf4ab69ff38e8b52b7e52372f1b9205508caa4b`。
它管理档案展示与分类，保留现有人脸/物体识别、动态 RBAC 和采集流程。
代码、临时数据库验证和待审 PR 不代表生产迁移或上线。

## 编号与旧档案

- `Subject.id` 仍为原稳定内部主键，`code` 仍唯一且不通过编辑接口修改。
- 新建 `POST /api/subjects` 的 `code` 可省略、为 `null` 或空白：
  后台生成 `P-`（初建人脸）或 `O-`（初建物体）加 20 位大写十六进制随机展示编号。
  编号不表示顺序、身份权限、部门或岗位；切模式、改姓名/分类不会重编号。
- 旧客户端可继续显式提交原 32 字符内英数字/`_-` 编号；重复返回 `409/detail=档案编号已存在`。
  自动编号在现有 `BEGIN IMMEDIATE` 写事务内检查，数据库唯一约束兜底；
  随机候选连续碰撞 8 次时 `503/detail=暂时无法生成档案编号，请重试`，不插入半条档案。
- `label` 沿用原别名/姓名语义，为 1–80 字符主要展示名；`notes`、照片、模板和告警关联不变。
  `personnel.external_code` 是可选工号/外部编号，去首尾空白、最长 80 字符、空白折为 `null`，
  **不要求全局唯一**，只作业务参考号，不用于主体定位、去重或更新主键，也不替代 `id/code`。
  前端主要展示 `label + code`；工号搜索可能返回多个档案，详情/更新必须使用所选档案内部 `id`。
- 旧档案不生成或补写分类，不猜部门/岗位，不重编号。无附表行的人脸档案显示为未分类。

## 数据与迁移

仅新增 Alembic `0004`（父版本 `0003`）及三个表，不复制、重建或 ALTER 原档案表：

| 表 | 键与用途 |
| --- | --- |
| `personnel_terms` | 稳定字符串 `id`、`kind`、名称、NFC/casefold 名称键、`enabled`、可空自引用 `parent_id` |
| `personnel_profiles` | `subject_id` 为主键且 FK→subjects；可空 external_code/person_type_id/department_id/position_id |
| `personnel_tags` | `(subject_id, tag_id)` 复合主键，多选标签关联 |

`kind` 固定为 `person_type` / `department` / `position` / `tag`，不能修改。
仅部门可设置上级，禁止跨类别父级及循环；同类别同父级名称按 NFC+casefold 唯一，
不同部门下可以有同名小组。数据库唯一索引涵盖根节点的 NULL 父级。
初始人员类型为 `person_type_internal=编内`、`person_type_external=编外`、
`person_type_visitor=临时来访`、`person_type_other=其他`；其他字典为空。
这些是可维护分类项，非用户角色；“主管/项目经理”应建岗位或标签，不与“编内/编外”混为同一字段。

档案删除级联删除自身分类附表；分类项有 FK 引用时限制删除。
不改 Alert 的历史 `code/label` 快照，分类更名不改人物主键、模板、图片或旧告警。

`0004 → 0003` 只删除本包三张附表，**会丢失分类/工号元数据**；旧档案及原关联保留。
降级先移除新增唯一索引、断开新字典自身父子引用，再删除字典，避免同名异部门/自引用阻塞。
再次升级会恢复四个初始类型，不会还原已丢元数据；任何真实升级/降级均须部署方先备份并独立审查。
当前 HOME 依赖/迁移兼容守卫理应拒绝新迁移，不能绕过；生产迁移、代码回滚兼容窗口另行交接。

## 统一档案 API

原列表仍为数组，不改旧响应字段。新建、更新、列表、详情都增加 `personnel`：

```json
{
  "external_code": "EMP-9",
  "person_type_id": "person_type_internal",
  "department_id": "部门稳定ID",
  "position_id": "岗位稳定ID",
  "tag_ids": ["标签稳定ID"],
  "person_type": {"id": "person_type_internal", "kind": "person_type", "name": "编内", "parent_id": null, "enabled": true, "selectable": true},
  "department": {"id": "部门稳定ID", "kind": "department", "name": "开发组", "parent_id": null, "enabled": true, "selectable": true},
  "position": {"id": "岗位稳定ID", "kind": "position", "name": "项目经理", "parent_id": null, "enabled": true, "selectable": true},
  "tags": [{"id": "标签稳定ID", "kind": "tag", "name": "主管", "parent_id": null, "enabled": true, "selectable": true}]
}
```

请求只提交 `external_code/person_type_id/department_id/position_id/tag_ids`，展开名称为响应字段。
三个单选和工号允许 `null`；`tag_ids` 缺省 `[]`、不重复、最多 20 项，ID 长度 1–64。
嵌套对象未知字段拒绝 `422`。空人脸分类返回完整空结构：单值/展开项为 `null`、两个标签数组为 `[]`。
物体档案返回 `personnel: null`，不得提交非空人员元数据。

`PUT /api/subjects/{id}` 对 `personnel` 的规则：

1. **省略**：保留原有分类，包括已停用的引用，兼容旧客户端。
2. **`null`**：清空全部人员元数据。
3. **对象**：整组替换；对象中省略的单值置空、标签置空。客户端应提交表单完整分类状态。

有人员元数据的人脸档案切成物体，必须显式提交 `personnel: null`（或完整空对象）；
只改 `mode` 拒绝 `422/detail=切换为物体档案前须显式清空人员分类`，防止静默丢失。
物体切回人脸缺省未分类，不恢复之前已清空分类；原识别模式切换的模板重建行为保留。

`GET /api/subjects` 可组合筛选：

| 参数 | 语义 |
| --- | --- |
| `mode=face/object`, `enabled=true/false` | 原档案模式与启用状态 |
| `q`（最长 80） | 去首尾空白，code/label/external_code 子串匹配；ASCII 英文大小写不敏感，`%/_` 按字面量匹配 |
| `person_type_id`, `department_id`, `position_id` | 对应稳定字典 ID，组合为 AND |
| `include_subdepartments=true` | 需同时指定 department_id，包含所有下级；缺省精确部门 |
| 重复 `tag_id` | 最多 20 个不重复 ID，要求全部标签都命中 |
| `unclassified=true/false` | 是否完全没有类型/部门/岗位/标签；只填工号仍算未分类 |

任何人员分类/标签/未分类筛选都会限定人脸；因此 `mode=object&unclassified=true` 返回空数组。
停用项仍可用于历史档案筛选。无效或跨类别筛选 ID 返回 `422`，不当作无结果吞掉。
档案接口沿用 `subjects.read` 及写入时同时具备 `subjects.write`。

## 字典 API 与权限

- `GET /api/personnel/dictionaries` → `{person_type: [], department: [], position: [], tag: []}`，
  读需 `subjects.read`，包含停用项以展示旧引用，项格式与上方展开项一致。
- `POST /api/personnel/dictionaries/{kind}` → `201`。
- `PUT /api/personnel/dictionaries/{kind}/{id}` → `200`；全量提交 `{name, enabled, parent_id}`，
  其中 enabled 缺省 true、parent_id 缺省 null；kind/id 不可更改。
- `DELETE /api/personnel/dictionaries/{kind}/{id}` → 未引用 `204`；有档案、标签或子部门引用时
  `409/detail=分类项仍被档案或子部门引用，请停用`。不存在/类别路径不符 `404`。

维护需要现有三个细粒度权限 **subjects.read + subjects.write + accounts.manage**，
并在写事务中重新核当前会话；自定义角色可显式获授该组合，不硬编码角色名称。
仅 subjects.write 的普通档案编辑者不能维护字典；“主管”等岗位不会授予任何账号权限。
保留原 `401/403`、Origin 校验和 `detail` 错误格式。

`enabled` 为字典项本身状态；`selectable` 为自身启用且所有上级部门均启用。
停用父部门不改写子项 enabled，但它们也不可新分配。停用/更名不重写档案或告警。
整组替换时同一档案原有停用 ID 可以原样保留，清空后不能重新分配；
新分配停用项返回 `409/detail=分类项已停用，不能新分配`。
无效/跨类别引用、循环、重复标签、物体写人员元数据返回 `422`。
同类同父名称冲突 `409/detail=同类别同上级的分类名称已存在`。
字典 create/update/delete 记原操作审计，只记录 action/稳定 target ID，不附加工号、姓名等值。

## 验证与剩余边界

定向临时 DB/API 测试（不进入应用 lifespan，不启动模型/摄像头，不访问公网或 HOME）：

```powershell
& 'C:/Users/27308/AppData/Local/Temp/linlang-class-ci-01a24a7b-b97a-7e90-8499-36ff359e52a6/Scripts/python.exe' -m unittest discover -s tests -p test_personnel.py -v
git diff --check
```

覆盖旧 schema/关联保留、自动与显式编号、并发/碰撞、分类生命周期、组合筛选、
权限隔离、停用/删除/父子引用、失败事务原子性、升级降级及 SQLite integrity/FK；
还直接绕过 HTTP 验证 SQLite 根层 NULL/非根同父唯一约束，并行重名请求每个作用域只允许一个成功，
重复显式编号不残留 profile/tag/审计或改写旧档案，相同工号不能变成定位或更新入口。
本包不实现企业 HR、门禁/考勤、审批、有效期自动拦截、SSO、识别模型或训练。
前端表单/字典维护 UI、真实迁移、兼容守卫更新、统一上线与生产验证由后续独立交接负责。
