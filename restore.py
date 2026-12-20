#!/usr/bin/env python3
"""Android 恢复入口。

用法：
    python restore.py <备份目录>

若未提供备份目录，将在 PyWebIO 页面要求用户输入。
若目标设备未 root，会自动禁用需要 root 的恢复项（应用）；短信/联系人/相册
走 Provider 语义路径，无需 root 即可恢复（旧格式备份除外，会明确报错）。

非 GUI / CLI 模式（便于脚本与 AI 操作）：
    python restore.py <备份目录> --cli [--items sms,contacts] [--yes]
      · 不启动 Web 服务、不打开浏览器，全部信息输出到控制台
      · --items 逗号分隔的恢复项 id（省略 = 备份中全部可恢复项）
      · --select 收窄子范围（相册目录、包名），省略 = 全选（与 GUI 默认一致）
      · --yes   自动确认所有交互提示（跨版本警告、预备份失败等）
      · 退出码：0=全部成功，1=失败或取消，2=执行完成但部分项失败
      · 典型 AI 调用：python restore.py backup-xxx --cli --items sms --yes
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from pywebio import start_server

from android_backup import adb, apps, contacts, photos, sms, ui

# 每个备份项是否需要 root 才能恢复（短信/联系人新格式走 Provider 语义路径
# 无需 root；旧格式（channel 缺失）恢复时由后端内部要求 root 并明确报错）
ITEM_REQUIRES_ROOT: Dict[str, bool] = {
    photos.ITEM["id"]:   False,
    contacts.ITEM["id"]: False,
    sms.ITEM["id"]:      False,
    apps.ITEM["id"]:     True,
}
BACKEND_BY_ID = {
    photos.ITEM["id"]:   photos,
    contacts.ITEM["id"]: contacts,
    sms.ITEM["id"]:      sms,
    apps.ITEM["id"]:     apps,
}

logger = logging.getLogger("android_backup.restore")


def _load_manifest(backup_dir: Path) -> dict:
    if not backup_dir.exists() or not backup_dir.is_dir():
        raise ValueError(f"备份目录不存在或不是目录: {backup_dir}")
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        raise ValueError(f"目录中缺少 manifest.json: {manifest_path}")
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"manifest.json 解析失败: {exc}") from exc


def _csv_ids(value: Optional[str]) -> Optional[List[str]]:
    """把 --items/--select 的逗号分隔值解析为 id 列表；未提供返回 None。"""
    if value is None:
        return None
    return [s.strip() for s in value.split(",") if s.strip()]


def _make_app(initial_dir: Optional[str]):
    def app() -> None:
        ui.setup_logging()
        try:
            _run(initial_dir)
        finally:
            _schedule_exit()

    return app


def _run(initial_dir: Optional[str],
         cli_items: Optional[List[str]] = None,
         mode: Optional[str] = None) -> None:
    ui.out_md("# Android 恢复工具")
    ui.out_md("> 启动后会自动检查设备连接并尝试 `adb root`；若设备未 root，"
              "仅「应用与应用数据」将被禁用，相册/联系人/短信仍可恢复。")

    # 1) 获取备份目录
    backup_dir_str = initial_dir or ui.ask_path("请输入备份目录路径")
    backup_dir = Path(backup_dir_str).expanduser().resolve()
    try:
        manifest = _load_manifest(backup_dir)
    except Exception as exc:  # noqa: BLE001
        ui.show_error(str(exc))
        return
    ui.out_text(f"备份目录: {backup_dir}")
    ui.out_text(f"备份创建时间: {manifest.get('created_at', '?')}")
    ui.out_text(f"原设备 serial: {manifest.get('device_serial', '?')}")
    backup_has_root = bool(manifest.get("has_root", True))
    if not backup_has_root:
        logger.info("本次备份是在无 root 环境下创建的")

    items = manifest.get("items", [])
    # 仅保留当前版本支持的 backend
    supported = [it for it in items if it.get("id") in BACKEND_BY_ID]
    if not supported:
        ui.show_error("manifest.json 中没有当前工具支持恢复的项")
        return

    # 2) 设备连通性检查（不要求 root，失败直接退出）
    try:
        serial = adb.ensure_device()
    except Exception as exc:  # noqa: BLE001
        ui.show_error(str(exc))
        return
    ui.out_text(f"目标设备: {serial}")

    # 3) 尝试提权 + 检查真实 root 权限（失败不退出，降级为无 root 模式）
    adb.try_adb_root()
    has_root = adb.has_root_access()
    if has_root:
        logger.info("已确认具备 root 权限")
    else:
        logger.warning("adb shell 不具备 root 权限，将禁用需要 root 的恢复项")
        ui.show_warning(
            "未检测到 root 权限：仅「应用与应用数据」需要写入系统私有目录"
            "（/data/data 等），已自动禁用该项。相册/联系人/短信 走 Provider "
            "语义路径，无需 root 即可恢复（旧格式备份除外）。"
        )

    # 4) 构造勾选列表：需要 root 但无权限的项标记为 disabled
    selectable_items: List[Dict[str, Any]] = []
    for it in supported:
        item_id = it["id"]
        entry: Dict[str, Any] = {
            "id": item_id,
            "label": it.get("label") or item_id,
        }
        if ITEM_REQUIRES_ROOT.get(item_id, False) and not has_root:
            entry["disabled"] = True
            entry["label"] = (it.get("label") or item_id) + "  （需要 root 权限）"
        selectable_items.append(entry)

    # 5) 选择恢复范围（CLI 模式按 --items 直接确定，GUI 弹出勾选框）
    if ui.is_cli():
        selectable_ids = [e["id"] for e in selectable_items
                          if not e.get("disabled")]
        if cli_items:
            supported_ids = {it["id"] for it in supported}
            unknown = [i for i in cli_items if i not in supported_ids]
            if unknown:
                ui.show_error(
                    "备份中不含以下恢复项: " + ", ".join(unknown)
                    + "；本备份可用项: " + ", ".join(sorted(supported_ids))
                )
                return
            unavailable = [i for i in cli_items
                           if ITEM_REQUIRES_ROOT.get(i, False) and not has_root]
            if unavailable:
                ui.show_error(
                    "以下恢复项需要 root，当前设备不可用: "
                    + ", ".join(unavailable)
                )
                return
            selected = list(dict.fromkeys(cli_items))
        else:
            selected = selectable_ids
            print(f"[范围] 未指定 --items，默认全部可恢复项: "
                  + (", ".join(selected) or "（无）"))
    else:
        selected = ui.select_items(
            selectable_items, title="选择要恢复的数据范围"
        )
        # 再次过滤：防止 PyWebIO 旧版本下 disabled 项仍可能被返回
        selected = [
            sid for sid in selected
            if not (ITEM_REQUIRES_ROOT.get(sid, False) and not has_root)
        ]
    if not selected:
        if has_root:
            ui.show_error("未选择任何恢复项，已取消")
        else:
            ui.show_error("未选择任何恢复项（可能是未 root 导致所有项被禁用），已取消")
        return

    # 5.1) 恢复模式（短信/联系人走 Provider 语义导入时生效）
    if "sms" in selected or "contacts" in selected:
        if ui.is_cli():
            ui.set_restore_mode(mode or "merge")
            print(f"[模式] 恢复模式: {ui.restore_mode()}"
                  f"（--mode merge|replace 可改）")
        else:
            chosen = ui.select_items(
                [{"id": "merge", "label": "合并：按内容去重后插入，保留目标机现有数据",
                  "selected": True},
                 {"id": "replace", "label": "替换：清空目标机现有数据后全量恢复"}],
                title="选择恢复模式", default_all=False,
            )
            if "replace" in chosen:
                ui.set_restore_mode("replace")
            else:
                ui.set_restore_mode("merge")

    # 6) 执行恢复 —— 接入实时进度框架，每项开始/结束都输出到界面/控制台
    ui.begin_progress_section("恢复执行进度")
    rows = []
    failed_count = 0
    for item_id in selected:
        item = next(it for it in supported if it["id"] == item_id)
        backend = BACKEND_BY_ID[item_id]
        label = item.get("label") or item_id
        ui.progress_start(label)
        try:
            result = backend.restore(backup_dir)
            if result is False:
                rows.append([label, "⏭️ 已跳过", "未选择可恢复内容"])
                ui.progress_done(label, True, "已跳过")
                continue
            rows.append([label, "✅ 成功", "完成"])
            ui.progress_done(label, True, "完成")
        except Exception as exc:  # noqa: BLE001
            logger.exception("恢复 %s 失败", item_id)
            rows.append([label, "❌ 失败", str(exc)])
            ui.progress_done(label, False, str(exc))
            failed_count += 1

    if failed_count:
        ui.set_exit_code(2)

    ui.show_result("恢复结果", rows)
    if ui.is_cli():
        ui.out_text(f"恢复结束，退出码 {ui.exit_code()}"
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
        description="Android 恢复工具（默认图形界面；--cli 为非 GUI 控制台模式）")
    p.add_argument("backup_dir", nargs="?",
                   help="备份目录路径（省略时 GUI 模式弹窗询问，"
                        "CLI 模式从标准输入读取）")
    p.add_argument("--cli", action="store_true",
                   help="非 GUI 模式：不打开浏览器，全部信息输出到控制台")
    p.add_argument("--items", metavar="CSV",
                   help="要恢复的项，逗号分隔（如 sms,contacts）；"
                        "省略 = 备份中全部可恢复项（仅 --cli 生效）")
    p.add_argument("--select", metavar="CSV",
                   help="收窄子范围（相册目录/包名），逗号分隔；"
                        "省略 = 全选，与 GUI 默认一致（仅 --cli 生效）")
    p.add_argument("--yes", action="store_true",
                   help="自动确认所有交互提示（仅 --cli 生效）")
    p.add_argument("--mode", choices=["merge", "replace"], default=None,
                   help="恢复模式：merge=合并去重（默认），replace=清空后恢复"
                        "（仅 --cli 生效；GUI 模式会弹选择）")
    p.add_argument("--list-items", action="store_true",
                   help="列出可恢复项（id / 是否需 root / 标签）后退出")
    return p.parse_args()


def main() -> None:
    args = _parse_args()
    if args.list_items:
        for item_id, requires_root in ITEM_REQUIRES_ROOT.items():
            print(f"{item_id}\trequires_root={str(requires_root).lower()}")
        return
    ui.setup_logging()
    if not args.cli and (args.items or args.select or args.yes or args.mode):
        # 这些参数只属于 CLI 模式；若忽略并继续启动 GUI，非交互调用会挂起在
        # Web 服务上，因此直接报错退出。
        print("❌ 错误: --items/--select/--yes/--mode 需要配合 --cli 使用"
              "（或移除这些参数以启动图形界面）")
        sys.exit(1)
    if args.cli:
        ui.set_cli_mode(auto_yes=args.yes)
        ui.set_cli_select(_csv_ids(args.select))
        try:
            _run(args.backup_dir, cli_items=_csv_ids(args.items),
                 mode=args.mode)
        except Exception as exc:  # noqa: BLE001
            logger.exception("恢复失败")
            ui.show_error(str(exc))
        sys.exit(ui.exit_code())
    initial_dir = args.backup_dir
    if initial_dir:
        logger.info("使用命令行参数指定的备份目录: %s", initial_dir)
    logger.info("启动 PyWebIO 服务，请在浏览器中查看页面")
    start_server(_make_app(initial_dir), port=0,
                 auto_open_webbrowser=True, debug=False)


if __name__ == "__main__":
    main()
