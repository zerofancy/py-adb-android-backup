#!/usr/bin/env python3
"""Android 备份入口。

通过 PyWebIO 让用户勾选要备份的数据范围，并将选中的数据备份到当前目录下
以操作时间命名的子目录中。若设备未 root，会在页面给出警告，并自动禁用
需要 root 的备份项（应用、联系人、短信）。

支持的备份项：
  - 相册 (photos)：照片与视频，无需 root
  - 联系人 (contacts)：Provider 语义路径，无需 root（旧 tar 兜底需 root）
  - 短信与彩信 (sms)：Provider 语义路径，无需 root（旧 tar 兜底需 root）
  - 应用与应用数据 (apps)：需要 root

用法：
  图形界面（默认）:  python backup.py
  非 GUI / CLI 模式: python backup.py --cli [--items sms,photos] [--yes]
      · 不启动 Web 服务、不打开浏览器，全部信息输出到控制台
      · --items 逗号分隔的备份项 id（省略 = 全部可用项）
      · --select 收窄子范围（相册目录、包名），省略 = 全选（与 GUI 默认一致）
      · --yes   自动确认所有交互提示（跨版本警告、预备份失败、开始执行）
      · --output 指定备份父目录（默认当前目录）
      · 退出码：0=全部成功，1=失败或取消，2=执行完成但部分项失败
      · 典型 AI 调用：python backup.py --cli --items sms --yes
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from pywebio import start_server

from android_backup import adb, apps, contacts, photos, sms, ui

# 注册支持的备份项（附带 requires_root 标记，用于无 root 时禁用）
# 注意：相册无需 root；短信/联系人走 Provider 语义路径（content 接口）也无需
# root，但有 root 时短信会改走直读全量通道；仅应用数据必须访问私有目录。
SUPPORTED_ITEMS: List[Dict[str, Any]] = [
    {**photos.ITEM,   "requires_root": False},
    {**contacts.ITEM, "requires_root": False},
    {**sms.ITEM,      "requires_root": False},
    {**apps.ITEM,     "requires_root": True},
]
ITEM_BY_ID = {it["id"]: it for it in SUPPORTED_ITEMS}
BACKEND_BY_ID = {
    photos.ITEM["id"]:   photos,
    contacts.ITEM["id"]: contacts,
    sms.ITEM["id"]:      sms,
    apps.ITEM["id"]:     apps,
}

logger = logging.getLogger("android_backup.backup")


def _new_backup_dir(parent: Optional[Path] = None) -> Path:
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    p = (parent or Path.cwd()) / f"backup-{ts}"
    p.mkdir(parents=True, exist_ok=False)
    return p


def _csv_ids(value: Optional[str]) -> Optional[List[str]]:
    """把 --items/--select 的逗号分隔值解析为 id 列表；未提供返回 None。"""
    if value is None:
        return None
    return [s.strip() for s in value.split(",") if s.strip()]


def main_app() -> None:
    ui.setup_logging()
    try:
        _run()
    finally:
        _schedule_exit()


def _run(cli_items: Optional[List[str]] = None,
         output_dir: Optional[Path] = None) -> None:
    ui.out_md("# Android 备份工具")
    ui.out_md("> 启动后会自动检查设备连接并尝试 `adb root`；若设备未 root，"
              "仅「应用与应用数据」将被禁用，相册/联系人/短信仍可用。")

    # 1) 设备连通性检查（不要求 root，失败直接退出）
    try:
        serial = adb.ensure_device()
    except Exception as exc:  # noqa: BLE001
        ui.show_error(str(exc))
        return
    ui.out_text(f"设备已连接: {serial}")

    # 2) 尝试提权 + 检查真实 root 权限（失败不退出，降级为无 root 模式）
    adb.try_adb_root()
    has_root = adb.has_root_access()
    if has_root:
        logger.info("已确认具备 root 权限")
    else:
        logger.warning("adb shell 不具备 root 权限，将禁用需要 root 的备份项")
        ui.show_warning(
            "未检测到 root 权限：仅「应用与应用数据」需要访问系统私有目录"
            "（/data/data 等），已自动禁用该项。相册/联系人/短信 走 Provider "
            "语义路径（content 接口），无需 root 即可备份。"
        )

    # 3) 构造勾选列表：需要 root 但无权限的项标记为 disabled
    selectable_items: List[Dict[str, Any]] = []
    for it in SUPPORTED_ITEMS:
        entry: Dict[str, Any] = {
            "id": it["id"],
            "label": it["label"],
        }
        if it.get("requires_root") and not has_root:
            entry["disabled"] = True
            entry["label"] = it["label"] + "  （需要 root 权限）"
        selectable_items.append(entry)

    # 4) 选择备份范围（CLI 模式按 --items 直接确定，GUI 弹出勾选框）
    if ui.is_cli():
        selectable_ids = [e["id"] for e in selectable_items
                          if not e.get("disabled")]
        if cli_items:
            valid_ids = sorted(ITEM_BY_ID)
            unknown = [i for i in cli_items if i not in ITEM_BY_ID]
            if unknown:
                ui.show_error(
                    "未知备份项: " + ", ".join(unknown)
                    + "；可用项: " + ", ".join(valid_ids)
                )
                return
            unavailable = [i for i in cli_items
                           if ITEM_BY_ID[i].get("requires_root") and not has_root]
            if unavailable:
                ui.show_error(
                    "以下备份项需要 root，当前设备不可用: "
                    + ", ".join(unavailable)
                )
                return
            selected = list(dict.fromkeys(cli_items))
        else:
            selected = selectable_ids
            print(f"[范围] 未指定 --items，默认全部可用项: "
                  + (", ".join(selected) or "（无）"))
    else:
        selected = ui.select_items(
            selectable_items, title="选择要备份的数据范围"
        )
        # 再次过滤：防止 PyWebIO 在旧版本下仍可能返回 disabled 项的值
        selected = [
            sid for sid in dict.fromkeys(selected)
            if sid in ITEM_BY_ID
            and not (ITEM_BY_ID[sid].get("requires_root") and not has_root)
        ]
    if not selected:
        if has_root:
            ui.show_error("未选择任何备份项，已取消")
        else:
            ui.show_error("未选择任何备份项（可能是未 root 导致所有项被禁用），已取消")
        return

    # 收集全部范围，期间只查询设备，不产生备份副作用。
    ui.begin_progress_section("配置备份范围")
    plans = {}
    rows = []
    summary = []
    failed_count = 0
    for item_id in selected:
        item = ITEM_BY_ID[item_id]
        try:
            if item_id == "photos":
                plan = photos.prepare_backup()
                targets = [a["rel_path"] for a in plan["albums"]]
            elif item_id == "apps":
                plan = apps.prepare_backup()
                targets = []
                for pkg in plan:
                    label = apps._get_app_label(pkg)
                    targets.append(f"{label} ({pkg})" if label else pkg)
            else:
                plan = None
                targets = ["完整范围"]
            if not targets:
                row = [item["label"], "⏭️ 已跳过", "未选择可备份内容"]
                rows.append(row)
                summary.append(row)
                continue
            plans[item_id] = plan
            summary.append([item["label"], "待执行", f"{len(targets)} 项：" + ", ".join(targets)])
        except Exception as exc:  # noqa: BLE001
            logger.exception("配置 %s 失败", item_id)
            row = [item["label"], "❌ 配置失败", str(exc)]
            rows.append(row)
            summary.append(row)
            failed_count += 1

    ui.show_result("备份范围汇总", summary)
    if not plans:
        ui.show_error("没有可执行的备份项，已取消")
        return
    if not ui.confirm_backup():
        ui.out_text("已取消备份")
        ui.set_exit_code(1)
        return

    # 最后一次输入结束后复核设备和权限，再创建输出目录。
    try:
        if adb.ensure_device() != serial:
            raise RuntimeError("连接设备已改变，请重新配置备份范围")
        if any(ITEM_BY_ID[sid].get("requires_root") for sid in plans):
            if not adb.has_root_access():
                raise RuntimeError("Root 权限已丢失，无法执行所选备份范围")
        backup_dir = _new_backup_dir(output_dir)
    except Exception as exc:  # noqa: BLE001
        ui.show_error(str(exc))
        return
    logger.info("创建备份目录: %s", backup_dir)
    ui.out_text(f"备份目录: {backup_dir}")

    # 6) 执行备份 —— 接入实时进度框架，每项开始/结束都在网页上追加输出
    ui.begin_progress_section("备份执行进度")
    items_meta = []
    for item_id, plan in plans.items():
        item = ITEM_BY_ID[item_id]
        backend = BACKEND_BY_ID[item_id]
        ui.progress_start(item["label"])
        try:
            if item_id in ("photos", "apps"):
                result = backend.backup(backup_dir, plan)
            else:
                result = backend.backup(backup_dir)
            if result is False:
                rows.append([item["label"], "⏭️ 已跳过", "未选择可备份内容"])
                ui.progress_done(item["label"], True, "已跳过")
                continue
            detail = ", ".join(item["files"])
            rows.append([item["label"], "✅ 成功", detail])
            items_meta.append({
                "id": item_id,
                "label": item["label"],
                "files": item["files"],
            })
            ui.progress_done(item["label"], True, detail)
        except Exception as exc:  # noqa: BLE001
            logger.exception("备份 %s 失败", item_id)
            rows.append([item["label"], "❌ 失败", str(exc)])
            ui.progress_done(item["label"], False, str(exc))
            failed_count += 1

    # 7) 写入 manifest.json
    manifest = {
        "created_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "device_serial": serial,
        "has_root": has_root,
        "items": items_meta,
    }
    manifest_path = backup_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    logger.info("已写入 %s", manifest_path)

    if failed_count:
        ui.set_exit_code(2)

    ui.show_result("备份结果", rows)
    ui.out_md(f"备份目录: `{backup_dir}`")
    if ui.is_cli():
        ui.out_text(f"备份结束，退出码 {ui.exit_code()}"
                    f"（0=全部成功 1=失败/取消 2=部分失败）")
    else:
        ui.out_md("---\n_完成后服务将自动退出，可关闭此页面。_")


def _schedule_exit(delay: float = 1.5) -> None:
    """在后台延时退出整个进程，确保页面已渲染最终结果。"""
    def _bye() -> None:
        logger.info("任务结束，进程退出")
        os._exit(0)
    threading.Timer(delay, _bye).start()


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Android 备份工具（默认图形界面；--cli 为非 GUI 控制台模式）")
    p.add_argument("--cli", action="store_true",
                   help="非 GUI 模式：不打开浏览器，全部信息输出到控制台")
    p.add_argument("--items", metavar="CSV",
                   help="要备份的项，逗号分隔（如 sms,contacts）；"
                        "省略 = 全部可用项（仅 --cli 生效）")
    p.add_argument("--select", metavar="CSV",
                   help="收窄子范围（相册目录/包名），逗号分隔；"
                        "省略 = 全选，与 GUI 默认一致（仅 --cli 生效）")
    p.add_argument("--yes", action="store_true",
                   help="自动确认所有交互提示（仅 --cli 生效）")
    p.add_argument("--output", metavar="DIR",
                   help="备份父目录，默认当前目录（仅 --cli 生效）")
    p.add_argument("--list-items", action="store_true",
                   help="列出可用备份项（id / 是否需 root / 标签）后退出")
    return p.parse_args()


def main() -> None:
    args = _parse_args()
    if args.list_items:
        for it in SUPPORTED_ITEMS:
            print(f"{it['id']}\trequires_root={str(it.get('requires_root')).lower()}"
                  f"\t{it['label']}")
        return
    ui.setup_logging()
    if not args.cli and (args.items or args.select or args.yes or args.output):
        # 这些参数只属于 CLI 模式；若忽略并继续启动 GUI，非交互调用会挂起在
        # Web 服务上，因此直接报错退出。
        print("❌ 错误: --items/--select/--yes/--output 需要配合 --cli 使用"
              "（或移除这些参数以启动图形界面）")
        sys.exit(1)
    if args.cli:
        ui.set_cli_mode(auto_yes=args.yes)
        ui.set_cli_select(_csv_ids(args.select))
        output = Path(args.output).expanduser() if args.output else None
        try:
            _run(cli_items=_csv_ids(args.items), output_dir=output)
        except Exception as exc:  # noqa: BLE001
            logger.exception("备份失败")
            ui.show_error(str(exc))
        sys.exit(ui.exit_code())
    logger.info("启动 PyWebIO 服务，请在浏览器中查看页面")
    start_server(main_app, port=0, auto_open_webbrowser=True, debug=False)


if __name__ == "__main__":
    main()
