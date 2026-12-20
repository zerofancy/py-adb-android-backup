"""PyWebIO 交互与控制台日志辅助。

支持两种运行模式：

  - GUI（默认）：PyWebIO 网页界面，启动后自动打开浏览器。
  - CLI（--cli）：不启动 Web 服务、不打开浏览器，全部信息输出到控制台。
    范围类选择按默认策略自动确定（可用 --select 收窄），确认类提问由
    --yes 自动应答或从标准输入读取，便于脚本化与 AI 自动操作。

退出码约定（CLI 模式，由入口脚本 sys.exit(ui.exit_code()) 传出）：
    0 = 全部成功；1 = 失败/取消；2 = 执行完成但部分项失败。
"""

from __future__ import annotations

import logging
import sys
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Set

from pywebio.input import checkbox, actions, input as web_input
from pywebio.output import put_markdown, put_table, put_text
from pywebio.output import Output, popup, put_html, put_scrollable, use_scope

_LOG_INITIALIZED = False
_PROGRESS_SCOPE = "progress_stream"
_PROGRESS_INNER_SCOPE = "progress_stream_inner"

# -------------------------- 模式与退出码 --------------------------

_MODE = "gui"            # "gui" | "cli"
_CLI_AUTO_YES = False    # --yes：自动应答确认类提问
_CLI_SELECT: Optional[Set[str]] = None   # --select：收窄范围类子选择
_EXIT_CODE = 0
_RESTORE_MODE = "merge"  # 恢复模式："merge"（合并去重，默认）| "replace"（清空后恢复）

# 提问类选择中，--yes 时优先应答的“推进”选项 id
_PROCEED_IDS = {"yes", "start", "continue", "ok"}


def set_cli_mode(auto_yes: bool = False) -> None:
    """切换到 CLI 模式（应在任何 UI 输出之前调用）。"""
    global _MODE, _CLI_AUTO_YES
    _MODE = "cli"
    _CLI_AUTO_YES = bool(auto_yes)


def is_cli() -> bool:
    return _MODE == "cli"


def set_cli_select(ids: Optional[Sequence[str]]) -> None:
    """设置 --select 过滤集：范围类子选择只保留与其相交的 id；None 表示不过滤。"""
    global _CLI_SELECT
    _CLI_SELECT = set(ids) if ids else None


def cli_auto_yes() -> bool:
    return _CLI_AUTO_YES


def set_restore_mode(mode: str) -> None:
    """设置恢复模式（restore.py 入口统一设置，sms/contacts 后端读取）。"""
    global _RESTORE_MODE
    if mode not in ("merge", "replace"):
        raise ValueError(f"未知恢复模式: {mode}")
    _RESTORE_MODE = mode


def restore_mode() -> str:
    """返回当前恢复模式：'merge'（合并去重）或 'replace'（清空后恢复）。"""
    return _RESTORE_MODE


def set_exit_code(code: int) -> None:
    global _EXIT_CODE
    _EXIT_CODE = max(_EXIT_CODE, code)


def exit_code() -> int:
    return _EXIT_CODE


def setup_logging() -> None:
    global _LOG_INITIALIZED
    if _LOG_INITIALIZED:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s",
                          datefmt="%H:%M:%S")
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)
    _LOG_INITIALIZED = True


def log(msg: str) -> None:
    logging.getLogger("android_backup").info(msg)


# -------------------------- 通用输出 --------------------------

def out_md(text: str) -> None:
    """输出一段 Markdown：GUI 渲染到页面，CLI 原样打印。"""
    if _MODE == "cli":
        print(text)
    else:
        put_markdown(text)


def out_text(text: str) -> None:
    """输出一行纯文本：GUI 渲染到页面，CLI 打印。"""
    if _MODE == "cli":
        print(text)
    else:
        put_text(text)


def select_items(items: Iterable[Mapping[str, Any]], title: str,
                 default_all: bool = True) -> List[str]:
    """让用户从 items（含 id/label，可选 disabled/selected）中勾选条目，返回所选 id 列表。

    item 支持字段：
        - id: str          (必填) 选项 value
        - label: str       (必填) 显示文案
        - disabled: bool   (可选) 是否灰掉不可选
        - selected: bool   (可选，优先级高于 default_all) 是否默认选中

    CLI 模式行为：
        - default_all=True（范围类选择）：默认返回全部可选项（与 GUI 默认
          一致）；若设置了 --select，则取交集，交集为空时打印警告。
        - default_all=False（确认类提问）：--yes 时自动应答推进项
          （yes/start/continue/ok，否则取第一项）；否则从标准输入读取，
          EOF（非交互环境）时抛错提示传 --yes。
    """
    items = list(items)
    if _MODE == "cli":
        return _cli_select_items(items, title, default_all)

    options: List[Mapping[str, Any]] = []
    for it in items:
        opt: dict = {
            "label": it["label"],
            "value": it["id"],
        }
        if "selected" in it:
            opt["selected"] = bool(it["selected"])
        else:
            opt["selected"] = default_all and not bool(it.get("disabled"))
        if it.get("disabled"):
            opt["disabled"] = True
        options.append(opt)
    return checkbox(title, options=options) or []


def _cli_select_items(items: List[Mapping[str, Any]], title: str,
                      default_all: bool) -> List[str]:
    enabled = [it for it in items if not it.get("disabled")]
    disabled = [it for it in items if it.get("disabled")]

    if default_all:
        # 范围类选择：默认全选；--select 给定时取交集
        if _CLI_SELECT is not None:
            picked = [it for it in enabled if it["id"] in _CLI_SELECT]
            if enabled and not picked:
                avail = ", ".join(str(it["id"]) for it in enabled[:20])
                print(f"⚠️ --select 与「{title}」的可选项无交集，本项范围将为空。"
                      f"可用 id（前 20）: {avail}")
        else:
            picked = list(enabled)
        ids = [str(it["id"]) for it in picked]
        print(f"[范围] {title}: 选定 {len(ids)}/{len(enabled)} 项")
        if ids:
            print("  → " + ", ".join(str(i) for i in ids))
        if disabled:
            print("  （不可选已忽略: "
                  + ", ".join(str(it["id"]) for it in disabled) + "）")
        return ids

    # 确认类提问
    print(f"[提问] {title}")
    for i, it in enumerate(enabled, 1):
        print(f"   {i}. {it['id']} — {it['label']}")
    if disabled:
        print("  （不可选: " + ", ".join(str(it["id"]) for it in disabled) + "）")
    if not enabled:
        return []
    if _CLI_AUTO_YES:
        proceed = next((it for it in enabled
                        if str(it["id"]) in _PROCEED_IDS), None)
        chosen = str((proceed or enabled[0])["id"])
        print(f"   → --yes 自动应答: {chosen}")
        return [chosen]
    try:
        raw = input("  输入编号或 id（回车取消）: ").strip()
    except EOFError as exc:
        raise RuntimeError(
            f"非交互环境无法应答提问「{title}」，请传 --yes 自动确认"
        ) from exc
    if not raw:
        raise RuntimeError(f"已取消: {title}")
    if raw.isdigit() and 1 <= int(raw) <= len(enabled):
        return [str(enabled[int(raw) - 1]["id"])]
    if any(str(it["id"]) == raw for it in enabled):
        return [raw]
    raise RuntimeError(f"无效的选择: {raw!r}")


def show_warning(msg: str) -> None:
    """显示一条醒目的警告（GUI 橙色横幅，CLI 打印 ⚠️ 行）。"""
    if _MODE == "cli":
        print(f"⚠️ 警告: {msg}")
        return
    escaped = (
        msg.replace("&", "&amp;")
           .replace("<", "&lt;")
           .replace(">", "&gt;")
    )
    put_html(
        '<div style="padding:12px 16px;margin:8px 0 16px;border:1px solid '
        '#e6a23c;background:#fdf6ec;border-radius:6px;color:#b88230;'
        'font-size:14px;line-height:1.6;">'
        '⚠️ <b>警告：</b>' + escaped + '</div>'
    )
    logging.getLogger("android_backup").warning(msg)


def show_result(title: str, summary_rows: Iterable[Iterable[str]]) -> None:
    rows = [list(r) for r in summary_rows]
    if _MODE == "cli":
        print(f"\n== {title} ==")
        if not rows:
            print("  （无）")
            return
        for row in rows:
            if len(row) >= 3:
                print(f"  [{row[1]}] {row[0]} — {row[2]}")
            else:
                print("  " + " | ".join(str(c) for c in row))
        return
    put_markdown(f"## {title}")
    if rows:
        put_table(rows, header=["项目", "状态", "详情"])
    else:
        put_text("（无）")


def show_error(msg: str) -> None:
    set_exit_code(1)
    if _MODE == "cli":
        print(f"❌ 错误: {msg}")
        return
    put_markdown(f"### ❌ 出错了\n```\n{msg}\n```")
    logging.getLogger("android_backup").error(msg)


def ask_path(prompt: str) -> str:
    if _MODE == "cli":
        try:
            val = input(f"{prompt}: ").strip()
        except EOFError as exc:
            raise RuntimeError(
                "非交互环境未提供路径，请在命令行参数中指定备份目录"
            ) from exc
        if not val:
            raise RuntimeError("未提供路径")
        return val
    return web_input(prompt, type="text", required=True)


def confirm_backup() -> bool:
    if _MODE == "cli":
        if _CLI_AUTO_YES:
            print("[确认] --yes 自动确认，开始执行")
            return True
        try:
            raw = input("确认以上范围后开始执行？输入 y 开始，其他取消: ")
        except EOFError as exc:
            raise RuntimeError(
                "非交互环境未确认执行，请传 --yes 自动确认"
            ) from exc
        return raw.strip().lower() in ("y", "yes")
    return actions("确认以上范围后开始备份", buttons=[
        {"label": "开始备份", "value": "start"},
        {"label": "取消", "value": "cancel"},
    ]) == "start"


# -------------------------- 实时进度输出 helper --------------------------

def _html_escape(s: Any) -> str:
    if s is None:
        return ""
    text = str(s)
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


def begin_progress_section(title: str = "执行进度") -> None:
    """新建一块"实时进度"区域。

    GUI：网页中固定高度的可滚动容器，内容更新时自动滚动到底部。
    CLI：打印一个章节标题。
    """
    if _MODE == "cli":
        print(f"\n== {title} ==")
        return
    put_markdown(f"## {title}")
    # 外层 scope：重入调用时整体清空
    with use_scope(_PROGRESS_SCOPE, clear=True):
        # 固定高度 + keep_bottom 自动滚到底部；内部再包一个 scope 用于追加行
        with put_scrollable(height=420, keep_bottom=True):
            # 先创建/清空内部 scope 作为行容器
            with use_scope(_PROGRESS_INNER_SCOPE, clear=True):
                pass


def progress_start(item: str, note: str = "") -> None:
    """标记一个条目开始执行（GUI 灰色 ⏱ 行，CLI 打印 ⏱ 行）。"""
    if _MODE == "cli":
        line = f"  ⏱ 开始 {item}"
        if note:
            line += f" — {note}"
        print(line)
        return
    safe_item = _html_escape(item)
    safe_note = _html_escape(note)
    suffix = f" <span style='color:#999;'>— {safe_note}</span>" if safe_note else ""
    with use_scope(_PROGRESS_INNER_SCOPE):
        put_html(
            f"<div style='padding:3px 2px;color:#6b7280;font-size:14px;"
            f"line-height:1.7;'>"
            f"⏱ 开始 <b style='color:#374151;'>{safe_item}</b>{suffix}</div>"
        )


def progress_done(item: str, ok: bool, detail: str = "") -> None:
    """标记一个条目结束：ok=True ✅，ok=False ❌。"""
    if _MODE == "cli":
        mark = "✅" if ok else "❌"
        line = f"  {mark} {item}"
        if detail:
            line += f" — {detail}"
        print(line)
        return
    safe_item = _html_escape(item)
    safe_detail = _html_escape(detail)
    if ok:
        color, emoji = "#16a34a", "✅"
    else:
        color, emoji = "#dc2626", "❌"
    suffix = (f" <span style='color:#4b5563;font-weight:normal;'>"
              f"— {safe_detail}</span>") if safe_detail else ""
    with use_scope(_PROGRESS_INNER_SCOPE):
        put_html(
            f"<div style='padding:3px 2px;color:{color};font-size:14px;"
            f"line-height:1.7;font-weight:600;'>"
            f"{emoji} <span style='color:#111827;'>{safe_item}</span>"
            f": 完成{suffix}</div>"
        )
