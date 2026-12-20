# py-adb-android-backup

基于 ADB 的 Android 设备备份与恢复工具，提供 Web 界面操作。

## 功能特性

- **数据备份**：通过 ADB 备份 Android 设备数据（WiFi 配置、应用数据等）
- **数据恢复**：将备份数据恢复到 Android 设备
- **Root 检测**：自动检测设备 Root 状态，非 Root 模式下自动禁用需要 Root 的功能
- **Web 界面**：使用 PyWebIO 提供友好的浏览器操作界面
- **CLI 模式**：`--cli` 非 GUI 运行，全部信息输出到控制台，退出码语义化，便于脚本与 AI 操作
- **备份管理**：生成 manifest.json 记录备份元数据，便于追踪和管理

## 系统要求

- Python 3.7+
- ADB（Android Debug Bridge）已安装并添加到 PATH
- Android 设备已启用 USB 调试

## 安装

1. 克隆项目：
```bash
git clone <repository-url>
cd py-adb-android-backup
```

2. 安装依赖：
```bash
pip install -r requirements.txt
```

## 使用方法

### 备份数据

```bash
python backup.py
```

启动后会自动打开浏览器，显示 Web 界面：
1. 工具会自动检测已连接的 Android 设备
2. 检查设备 Root 状态
3. 显示可备份的数据项（非 Root 设备会禁用需要 Root 的项目）
4. 选择备份类别，再依次完成相册目录、应用等详细范围选择
5. 查看范围汇总，点击“开始备份”（或取消）；此前不会创建备份目录或传输数据
6. 程序连续执行备份，无需再次选择或确认，结果保存在 `backup-YYYYMMDD-HHMMSS` 目录中；失败会记录并继续其他可执行项目

### 恢复数据

```bash
# 方式 1：命令行指定备份目录
python restore.py /path/to/backup-directory

# 方式 2：交互式输入
python restore.py
```

启动后会自动打开浏览器，显示 Web 界面：
1. 工具会自动检测已连接的 Android 设备
2. 读取备份目录中的 manifest.json
3. 显示可恢复的数据项
4. 选择要恢复的数据范围
5. 执行恢复操作

### 非 GUI（CLI）模式

两个入口均支持 `--cli`：不启动 Web 服务、不打开浏览器，全部信息输出到控制台，
便于脚本化与 AI 自动操作。

```bash
# 列出可用项（id / 是否需 root / 标签）
python backup.py --list-items
python restore.py --list-items

# 备份：全部可用项（当前目录下生成 backup-<时间戳>/）
python backup.py --cli --yes

# 备份：只备短信与联系人，输出到指定父目录
python backup.py --cli --items sms,contacts --output /path/to/backups --yes

# 备份：应用项并只选两个包（--select 收窄子范围；相册同理，值为目录相对路径）
python backup.py --cli --items apps --select com.foo,com.bar --yes

# 恢复：从备份目录恢复短信
python restore.py /path/to/backup-20261005-214141 --cli --items sms --yes

# 恢复模式：merge=合并去重（默认），replace=清空后恢复（有 root 时自动预备份可回滚）
python restore.py /path/to/backup-xxx --cli --items sms --yes --mode replace
```

参数说明：

| 参数 | 说明 |
|---|---|
| `--items CSV` | 顶层范围（备份项/恢复项 id），省略 = 全部可用项 |
| `--select CSV` | 子范围收窄（相册目录、应用包名），省略 = 全选（与 GUI 默认一致） |
| `--yes` | 自动确认所有交互提示（跨版本警告、预备份失败、开始执行等） |
| `--mode merge\|replace` | 恢复模式（仅恢复的短信/联系人项；GUI 模式会弹选择） |
| `--output DIR` | 备份父目录（仅 `backup.py`，默认当前目录） |
| `--list-items` | 列出可用项后退出 |

退出码：`0` 全部成功；`1` 失败或取消；`2` 执行完成但部分项失败。

不传 `--yes` 时，确认类提问会从标准输入读取（可管道应答，如 `echo y |`）；
非交互环境（无 TTY 且未传 `--yes`）会明确报错退出，**不会挂起等待输入**。

## 项目结构

```
py-adb-android-backup/
├── backup.py              # 备份入口脚本
├── restore.py             # 恢复入口脚本
├── requirements.txt       # Python 依赖
├── android_backup/        # 核心模块
│   ├── __init__.py
│   ├── adb.py            # ADB 工具函数
│   ├── apps.py           # 应用数据备份/恢复
│   ├── ui.py             # PyWebIO 界面工具
│   └── wifi.py           # WiFi 配置备份/恢复
└── README.md
```

## 备份目录结构

每次备份会创建一个独立的目录，包含：
- `manifest.json`：备份元数据（创建时间、设备序列号、Root 状态、备份项列表）
- 备份数据文件（根据选择的备份项而定）

## 注意事项

1. **Root 权限**：仅「应用与应用数据」备份/恢复需要 Root；短信、联系人、通话记录走 Provider 语义接口（`content`），无需 Root（有 Root 时短信备份自动改走直读全量通道，覆盖 Provider 可见集之外的数据）
2. **USB 调试**：确保 Android 设备已启用 USB 调试并授权当前计算机
3. **ADB 版本**：建议使用较新版本的 ADB 工具
4. **备份安全**：备份文件包含敏感数据（如 WiFi 密码），请妥善保管
5. **短信写权限**：部分量产 ROM 将 shell 的 `WRITE_SMS` AppOps 默认设为 ignore，恢复前工具会自动执行 `appops set com.android.shell WRITE_SMS allow`（Phase 0 实测发现）
6. **OEM 内容去重（nubia 实测）**：部分机型对"本机曾收到过的短信内容"存在 Provider 目录之外的持久去重记录（`pm clear` 也清不掉）。无 root 时跨机恢复会**跳过这些行并明确警示**；无 root 的 `--mode replace` 在这类设备上无法完整替换（全新手机迁移不受影响）；root 设备的 replace 走 SQL 导行，不受影响
7. **联系人头像**：`content` 通道无法写回头像（Android 17 实测 Provider 不支持经 content 创建照片文件），恢复时自动跳过并警示，姓名/号码/邮箱等其余字段不受影响
8. **恢复速度（无 root）**：受 `content` 命令进程冷启动限制（≈1s/条），短信恢复约 4 条/秒（已按 8 路并行优化），1 万条约 45 分钟；root 设备的 replace 走 SQL 导行为秒级

## 许可证

MIT License - 详见 [LICENSE](LICENSE) 文件
