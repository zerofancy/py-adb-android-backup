# Shell 级 Provider 语义备份/恢复方案

**状态**：待评审
**日期**：2026-12-19
**范围**：短信与彩信、联系人（含头像/群组）、通话记录
**前提**：仅假设 adb shell（uid 2000）级别读写权限，**不假设 root**

---

## 1. 背景与目标

### 1.1 事故背景

现有 `sms.py` / `contacts.py` 通过 root tar 直接覆盖 `/data/data/<pkg>/databases/`
下的数据库文件。该做法已在生产中造成事故（见
`/home/zero/Project/Default/sms_backup/备份恢复兼容性问题报告.md`）：

- 跨设备恢复时把源机的 `mmssms.db` 裸覆盖到目标机，schema 与目标 TelephonyProvider
  不兼容（缺失 `sms_all`/`pdu_all` 视图、`sms` 表少 3 列），系统短信应用**启动即崩溃**
  （`no such table: pdu_all`），且二次故障导致 `com.android.phone` 连带崩溃
- 根因：db 文件结构是 TelephonyProvider 的**私有实现**，文件本身无版本协商机制，
  绕过 Provider 写文件等于在其不知情时换掉它的数据

### 1.2 目标

| # | 目标 | 说明 |
|---|---|---|
| G1 | **去 root** | 三项数据（短信/联系人/通话记录）在无 root 设备上可用，不再禁用 |
| G2 | **消灭 schema 兼容问题** | 数据以语义行流动，schema 由目标端 Provider 自己解释，跨机型/跨版本天然兼容 |
| G3 | **会话语义正确** | thread/会话由目标端 Provider 重建，不继承源机 thread 状态 |
| G4 | **可回滚、可自检** | 恢复失败可按记录回滚；恢复后自动做 Provider 层自检 |

### 1.3 非目标

- 应用数据（apps）仍需 root，本方案不涉及
- 不实现恢复期间的"合并去重进已有会话"的复杂 UI（首期只提供两种简单模式，见 §6.2）
- 不保证导出文件与第三方工具互通（格式自定义，但结构上预留互通性，见 §7）

---

## 2. 权限模型

### 2.1 能力矩阵（本方案依赖的 shell 能力）

| 能力 | 命令 | 预期 | 备注 |
|---|---|---|---|
| 读短信 | `content query --uri content://sms` | ✅ | shell 持有 READ_SMS |
| 写短信 | `content insert --uri content://sms ...` | ✅ 需验证 | WRITE_SMS 在 shell 上的授予情况是**首要验证项**（V1） |
| 读/写联系人 | `content` on `content://com.android.contacts/*` | ✅ | READ/WRITE_CONTACTS |
| 读/写通话记录 | `content` on `content://call_log/calls` | ✅ | READ/WRITE_CALL_LOG |
| 流式读 blob | `content read --uri ...` | ⚠️ 版本相关 | Android 11+ 的 content 命令支持；缺失时降级见 §5.3 |
| 流式写 blob | `content write --uri ...` | ⚠️ 版本相关 | 同上 |
| 进程冻结 | `am force-stop <pkg>` | ✅ | shell 可用，用于备份一致性快照与恢复期间静默 |
| 进程启动自检 | `monkey -p <pkg> 1` / `am start` | ✅ 可选 | 仅用于恢复后的可选冒烟测试 |

**关键区别**：root 路线访问的是**文件**（受 DAC/SELinux 约束），shell 路线访问的是
**Provider 接口**（受 Android 权限约束）。shell 写不进 `/data/user/0/...`（0700，
属主是应用 uid），但能读写 Provider 暴露的 content URI——这正是本方案的立足点。

### 2.2 权限预检（进入备份/恢复前执行）

```bash
# 读预检（任一失败 → 禁用对应项，UI 提示）
adb shell content query --uri content://sms --projection _id --where "_id=0"
adb shell content query --uri content://com.android.contacts/contacts --projection _id --where "_id=0"
adb shell content query --uri content://call_log/calls --projection _id --where "_id=0"

# 写预检（插入占位行 → 立即删除；失败 → 禁用对应恢复项）
adb shell content insert --uri content://sms/inbox \
  --bind address:s:0 --bind body:s:_restore_preflight_ --bind type:i:1 --bind date:l:0
adb shell content delete --uri content://sms --where "body='_restore_preflight_'"
```

预检结果写入进度 UI，并作为 `SUPPORTED_ITEMS` 可勾选性的依据（替代目前"一刀切
requires_root"的判断，见 §8）。

> 预检命令本身需在真机跑通（V1/V2 验证项）。若目标 ROM 收紧了 shell 权限
> （部分国产 ROM 有此先例），该项降级为"需要 root 才可用"，走旧 tar 路径作为兜底。

---

## 3. 总体架构

```
备份（读）                                  恢复（写）
─────────                                  ─────────
force-stop 相关进程（一致性快照）            权限预检 + 记录回滚锚点
   │                                          │
   ▼                                          ▼
content query（_id 锚定单列投影）           content insert（按表逐行）
   │                                          │
   ▼                                          ▼
语义导出：JSONL + 附件文件                 目标端 Provider 重建 thread/触发器
   │                                          │
   ▼                                          ▼
manifest.json（格式版本/计数/设备指纹）     自检：count 对账 + content://mms-sms 查询
```

**核心原则**：导出的是"行"，不是"库"；恢复走的是 Provider API，不是文件。
schema 兼容问题在导出那一刻就消失了——两端各自的 Provider 只解释自己认识的东西。

### 3.1 备份目录结构（新格式）

```
backup-YYYYMMDD-HHMMSS/
├── manifest.json                    # 顶层（已有结构不变）
├── sms/
│   ├── manifest.json                # 项级：format_version、设备、各类计数
│   ├── sms.jsonl                    # 短信语义行（UTF-8，每行一个 JSON 对象）
│   ├── mms.jsonl                    # 彩信元数据（pdu 列 + addr/part 索引）
│   └── parts/                       # 彩信附件二进制
│       └── <pdu_id>_<part_id>.bin
├── contacts/
│   ├── manifest.json
│   └── contacts.vcf                 # 标准 vCard 4.0（含 PHOTO、群组成员关系）
└── calllog/
    ├── manifest.json
    └── calllog.jsonl
```

项级 `manifest.json` 必含字段：

```json
{
  "format_version": 1,
  "channel": "provider",              // 区分旧 tar 格式（"raw_db"）
  "created_at": "...",
  "source_device": {"release": "...", "sdk": "...", "fingerprint": "..."},
  "counts": {"sms": 292, "mms": 17, "parts": 12, "contacts": 159, "calls": 88},
  "columns": {"sms": ["_id", "thread_id", "..."]},   // 导出时实际存在的列
  "files": ["sms.jsonl", "mms.jsonl", "parts/"]
}
```

`channel: "provider"` 是恢复侧的分派依据：旧备份（tar/db 文件）走 root 老路径，
新备份走本方案；`columns` 字段用于恢复时做列交集（目标端多出的列用默认值，
缺失的列跳过——**列映射即在此完成**）。

---

## 4. 读取策略：`_id` 锚定单列投影

### 4.1 问题

`content query` 的输出格式为 `Row: N col=val, col=val`，**值不做转义**。
短信 body、MMS subject 等自由文本中一旦出现 `", "`，按分隔符切列就会错位。
这是所有基于 `content` CLI 方案的核心解析难题。

### 4.2 方案

**每个列单独发一次投影查询，且投影固定为 `_id, <目标列>`：**

```bash
adb shell content query --uri content://sms --projection _id,body
# 输出形如：
# Row: 0 _id=15, hello, world with, commas
# Row: 1 _id=16, next message
```

解析规则（Python 侧）：

1. 每行用锚定正则 `^Row: \d+ _id=(\d+), (.*)$` 切分；`_id` 是数字且恒为第一列，
   其后的**全部剩余文本都是值原样**——值里含 `", "`、`"="`、`"#"` 都不受影响
2. 不匹配 `^Row: \d+ ` 的行视为上一行值的续行（值内含 `\n`），拼接回去
3. 各列结果按 `_id` 形成 `dict[_id][col] = value`，**按主键对齐，不依赖行序**
4. NULL 与空串的区分存疑（V4 验证项）；首期按"无法区分则视为空串"处理并记录

### 4.3 成本

每个表 = 列数次 binder 调用（不是每行一次）。短信 34 列 + pdu 39 列 + part 15 列
+ addr 9 列 ≈ 100 次查询拉全一台设备的短信库，开销可忽略。

### 4.4 一致性

查询期间若目标端有写入，各列快照可能不一致。缓解：

- 备份开始前 `am force-stop` 掉所有短信类应用 + Provider（shell 可用，见 §5.1）
- 每列查询后核对行数，不一致则整表重查（重试上限 3 次）

---

## 5. 各项备份流程

### 5.1 短信与彩信

```
1. 预检（§2.2）
2. 读取设备信息（getprop，沿用现有 _get_device_info）
3. force-stop：EXTRA_SMS_PACKAGES 全部 + PKG（复用现有列表）
   → 静默 0.8s → 保证 DB/WAL 静态，各列快照一致
4. 读 sms 表全列（§4）→ sms.jsonl（去掉 _id、thread_id 两个纯本地字段，
   保留其余全部语义列；sub_id 保留但标记为"运行时值，恢复时不透传"）
5. 读 pdu / addr / part 表 → mms.jsonl（pdu 行 + addr 关联 + part 元数据）
6. 附件拉取：对每个含 data blob 的 part 执行
   adb shell content read --uri content://mms/part/<id> > parts/<pdu>_<part>.bin
   （content read 不可用时 → V3 降级策略）
7. 重启相关进程（am force-stop PKG，下次打开短信 App 自动加载）
8. 写 manifest.json（含各表计数）
```

**不导出的表**（瞬态运行时状态，本就不该备份）：`raw`、`sr_pending`、`rate`、
`pending_msgs`、`verification_*`、`words*`（全文索引，目标端可重建）。
这与事故报告中"62 vs 24 张表"的分析一致：无公开 URI 的表基本都是瞬态状态。

### 5.2 联系人 + 通话记录

联系人导出为**标准 vCard 4.0**（系统联系人 App 原生可导入，互通性最好）：

```
1. 预检
2. force-stop com.android.providers.contacts（一致性快照）
3. content query 读以下 URI（均用 §4 解析）：
   - content://com.android.contacts/contacts        （主表）
   - content://com.android.contacts/raw_contacts
   - content://com.android.contacts/data             （全部 data1..data15 + mimetype）
   - content://com.android.contacts/groups           （群组）
   - 头像：content read --uri content://com.android.contacts/data/<photo_row_id>
4. Python 侧组装 vCard：
   - 姓名/电话/邮箱/地址/备注/生日 → 标准字段
   - mimetype=photo → PHOTO;ENCODING=b;BASE64:<...>
   - mimetype=group_membership → 组装到 vCard CATEGORIES 或单独 groups.vcf
5. 通话记录：content://call_log/calls 全列 → calllog.jsonl
```

> 为什么不用系统自带的 vCard 导入导出？系统 UI 的导出入口（联系人 App 的
> "导出到存储"）无法被 shell 脚本可靠驱动（各厂商组件/文案不同），且导出位置
> 不可控。自行从 Provider 组装 vCard 是可控且标准的做法。

### 5.3 blob 读写降级链

`content read` / `content write` 子命令在旧版 content 工具上可能不存在：

| 优先级 | 手段 | 条件 |
|---|---|---|
| 1 | `content read/write --uri` | Android 11+ / 新 platform-tools |
| 2 | 附件降级：只导出 part 元数据，`data` 留空，manifest 标记 `attachments_truncated: true` | 任意 |
| 3 | （升级路径）随工具附带 helper，走 `app_process` 以 shell uid 执行 dex，直接用 ContentResolver 读 blob | 任意，但增加构件复杂度 |

首期按 1+2 实施；3 作为性能/能力不够时的演进方向（§9 Phase 4）。

---

## 6. 恢复流程

### 6.1 通用骨架

```
1. 读 manifest：channel != "provider" → 走旧 root tar 路径（兼容老备份）
   format_version 不认识 → 拒绝并提示升级工具
2. 写预检（§2.2）；失败 → 禁用该项并明确报错（不做半吊子恢复）
3. 记录回滚锚点：对每张目标表查 MAX(_id)（单列投影查询），存入 restore_state
4. force-stop 全部相关应用 + Provider（恢复期间静默，避免通知轰炸与并发写）
5. 按 manifest.columns ∩ 目标端实际列 做列交集：
   - 目标端多出的列 → 不传（用 Provider 默认值）
   - 备份多出的列（目标端没有）→ 跳过并计入 warning
   - sub_id → 不传（运行时分配，源机的值无效）
   - _id / thread_id → 不传（由目标端分配/重建）
6. 逐行 content insert（批量封装见 §7.2）
7. 自检（§6.4）
8. force-stop PKG 一次，让 Provider 重新加载
```

### 6.2 短信恢复：thread 重建（关键设计点）

**不传 `thread_id`**，改为每地址先获取/创建目标端会话：

```bash
# 查询或创建会话（TelephonyProvider 的标准线程入口）
adb shell content query --uri "content://mms-sms/threadID?recipient=13800138000"
# → Row: 0 thread_id=42
```

然后 `content insert --uri content://sms/inbox --bind thread_id:i:42 ...`。
这样会话归属、snippet、未读数全部由目标端 Provider 计算——**这正是事故的反面**：
源机的 thread 状态（159 个会话的归属关系）不再被搬运，目标端自洽。

恢复模式（UI 二选一）：

| 模式 | 实现 | 适用 |
|---|---|---|
| **合并**（默认） | 先读目标端现有行，按 `(address, date, body)` 指纹去重，只插缺失行 | 换机保留现有数据 |
| **清空后恢复** | 先记锚点 → `content delete --uri content://sms --where "1=1"` 等 → 全量插入 | 迁移到干净设备 |

### 6.3 联系人 / 彩信 / 通话记录恢复

- **联系人**：`content insert --uri content://com.android.contacts/raw_contacts`
  （不带 account → 建本地联系人）取回新 raw_contact_id → 逐条 insert data 行
  （mimetype + data1..15）→ PHOTO 用 `content write --uri .../data/<id>` 写回。
  模式同样提供"合并（按电话号码/邮箱指纹去重）/ 清空后恢复"。
  群组：先建 groups 行，再插 membership data 行。
- **彩信**：insert pdu 行取回新 id → 文本 part 直接 insert data 行 → 媒体 part
  insert 空行后 `content write --uri content://mms/<id>/part/<part_id>` 写二进制。
  （MMS 写入路径是全方案中**最不确定**的部分，列为 V3 验证项；验证不过则首期
  MMS 降级为"只读备份 + 提示不支持恢复"，SMS 不受影响。）
- **通话记录**：`content insert --uri content://call_log/calls`，列映射同 §6.1 第 5 步。

### 6.4 自检（恢复成功判定，对应事故报告第七节第 4 条）

```bash
# 1) 计数对账：插入行数 vs Provider 实际行数（±允许误差 0）
adb shell content query --uri content://sms --projection _id      # 数行数
# 2) Provider 层功能查询（事故中崩溃的正是这条链路）
adb shell content query --uri "content://mms-sms/conversations"
# 3) 可选冒烟：拉起短信 App（失败仅告警，不判定恢复失败）
adb shell monkey -p com.android.mms 1
```

三项中 1、2 必须通过才算恢复成功；不通过 → 触发回滚。

### 6.5 回滚

- **首选**：按 §6.1 第 3 步的锚点，`content delete --where "_id > <anchor>"`
  （恢复期间应用已 force-stop，锚点后新增行即本次插入的行）
- 联系人/通话记录同理，各表独立锚点
- 回滚本身也要自检（count 回到锚点值）
- 若回滚也失败 → 明确提示用户数据处于中间态，并给出旧 tar 路径预备份（root 时）

---

## 7. 性能设计

### 7.1 读侧

每表 = 列数次查询，总量 ~100-150 次 binder 调用，瓶颈只在 `adb shell` 进程
启动（~30-80ms/次）→ 总计 **10-15 秒**级别，可接受，无需优化。

### 7.2 写侧：批量 shell 封装（关键）

朴素实现每行一次 `adb shell content insert`：1 万条短信 ≈ 1 万次 adb 往返
≈ **15-20 分钟**，不可接受。

**方案**：把 N 条 insert 语句拼成一条 shell 命令，分号连接，一次 `adb shell`
执行：

```bash
adb shell "content insert --uri content://sms/inbox --bind ...; content insert ...; ..."
```

- 批大小按**字节预算**控制：单条命令 ≤ 64KB（避开 shell ARG_MAX，并给转义留余量）
- body 等值用 POSIX 单引号转义（`'` → `'\''`），换行原样保留
- 每批解析输出核对 `Inserted:` 行数与预期一致，不一致则该批降级为逐条执行定位坏行
- 进度 UI 按批上报（`已插入 3200/10000`）

预估已过时：**实测（§10.1 V7）**显示 content 命令进程冷启动 ≈1.06s/条
主导吞吐，并行 K=8 后 1 万条 ≈45 分钟；对账与窗口合并等优化见 §10.1。

### 7.3 通知风暴抑制

恢复期间所有短信/联系人应用处于 force-stop 状态，Provider 的 `notifyChange`
没有监听者；恢复完成统一 force-stop Provider 后由用户主动打开。避免了逐条
insert 触发的 UI 刷新与通知轰炸。

---

## 8. 与现有代码的集成

### 8.1 模块划分

```
android_backup/
├── content.py            # 新增：content CLI 封装
│   ├── query_col(uri, col, where=None) -> dict[_id, value]   # §4 锚定解析
│   ├── query_all(uri, cols) -> list[dict]
│   ├── insert_batch(uri, rows, batch_bytes=64*1024) -> list[int]  # §7.2
│   ├── delete_where(uri, where)
│   ├── read_blob(uri) -> bytes / write_blob(uri, data)
│   ├── preflight_read(uris) / preflight_write(uri, sample)   # §2.2
│   └── get_or_create_thread(recipient) -> int                # §6.2
├── sms.py               # 重写：backup/restore 改走 content.py；
│                         #   旧 tar 路径保留为 _legacy_backup/_legacy_restore（root 兜底）
├── contacts.py          # 重写：同上；新增 vCard 组装/解析（或引入 vobject 依赖）
├── calllog.py           # 新增（可选独立项，或并入 contacts 项）
└── ...（apps/photos/ui 不变）
```

### 8.2 标志位变化

| 位置 | 现状 | 改后 |
|---|---|---|
| `backup.py` `SUPPORTED_ITEMS` | sms/contacts `requires_root: True` | 改为 `access: "provider"`；运行时按 §2.2 预检结果禁用，root 不再是前提 |
| `restore.py` `ITEM_REQUIRES_ROOT` | sms/contacts `True` | 同上 |
| `backup.py` L84-88 无 root 警告文案 | "应用/联系人/短信需要 root，已禁用" | 改为"仅应用备份需要 root" |
| `restore.py` L109-113 | 同上 | 同上 |
| 顶层 `manifest.json` | `has_root` | 保留；项级 manifest 新增 `channel` 字段用于分派 |

### 8.3 兼容性

- **老备份（tar/db 文件）**：项级 manifest 无 `channel` 或 `channel == "raw_db"`
  → 走现有 root tar 路径，行为不变（含跨版本警告与预备份回滚）
- **root 设备**：默认走新 provider 路径（更安全）；可在 UI 提供"旧格式恢复"入口
- `requires_root` 字段暂不删除，apps 项仍在用

### 8.4 非 GUI（CLI）模式（已实现，与本方案配套）

`backup.py` / `restore.py` 支持 `--cli`：不启动 Web 服务、不打开浏览器，全部信息
输出到控制台，交互项由参数/标准输入应答，便于脚本与 AI 操作：

```bash
python backup.py --cli --items sms,contacts --yes     # 备份（免确认）
python restore.py <备份目录> --cli --items sms --yes  # 恢复
python backup.py --list-items                         # 发现可用项
```

- `--items` 顶层范围；`--select` 收窄子范围（相册/包名）；`--yes` 自动应答所有
  确认类提问（含跨版本风险确认、预备份失败确认）；`--output` 指定备份父目录
- 退出码：`0` 全部成功、`1` 失败/取消、`2` 部分项失败
- 非交互环境（无 TTY 且未传 `--yes`）对提问明确报错退出，不挂起
- Provider 方案落地后，§2.2 权限预检的通过/失败、§6.4 自检结果均经该模式输出，
  AI 一条命令即可完成"备份→恢复→自检"闭环

---

## 9. 分阶段实施

| Phase | 内容 | 验证门 |
|---|---|---|
| **0** | 真机验证清单（§10）全部跑通 | V1-V5 有结论 |
| **1** | `content.py` + SMS 备份/恢复 + 自检/回滚 | 万条级性能基准达标（§7.2） |
| **2** | 通话记录 + 联系人（vCard 组装/解析，头像，不含群组） | 与系统联系人 App 导入的 vCard 互通 |
| **3** | 彩信（pdu/part/附件读写）+ 群组 | V3 通过；不通过则 MMS 只读降级 |
| **4** | （可选演进）`app_process` helper dex：单进程 JSON 输出、blob 原生读写、批量事务 | 前置阶段实测性能/能力不足时才启动 |

---

## 10. Phase 0 真机验证结果（2026-12-19，nubia P0110 / Android 16 / SDK 36）

| # | 验证项 | 结果 | 关键结论 |
|---|---|---|---|
| V1 | shell 读写短信 | ✅ | **量产 ROM 将 shell 的 `WRITE_SMS` AppOps 设为 ignore**：`content insert` 返回 exit=0 但行被 Provider 经 AppOps **静默丢弃**。恢复/预检前必须 `appops set com.android.shell WRITE_SMS allow`（已内置到 `content.preflight_write_sms()`，root uid 下同样生效） |
| V2 | 联系人/通话记录读写 | ✅ | raw_contacts、data、call_log 插入/读回/删除均正常，无 AppOps 障碍 |
| V3 | blob 流式读写 | ✅（有形态约束） | **必须用全局 part URI**：`content://mms/part/<id>` 读写正常；per-pdu 形式 `content://mms/<mid>/part/<id>` 读写触发 Provider NPE。写入时 Provider 自动分配 `_data = /data/user_de/0/<pkg>/app_parts/PART_<时间戳>` 并落文件，**禁止**外部指定 `_data`（update 会被忽略） |
| V4 | `content query` 解析边界 | ✅ | 实测修掉两个解析 bug：① 值带 `<col>=` 前缀需剥除；② `_id` 自投影须用单列 `_id` 而非 `_id:_id`。4 个用例（含 `", "`、`=`、换行、emoji、以列名开头的值）全部通过 |
| V5 | `content insert` 返回值 | ✅ | **不输出任何内容**（无 "Inserted:" 行）→ 新行 id 只能靠 `_id > max_seen` 计数推得；插入验证一律走计数对账 |
| V6 | threadID URI | ✅ | `content://mms-sms/threadID?recipient=X` 返回列名为 **`_id`**（即 thread_id）；多收件人逗号分隔可用；**副作用：查询即建会话**（无消息的空会话可能残留） |
| V7 | 性能基准 | ✅（见 §10.1） | 48KB 批次会把设备 shell 打挂（adb `error: closed`，疑为 su 二次转义后超 ARG_MAX）→ 降为 **8KB** + `&&` 短路 + 落库计数对账 |
| V8 | 崩溃回归 | ✅ | 恢复后 `content://mms-sms/conversations` 自检通过；短信 App 可正常打开（无 `no such table` 类崩溃） |
| V9 | 厂商差异（nubia 特有） | ✅（已适配） | 见 §10.2 差异清单 |

### 10.1 恢复可靠性设计（实测教训固化）

1. **批次策略**：`DEFAULT_BATCH_BYTES = 8KB`（su 模式下 `su -c` 会对整条命令做二次单引号转义，48KB 内层 → 超设备 argv 上限 → shell 进程死亡、adb `error: closed`）。
2. **执行语义**：组内并行（`&`+`wait`，`PARALLELISM=8`）+ 组后按 `_id > max_seen` 查新增行数对账：
   - 新增 == 批大小 → 成功；
   - 新增 < 批大小 → 提供 `exists_check` 时逐条核对定位（仅失败路径付查询成本），缺失单条重跑并验证 +1，仍无新增 → **静默丢弃**（AppOps/去重类）→ 抛错或按模式跳过；
   - 新增 > 批大小 → 恢复期间并发写入 → 抛错。
   保证每条语句恰好执行一次，静默丢弃不再被掩盖。
3. **单行插入验证**：MMS pdu/part 插入后立即对账（pdu 静默丢弃会导致 parts 挂错父行）。
4. **replace 模式**：root 下走 SQL 导行（§10.3，单事务近原子）；content 通道的
   replace 在演练中实战验证（快照/锚点回滚路径在 P0110 批次故障中实战成功）。

**V7 性能实测（NX888J，2026-12-20）**：

| 项 | 数值 |
|---|---|
| `content` 单次调用成本 | **≈1.06s**（app_process 冷启动；adb 往返仅 20ms，可忽略） |
| 顺序批量 | ≈0.7 条/秒 → 1万条 ≈ 2.5 小时 |
| **并行批量（K=8，现方案）** | **≈3.7 条/秒 → 1000 条 270s，1万条 ≈ 45 分钟**（5.3×） |
| root SQL 导行通道 | 秒级（1 pull + 单事务 + 1 push） |
| spec 原门槛（1万 ≤ 2 分钟） | content 通道**原理上不可达**（进程启动主导）；需 Phase 4 常驻 helper（`app_process` 常驻 dex，进程内批量 insert，需 d8 工具链）或 root SQL 通道 |

> 优化余量（未实施，留作 future work）：对账查询按窗口合并（每 4 组一查，
> 摊薄 1.06s/次的计数成本，约再 ×1.4）；PARALLELISM 提到 12-16（内存换吞吐）。

### 10.2 nubia P0110 差异清单（已适配）

| 差异 | 影响 | 适配 |
|---|---|---|
| `content://sms` 可见集 = `sub_id IN (活跃槽) OR address IN (紧急号)`，且 `sms_no_verify_code` 视图**滤掉验证码类短信**：库内 128 行仅 107 行可见（21 行全是 OTP） | 无 root 读备份丢 16% 行 | root 通道直读 sqlite 全量；manifest 记 `read_channel` |
| `content://mms` 走受限视图 `(msg_box IN (1,2)) AND (m_type != 130)`（与事故报告 `pdu_restricted` 定义一致） | 草稿/部分已发送 pdu 经 content 不可见 | 同上，root 直读覆盖；content 通道在 manifest `notes` 声明 |
| `part` 表无 `data` BLOB 列，二进制内容 = `_data TEXT` 指向 `app_parts/PART_<ts>` 文件（user_de） | 标准"写 data 列"思路不适用 | 读：root 拉文件 / content `read` 全局 URI；写：insert part 行后 `content write` 全局 URI（Provider 自动建文件+回填 `_data`） |
| 短信表 31 列（异机 34 列，差 `contains_otp`/`read_restriction`/`tr_id`） | 跨设备列差异 | 备份存 `column_types`，恢复做列交集（§6.1 第 5 步） |
| 不带 `sub_id` 的短信插入 → Provider 取默认槽且**可见** | — | 恢复不透传 `sub_id`（sms），彩信显式传 `-1`（实测可见） |

### 10.3 OEM 内容去重（Phase 0 最重要发现，驱动通道分层）

**现象（P0110/Android 16 实测）**：`content insert` 插入与表中某行
`address+body` 相同的短信时，返回 exit=0 但**行被静默拒绝**——按
`(address, body)` 去重、**忽略 date**（同文换 date 也被拒）。更棘手的是：

- 实验：删除该行并经 root 直查确认**全库无此 body** 后，重插仍被拒；
- `force-stop` Provider（进程重启）后重插**仍被拒**；
- → 去重目标持久化于库内某处（疑 `raw.pdu`/FTS 编码 blob，UTF-8 LIKE
  扫不到；`raw`/FTS 列名未命中搜索），非进程内存，**无法通过 content 通道清除**。
- 对照：**NX888J/Android 17 无此行为**（删后同文重插成功）——属 OEM/版本差异。

**影响**：
- **merge**：目标已有等价内容 → 插入被拒 → 存在误报失败风险。
- **replace（清空后重插）**：清空只删 `sms` 表行，去重目标残留 →
  重插同内容被拒 → 恢复不完整/失败。P0110 上 replace 演练因此失败两次。

**对策（已实现的通道分层）**：

| 场景 | 通道 | 理由 |
|---|---|---|
| merge（默认） | content 通道 + **双指纹**（精确 `(addr,date,body)` + 等价 `(addr,body)`）+ 被拒行按"等价重复"跳过 | 目标已有等价内容时 Provider 本就拒绝，语义上数据已在；双指纹使绝大多数被拒在插入前就跳过 |
| replace + root | **SQL 导行**（pull 库副本 → 本地事务 DELETE+INSERT → push 回 → content write 补二进制附件） | 直接绕过 Provider 插入钩子：无去重、**单事务近原子**、清空含隐藏行、秒级；列交集 + `column_types` 保证 schema 由目标端表定义（pragma），thread 仍经 `content://mms-sms/threadID` 预解析（**必须在拉库前**，否则推回会抹掉新建线程行）；触发器照常联动 threads/FTS |
| replace + 无 root | content 通道 + 清空 + 锚点回滚（无快照，已前置警告） | 无 SQL 通路；本机若存在 OEM 去重可能因个别行被拒而失败（NX888J 实测无此去重，可完整走通） |

> 教训固化：批量插入必须**落库计数对账**（`_id > max_seen` 增量核对），
> 否则 AppOps 静默丢弃与 OEM 去重都会被 `exit=0` 掩盖（§10.1）。

### 10.4 NX888J 实测（事故机，Android 17 / SDK 37 / 无 root，2026-12-20）

**Phase 0**：V1（WRITE_SMS 预检）、V2（联系人/通话记录读写 + 不存在列探测）、
V3（blob 往返）、V4（解析 4 用例）、V6（threadID/多收件人）全部通过；
单卡 sub=1，`sub_id IN ('1','-1')` 过滤（sub=2 行不可见）。

**核心发现**：

1. **OEM 持久内容去重（与 §10.3 同机制，本机证据链完整）**：
   - 按 `(address, body)` 拒绝插入，**目标不在 Provider 数据目录内**——
     `pm clear com.android.providers.telephony` 清库重建后依然拒绝；
   - 证据：合成内容70/70 全过；曾存在于本机的内容（含事故前本机真实收信、
     事故恢复写入过的内容）全部被拒；`sub_id` 各变体均无效；
   - SIM 在 P0110/NX888J 间换用 → 跨机恢复时"本机曾收到过的"（78条）被拒、
     "只在对端收到过的"（50条）可写入——**用户日常换机场景必然命中**。
   - **无 root 无法绕过**（content 是唯一写通道）→ merge 跳过+警示（已实现）；
     **无 root replace 在"曾收过同内容"的设备上必然不完整**（保持硬失败+文档
     声明；全新手机迁移场景不受影响）。root 设备 replace 走 SQL 导行不受影响。
   - 事故机原有一条短信因此无法经 content 重插（内容在去重记录中），
     已备份于本地 `backup-20261219-231840/sms/sms.jsonl`。

2. **`pm clear` 重建条件**：清库后**裸 `content` 查询不触发重建**
   （SQLITE_CANTOPEN "Directory doesn't exist"），需拉起默认短信应用
   （com.android.mms）才重建 databases 目录与 schema——与事故报告
   "pm clear 后 Provider 重建90对象"互为印证，但触发方是短信应用。

3. **`content://mms-sms/conversations` 在本构建静态损坏**：
   sms 分支 SQL 引用 `sms_no_verify_code` 不存在的 `rcs_message_id` 列
   （OEM RCS 合并改造漏改），**与数据无关、任何行数下必报错**；
   短信 App 列表因此显示"暂无短信"（App 侧 colsMap 亦大量 RCS 列映射失败）。
   构建指纹 `20261219.041237`（事故次日新版本）——显示问题归因 OEM 构建，
   **非恢复引入**；App 启动无崩溃（事故的崩溃症状已消除）。

4. **`content` 命令报错仍退出 0**：Provider 异常只打 stderr →
   `check=True` 拦不住，自检会"空过"。已修：`content._run` 扫描
   `Error while accessing provider` 标记主动抛错；conversations 自检改为
   **软校验**（计数与逐批对账为硬校验，链路问题仅告警不回滚，避免
   §10.4-3 的 OEM bug 误杀正确恢复）。

5. **演练结果（事故场景跨机恢复 P0110→NX888J，merge）**：
   128 条中50条写入成功、79条被去重拒绝（警示明确）、MMS 同策略跳过、
   逐批对账与终态计数通过、**短信 App 启动无任何 crash 日志**——
   事故报告的崩溃问题在语义恢复路径下不复存在（schema 由目标端自建）。

6. **联系人/通话记录全流程演练（无 root）**：
   造数（5 联系人含结构化姓名/多号码/邮箱/备注转义/ORG+TITLE/群组成员/
   1 头像 + 2 通话记录）→ 备份 → merge（5+2 全量去重跳过，幂等）→
   **replace（清空+全量重导+群组同名复用+双计数自检通过）** →
   重导出与 replace 前 **vCard 逐字节一致**、calllog 仅自增 `_id` 差异
   → 清理回原始 0/0/0。vCard 字段映射（N/TEL 类型/EMAIL/NOTE 转义/
   ORG+TITLE/CATEGORIES）全部验证。
   - **头像写回不支持**：`content write` 到 `data/<row>` 与
     `contacts/<id>/photo` 均 `FileNotFoundException: No files supported`，
     `content` 也无 blob 绑定 → 头像恢复走设计好的降级路径（备份跳过
     photos_skipped / 恢复删空行+警示），姓名等字段不受影响。
   - **NULL 打印大小写**：本构建 content 将 NULL 打印为大写 `"NULL"`
     （AOSP 为小写）→ 解析改为大小写不敏感（值恰为字面 null/NULL 的
     真数据会被当 NULL，已在代码注释声明取舍）。

---

## 11. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 目标 ROM 收紧 shell 权限（V1/V2 失败） | 方案根基动摇 | 降级：该项回退 root tar 路径；root 设备不受影响 |
| WRITE_SMS 实际不可从 shell 授予 | 短信恢复不可用 | 尝试 `pm grant`（若是运行时权限）；仍失败 → 需 root 或 helper 走默认短信应用角色 |
| `content write` 缺失（旧 Android） | 附件/头像不可恢复 | §5.3 降级链，manifest 标记 truncated |
| 逐条 insert 触发厂商 Provider 额外校验 | 恢复失败率上升 | 批次内降级逐条定位；失败行记入 `failed_rows.jsonl` 供人工处理 |
| 万条级性能不达标 | UX 差 | Phase 4 helper（进程内 ContentResolver，无 adb 往返） |
| vCard 组装与厂商联系人 App 不互通 | 导入后字段错乱 | Phase 2 验收加"系统 App 导入回读比对"用例 |

---

## 12. 结论

以 shell 级权限、走 Provider 语义接口做短信/联系人/通话记录备份恢复：

1. **不依赖 root**——三项数据在无 root 设备上首次可用（apps 仍需 root）
2. **从根上消灭 schema 兼容事故**——数据以语义行流动，目标端 Provider 自建
   schema/会话/触发器，正是事故报告第七节四条修复建议的收敛形态
3. **代价可控**——读侧 ~150 次 binder 调用；写侧靠批量 shell 封装压到分钟级；
   blob 流式接口与 WRITE_SMS 授予情况需真机验证（Phase 0 硬前置）
4. **可渐进落地**——5 个 Phase 各有验证门，旧格式/root 路径全程保留为兜底
