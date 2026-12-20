"""短信与彩信 备份/恢复实现（Provider 语义路径 + 旧 tar 路径兼容）。

新备份（backup，通道 channel="provider"，无需 root）：
    数据源优先级：
      1. 有 root（adb root / su）：拉取 mmssms.db 用宿主 sqlite3 直读——
         完整覆盖 content:// 视图滤掉的行（实测 129 行中 22 行 sub_id 不在
         活跃列表而不可见）与草稿等受限 pdu；
      2. 无 root：content URI 逐列读（_id 锚定解析，见 content.py）。
    产出：sms.jsonl（语义行）+ mms.jsonl（pdu 内嵌 addr/parts）+ parts/（二进制附件）
    schema 不进备份——导出的是"行"，恢复由目标端 Provider 解释。

恢复（restore，始终走 Provider 插入，即使有 root）：
    manifest.channel == "provider" → 语义导入：
      预检（AppOps WRITE_SMS 自动授权，Phase 0 实测量产 ROM 默认 ignore 会
      静默丢弃插入）→ force-stop 短信应用 → 记锚点 → 模式 merge/replace →
      按地址重建 thread（content://mms-sms/threadID）→ 批量插入 →
      MMS：pdu → parts（二进制经 content write 全局 part URI 写入，Provider
      自动分配 _data 到 app_parts/PART_<ts>）→ addr → 失败按锚点回滚 →
      自检（计数对账 + content://mms-sms/conversations 查询）
    否则 → _legacy_restore（旧备份的 root tar 裸文件路径，行为不变）。

Phase 0 真机验证结论（P0110/Android16，2026-12-19）详见 docs/specs/
shell-provider-backup-restore.md §10 更新版。
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from . import adb, content, ui

logger = logging.getLogger("android_backup.sms")

ITEM = {
    "id": "sms",
    "label": "短信与彩信（含会话、附件）",
    "files": [
        "sms/manifest.json",
        "sms/sms.jsonl",
        "sms/mms.jsonl",
        "sms/parts/*（二进制附件，可选）",
    ],
}

PKG = "com.android.providers.telephony"
PKG_ROOT = f"/data/data/{PKG}"

SUB_DIRS = [
    # (子目录名, 本地 tar 文件名, 是否必须)
    ("databases", "mmssms_databases.tar", True),
    ("app_parts", "app_parts.tar", False),
]

# 额外需要 force-stop 的短信应用包名（force-stop 失败静默）
EXTRA_SMS_PACKAGES = [
    "com.android.mms",
    "com.google.android.apps.messaging",
    "com.miui.smsextra",
    "com.miui.mms",
    "com.oneplus.mms",
    "com.oppo.mms",
    "com.huawei.android.mms",
    "com.samsung.android.messaging",
    PKG,
]


# -------------------------- 辅助函数（同 contacts.py，直接使用 adb/contacts 现有能力）
#
# 为避免跨模块强耦合，这里把 contacts 内部的通用工具以本地函数形式复制一份
# （都是 10 行以下的薄封装）。这样 sms.py 可以独立 import 运行。
# -------------------------------------------------------------------------------------

def _human_size(n: int) -> str:
    step = 1024
    for unit in ("B", "KB", "MB", "GB"):
        if n < step:
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= step
    return f"{n:.1f} TB"


def _ensure_root() -> None:
    if not adb.has_root_access():
        raise RuntimeError(
            "短信备份需要 root 权限：当前 adb shell 非 root，无法访问 "
            f"{PKG_ROOT}/databases。请先对设备 root 后重试。"
        )


def _package_exists(pkg: str) -> bool:
    proc = adb.run_adb(["shell", f"pm path {pkg} 2>/dev/null"], check=False)
    return proc.returncode == 0 and "package:" in proc.stdout


def _get_device_info() -> Dict[str, str]:
    return {
        "release": adb.getprop("ro.build.version.release") or "?",
        "sdk": adb.getprop("ro.build.version.sdk") or "?",
        "fingerprint": adb.getprop("ro.build.fingerprint") or "?",
        "brand": adb.getprop("ro.product.brand") or "?",
        "model": adb.getprop("ro.product.model") or "?",
    }


def _remote_exists(path: str) -> bool:
    proc = adb.run_adb(
        ["shell", f"[ -e '{path}' ] && echo YES || echo NO"], check=False
    )
    return proc.returncode == 0 and "YES" in proc.stdout


def _tar_remote_dir(pkg_root: str, sub_dir: str,
                    tmp_remote_tar: str) -> int | None:
    target = f"{pkg_root}/{sub_dir}"
    if not _remote_exists(target):
        return None
    real_proc = adb.run_adb(["shell", f"readlink -f {target}"], check=False)
    real = (real_proc.stdout.strip()
            if real_proc.returncode == 0 and real_proc.stdout.strip()
            else target)
    parent = real.rsplit("/", 1)[0] or "/"
    base = real.rsplit("/", 1)[1]
    cmd = f"cd '{parent}' && tar -cpf '{tmp_remote_tar}' '{base}'"
    proc = adb.run_adb(["shell", cmd], check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"tar 打包失败 {real}: "
            f"{proc.stderr.strip() or proc.stdout.strip() or f'exit={proc.returncode}'}"
        )
    adb.shell(f"chmod 644 '{tmp_remote_tar}'", check=True)
    if not _remote_exists(tmp_remote_tar):
        raise RuntimeError(f"tar 命令成功但未生成文件: {tmp_remote_tar}")
    sz_proc = adb.run_adb(
        ["shell", f"stat -c %s '{tmp_remote_tar}'"], check=False
    )
    try:
        size = int(sz_proc.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(f"无法读取远端 tar 大小: {tmp_remote_tar}") from exc
    if size <= 0:
        raise RuntimeError(f"远端 tar 为空: {tmp_remote_tar}")
    return size


def _push_untar_remote(local_tar: Path, tmp_remote: str,
                       pkg_root: str, sub_dir: str) -> Optional[str]:
    if not local_tar.exists():
        raise FileNotFoundError(f"本地 tar 不存在: {local_tar}")
    _validate_restore_tar(local_tar, sub_dir)
    adb.push(local_tar, tmp_remote)
    try:
        ts = _dt.datetime.now().strftime("%H%M%S%f")
        bak = f"{pkg_root}/{sub_dir}.bak_{ts}"
        target = f"{pkg_root}/{sub_dir}"
        moved = "MOVED" in adb.shell(
            f"if [ -e '{target}' ]; then mv '{target}' '{bak}' && echo MOVED; "
            f"else echo EMPTY; fi",
            check=True,
        )
        try:
            adb.shell(f"cd '{pkg_root}' && tar -xpf '{tmp_remote}'", check=True)
        except Exception:
            adb.shell(f"rm -rf '{target}'", check=False)
            if moved:
                adb.shell(f"mv '{bak}' '{target}'", check=True)
            raise
        return bak if moved else None
    finally:
        adb.shell(f"rm -f '{tmp_remote}'", check=False)


def _rollback_remote_dir(pkg_root: str, sub_dir: str,
                         backup_dir: Optional[str]) -> None:
    target = f"{pkg_root}/{sub_dir}"
    adb.shell(f"rm -rf '{target}'", check=False)
    if backup_dir:
        adb.shell(f"mv '{backup_dir}' '{target}'", check=True)


def _discard_remote_backup(backup_dir: Optional[str]) -> None:
    if backup_dir:
        adb.shell(f"rm -rf '{backup_dir}'", check=False)


def _validate_restore_tar(local_tar: Path, expected_root: str) -> None:
    """拒绝越界路径和链接，避免损坏/被篡改的 tar 写出 Provider 目录。"""
    with tarfile.open(local_tar, "r") as tf:
        members = tf.getmembers()
        if not members:
            raise ValueError(f"备份 tar 为空: {local_tar}")
        for member in members:
            path = PurePosixPath(member.name)
            if (path.is_absolute() or ".." in path.parts or not path.parts
                    or path.parts[0] != expected_root):
                raise ValueError(f"tar 包含非法路径: {member.name!r}")
            if member.issym() or member.islnk():
                raise ValueError(f"tar 包含不允许的链接: {member.name!r}")


def _fix_owner_selinux(pkg_root: str, sub_dir: str) -> tuple[str, str]:
    stat = adb.run_adb(
        ["shell", f"stat -c '%u:%g' '{pkg_root}'"], check=False
    )
    if stat.returncode != 0 or not stat.stdout.strip():
        raise RuntimeError(
            f"无法读取 {pkg_root} 的 owner uid/gid（stat 失败）"
        )
    ug = stat.stdout.strip()
    target = f"{pkg_root}/{sub_dir}"
    # tar -p 已保留源文件 mode；app_parts 和 databases 的 mode 并不相同，
    # 不再统一 chmod。restorecon 只修复 SELinux 标签，不会修改 Unix mode。
    adb.shell(f"find '{target}' -exec chown {ug} {{}} + 2>/dev/null",
              check=False)
    adb.shell(f"restorecon -RF '{target}' 2>/dev/null", check=False)
    adb.shell(f"restorecon -RF '{target}' 2>/dev/null", check=False)
    z_proc = adb.run_adb(["shell", f"ls -ldZ '{target}'"], check=False)
    z_info = z_proc.stdout.strip() if z_proc.returncode == 0 else ""
    logger.info("修复后 %s: owner=%s  context=%s", target, ug, z_info)
    return ug, z_info


def _stop_all_sms_processes() -> None:
    for p in EXTRA_SMS_PACKAGES:
        if p != PKG:
            adb.shell(f"am force-stop {p}", check=False)
    # 核心 Provider 停止失败则不能声称已创建静态快照。
    adb.shell(f"am force-stop {PKG}", check=True)


# -------------------------- 旧版 root tar 路径（保留作兜底/旧备份恢复） --------------------------

def _legacy_backup(dest_dir: Path) -> None:
    _ensure_root()

    ui.progress_start("检查短信 Provider 包")
    if not _package_exists(PKG):
        ui.progress_done("检查短信 Provider 包", False,
                         f"设备上未找到 {PKG}（厂商可能使用自定义包），"
                         f"备份的短信内容可能为空或不完整")
    else:
        ui.progress_done("检查短信 Provider 包", True, f"已找到 {PKG}")

    # 阶段 1：设备信息
    ui.progress_start("读取设备版本信息")
    info = _get_device_info()
    detail = (f"Android {info['release']} / SDK {info['sdk']} / "
              f"{info['brand']} {info['model']}")
    ui.progress_done("读取设备版本信息", True, detail)

    sms_root = dest_dir / "sms"
    sms_root.mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now().strftime("%H%M%S%f")

    # 停止 Provider 与短信 App，确保 DB/WAL/SHM 处于同一静态时点。
    ui.progress_start("停止短信 Provider（创建一致性快照）")
    _stop_all_sms_processes()
    time.sleep(0.8)
    ui.progress_done("停止短信 Provider（创建一致性快照）", True)

    sub_info: List[Dict] = []  # 给 manifest 用
    total_size = 0

    # 阶段 2 & 3：每个子目录 tar + 拉取
    for sub_dir, tar_name, required in SUB_DIRS:
        step_name = (f"打包 {sub_dir}/ (tar)" if sub_dir != "databases"
                     else f"打包 {sub_dir}/ (mmssms.db 等)")
        ui.progress_start(step_name)
        remote_tar = f"/data/local/tmp/sms_bak_{sub_dir}_{ts}.tar"
        try:
            size = _tar_remote_dir(PKG_ROOT, sub_dir, remote_tar)
        except Exception as exc:
            adb.shell(f"rm -f '{remote_tar}'", check=False)
            ui.progress_done(step_name, False, str(exc))
            raise
        if size is None:
            adb.shell(f"rm -f '{remote_tar}'", check=False)
            if required:
                ui.progress_done(step_name, False,
                                 f"{PKG_ROOT}/{sub_dir} 不存在或打包失败")
                raise RuntimeError(
                    f"打包短信 {sub_dir} 失败：{PKG_ROOT}/{sub_dir} 不存在或不可访问"
                )
            else:
                # app_parts 不存在是正常现象（无彩信）
                ui.progress_done(step_name, True,
                                 f"跳过 {sub_dir}（目录不存在，未收到彩信或未启用）")
                sub_info.append({
                    "sub_dir": sub_dir,
                    "tar_file": None,
                    "included": False,
                    "size_bytes": 0,
                })
                continue

        ui.progress_done(step_name, True, _human_size(size))

        step_pull = f"拉取 {tar_name}"
        ui.progress_start(step_pull)
        t0 = time.time()
        local_tar = sms_root / tar_name
        try:
            adb.pull(remote_tar, local_tar)
        finally:
            adb.shell(f"rm -f '{remote_tar}'", check=False)
        elapsed = time.time() - t0
        real_size = local_tar.stat().st_size
        total_size += real_size
        ui.progress_done(step_pull, True,
                         f"用时 {elapsed:.1f}s, {_human_size(real_size)}")
        sub_info.append({
            "sub_dir": sub_dir,
            "tar_file": tar_name,
            "included": True,
            "size_bytes": real_size,
        })

    # 阶段 4：写 manifest
    ui.progress_start("写 sms/manifest.json")
    manifest = {
        "created_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "source_package": PKG,
        "source_device": info,
        "total_size_bytes": total_size,
        "sub_dirs": sub_info,
    }
    (sms_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    included_dirs = [s["sub_dir"] for s in sub_info if s["included"]]
    ui.progress_done("写 sms/manifest.json", True,
                     f"共 {len(included_dirs)} 个子目录: {', '.join(included_dirs)}")


# -------------------------- 恢复 --------------------------

def _confirm_version_mismatch(src_release: str, src_sdk: str,
                               dst_release: str, dst_sdk: str) -> bool:
    ui.show_warning(
        f"⚠️ 短信备份来自 Android {src_release}（SDK {src_sdk}），"
        f"当前目标设备是 Android {dst_release}（SDK {dst_sdk}）。"
        f"不同 Android 版本的 mmssms.db schema 可能不兼容，"
        f"直接覆盖可能导致短信 App 崩溃或会话错乱。"
        f"本工具已自动预备份目标设备现有短信数据库到 "
        f"本地 sms/_pre_restore_backup_*.tar 供回滚。"
    )
    chosen = ui.select_items(
        [{"id": "yes",
          "label": "我了解风险，仍然恢复短信/彩信数据库（可能需手动回滚）"}],
        title="跨 Android 版本恢复短信：请确认是否继续",
        default_all=False,
    )
    return "yes" in chosen


def _legacy_restore(src_dir: Path) -> None:
    _ensure_root()
    sms_root = src_dir / "sms"
    if not sms_root.exists():
        raise FileNotFoundError(f"sms 目录不存在: {sms_root}")
    manifest_path = sms_root / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"未找到 sms/manifest.json: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sub_dirs_meta: List[Dict] = manifest.get("sub_dirs") or []
    if not sub_dirs_meta:
        raise RuntimeError("sms manifest 中无 sub_dirs 条目，无法恢复")
    entries_by_subdir = {entry.get("sub_dir"): entry for entry in sub_dirs_meta}
    for sub_dir, tar_name, required in SUB_DIRS:
        entry = entries_by_subdir.get(sub_dir)
        if required and (not entry or not entry.get("included")
                         or entry.get("tar_file") != tar_name):
            raise RuntimeError(f"sms manifest 缺少必需的 {sub_dir} 备份")

    # 阶段 A：兼容性
    src = manifest.get("source_device") or {}
    src_release = src.get("release", "?")
    src_sdk = src.get("sdk", "?")
    dst = _get_device_info()
    dst_release = dst.get("release", "?")
    dst_sdk = dst.get("sdk", "?")
    ui.progress_start("检查 Android 版本兼容性")
    mismatch = (src_sdk != "?" and dst_sdk != "?" and src_sdk != dst_sdk)
    if mismatch:
        ui.progress_done("检查 Android 版本兼容性", True,
                         f"源={src_release}(SDK {src_sdk})  "
                         f"目标={dst_release}(SDK {dst_sdk})  — 不一致")
        if not _confirm_version_mismatch(src_release, src_sdk, dst_release,
                                          dst_sdk):
            raise RuntimeError("用户在跨版本警告下取消了短信恢复")
    else:
        ui.progress_done("检查 Android 版本兼容性", True,
                         f"源=目标={dst_release}(SDK {dst_sdk})")

    # 阶段 B：先停止相关进程，再预备份目标数据。
    ui.progress_start("停止系统 Provider 与短信应用进程（释放 DB 锁）")
    _stop_all_sms_processes()
    time.sleep(0.8)
    ui.progress_done("停止系统 Provider 与短信应用进程（释放 DB 锁）", True,
                     f"已尝试 {len(EXTRA_SMS_PACKAGES)} 个包")

    ts = _dt.datetime.now().strftime("%Y%m%d%H%M%S")
    ui.progress_start("预备份目标设备现有短信数据库 + app_parts")
    any_pre_ok = False
    pre_error: Optional[Exception] = None
    for sub_dir, tar_name, required in SUB_DIRS:
        # 先 tar 再 pull 到 sms/_pre_restore_<ts>_<sub_dir>.tar
        remote_tar = f"/data/local/tmp/_sms_pre_{ts}_{sub_dir}.tar"
        local_tar = sms_root / f"_pre_restore_backup_{ts}_{sub_dir}.tar"
        try:
            size = _tar_remote_dir(PKG_ROOT, sub_dir, remote_tar)
            if size is None:
                adb.shell(f"rm -f '{remote_tar}'", check=False)
                continue
            adb.pull(remote_tar, local_tar)
            any_pre_ok = True
        except Exception as exc:  # noqa: BLE001
            pre_error = exc
            break
        finally:
            adb.shell(f"rm -f '{remote_tar}'", check=False)
    if pre_error is not None:
        ui.progress_done("预备份目标设备现有短信数据库 + app_parts", False,
                         str(pre_error))
        ui.show_warning(
            "目标设备短信预备份失败！继续恢复可能无法回滚。"
            "建议取消并检查设备空间、tar 命令和连接状态。"
        )
        chosen = ui.select_items(
            [{"id": "cancel", "label": "取消短信恢复（推荐）"},
             {"id": "continue", "label": "忽略预备份失败，仍继续恢复（风险自负）"}],
            title="预备份失败，是否继续？",
            default_all=False,
        )
        if "continue" not in chosen or "cancel" in chosen:
            raise RuntimeError("用户在预备份失败后取消短信恢复")
    elif any_pre_ok:
        ui.progress_done("预备份目标设备现有短信数据库 + app_parts", True,
                         "已保存到 sms/_pre_restore_backup_*_<sub>.tar  "
                         "（如需回滚请手动恢复这些文件）")
    else:
        ui.progress_done("预备份目标设备现有短信数据库 + app_parts", True,
                         "目标暂无 databases/app_parts（新机），无需备份")

    # 阶段 C & D：对每个包含的子目录做 推送解包 + 权限修复
    # 注意只恢复 manifest.included 中 True 的那些
    restored_count = 0
    failures: List[str] = []
    allowed_tar_by_subdir = {name: tar for name, tar, _ in SUB_DIRS}
    for meta in sub_dirs_meta:
        sub_dir = meta.get("sub_dir")
        tar_name = meta.get("tar_file")
        if not meta.get("included") or not tar_name:
            continue
        if sub_dir not in allowed_tar_by_subdir or tar_name != allowed_tar_by_subdir[sub_dir]:
            failures.append(f"manifest 含非法条目: {sub_dir!r}/{tar_name!r}")
            continue
        local_tar = sms_root / tar_name
        if not local_tar.exists():
            logger.warning("manifest 标记包含 %s，但本地 tar 不存在，跳过",
                           sub_dir)
            failures.append(f"{sub_dir}: 本地 tar 不存在")
            continue
        # 推送解包
        step_push = f"推送并解包 {sub_dir}/"
        ui.progress_start(step_push)
        tmp_remote = f"/data/local/tmp/_restore_sms_{sub_dir}_{ts}.tar"
        remote_backup: Optional[str] = None
        try:
            remote_backup = _push_untar_remote(
                local_tar, tmp_remote, PKG_ROOT, sub_dir
            )
        except Exception as exc:  # noqa: BLE001
            adb.shell(f"rm -f '{tmp_remote}'", check=False)
            ui.progress_done(step_push, False, str(exc))
            failures.append(f"{sub_dir}: {exc}")
            continue
        size_str = _human_size(local_tar.stat().st_size)
        ui.progress_done(step_push, True, size_str)

        # 权限修复
        step_fix = f"修复 {sub_dir}/ owner/permission/SELinux"
        ui.progress_start(step_fix)
        try:
            ug, z_info = _fix_owner_selinux(PKG_ROOT, sub_dir)
        except Exception as exc:  # noqa: BLE001
            ui.progress_done(step_fix, False, str(exc))
            try:
                _rollback_remote_dir(PKG_ROOT, sub_dir, remote_backup)
            except Exception:  # noqa: BLE001
                logger.exception("权限修复失败后自动回滚 %s 也失败", sub_dir)
            failures.append(f"{sub_dir}: {exc}")
            continue
        detail = f"owner={ug}"
        if z_info:
            detail += f"  context='{z_info.strip()[-80:]}'"
        ui.progress_done(step_fix, True, detail)
        _discard_remote_backup(remote_backup)
        restored_count += 1

    # 阶段 F：重启
    ui.progress_start("重启系统 Provider（让数据库生效）")
    _stop_all_sms_processes()
    ui.progress_done("重启系统 Provider（让数据库生效）", True,
                     "已 force-stop；下次打开「短信」App 会自动加载")

    if restored_count == 0:
        raise RuntimeError("sms 恢复中没有任何子目录被成功解包，请查看以上进度错误")
    if failures:
        raise RuntimeError("短信恢复部分失败: " + "; ".join(failures))

    ui.show_warning(
        "短信/彩信恢复已完成。如「短信」App 出现闪退或会话错乱，请先尝试"
        "「设置 → 应用 → 短信 → 存储 → 清空数据」后重试；"
        f"若仍不可用，请手动使用 {sms_root}/_pre_restore_backup_<ts>_*.tar "
        "预备份文件进行回滚。"
    )


# =========================== Provider 语义路径（方案 Phase 1） ===========================

FORMAT_VERSION = 1

# content 通道候选列（P0110 实测 schema ∪ 事故报告异机 schema；缺失列探测丢弃）
SMS_COLS = [
    "_id", "thread_id", "address", "person", "date", "date_sent", "protocol",
    "read", "status", "type", "reply_path_present", "subject", "body",
    "service_center", "locked", "sub_id", "error_code", "creator", "seen",
    "priority", "failed_group", "success_group_num", "calendar", "regular_time",
    "deleted_group_num", "retry_index", "due_time", "show_sim_icon", "sim_id",
    "phone_id", "is_verify_code", "contains_otp", "read_restriction", "tr_id",
]
PDU_COLS = [
    "_id", "thread_id", "date", "date_sent", "msg_box", "read", "m_id", "sub",
    "sub_cs", "ct_t", "ct_l", "exp", "m_cls", "m_type", "v", "m_size", "pri",
    "rr", "rpt_a", "resp_st", "st", "tr_id", "retr_st", "retr_txt",
    "retr_txt_cs", "read_status", "ct_cls", "resp_txt", "d_tm", "d_rpt",
    "locked", "sub_id", "seen", "creator", "text_only", "show_sim_icon",
    "sim_id", "phone_id", "read_restriction",
]
PART_COLS = [
    "_id", "mid", "seq", "ct", "name", "chset", "cd", "fn", "cid", "cl",
    "ctt_s", "ctt_t", "_data", "text", "sub_id",
]
ADDR_COLS = [
    "_id", "msg_id", "contact_id", "address", "type", "charset", "sub_id",
    "noti_name", "logo_name",
]

# 整型列（content 通道导出为字符串，恢复时按此回转；root 通道以 pragma 为准写入 manifest）
SMS_INT_COLS = {
    "_id", "thread_id", "person", "date", "date_sent", "protocol", "read",
    "status", "type", "reply_path_present", "locked", "sub_id", "error_code",
    "seen", "priority", "failed_group", "success_group_num", "calendar",
    "regular_time", "deleted_group_num", "retry_index", "due_time",
    "show_sim_icon", "sim_id", "phone_id", "is_verify_code", "contains_otp",
    "read_restriction", "tr_id",
}
PDU_INT_COLS = {
    "_id", "thread_id", "date", "date_sent", "msg_box", "read", "sub_cs",
    "exp", "m_cls", "m_type", "v", "m_size", "pri", "rr", "rpt_a", "resp_st",
    "st", "tr_id", "retr_st", "retr_txt_cs", "read_status", "ct_cls", "d_rpt",
    "locked", "sub_id", "seen", "text_only", "show_sim_icon", "sim_id",
    "phone_id", "read_restriction",
}
PART_INT_COLS = {"_id", "mid", "seq", "chset", "ctt_s", "sub_id"}
ADDR_INT_COLS = {"_id", "msg_id", "contact_id", "type", "charset", "sub_id"}

# 恢复时不透传的列：_id 由目标端分配、thread_id 由目标端按地址重建、
# sub_id 为运行时 SIM 槽位（实测：短信不传 → Provider 取默认槽且可见；
# 彩信显式传 -1，实测可见）
SMS_SKIP_RESTORE = {"_id", "thread_id", "sub_id"}
PDU_SKIP_RESTORE = {"_id", "thread_id"}
PART_SKIP_RESTORE = {"_id", "mid", "_data"}
ADDR_SKIP_RESTORE = {"_id", "msg_id", "contact_id", "sub_id"}

# 短信 type → 文件夹 URI（type 与文件夹一致，避免 Provider 改写语义）
_SMS_TYPE_URI = {
    1: "content://sms/inbox", 2: "content://sms/sent", 3: "content://sms/draft",
    4: "content://sms/outbox", 5: "content://sms/failed",
    6: "content://sms/queued",
}


def _int_cols(column_types: Optional[dict], fallback: set) -> set:
    """从 manifest 的 column_types 取整型列集合；缺失时用内置兜底。"""
    if not column_types:
        return set(fallback)
    return {c for c, t in column_types.items()
            if str(t).upper().startswith("INT")}


def _typed_row(row: Dict[str, Any], int_cols: set) -> Dict[str, Any]:
    """按列类型归一：INTEGER 列回转 int（空/非法 → None），其余转 str。"""
    out: Dict[str, Any] = {}
    for k, v in row.items():
        if v is None:
            out[k] = None
        elif k in int_cols:
            if v == "":
                out[k] = None
            else:
                try:
                    out[k] = int(v)
                except (TypeError, ValueError):
                    out[k] = None
        else:
            out[k] = str(v)
    return out


def _jsonl_write(path: Path, rows: List[Dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _jsonl_read(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def _max_id(uri: str, where: Optional[str] = None) -> int:
    ids = content.query_ids(uri, where=where)
    return max(ids) if ids else 0


def _default_column_types() -> Dict[str, Dict[str, str]]:
    def mk(int_set: set, cols: List[str]) -> Dict[str, str]:
        return {c: ("INTEGER" if c in int_set else "TEXT") for c in cols}
    return {"sms": mk(SMS_INT_COLS, SMS_COLS), "pdu": mk(PDU_INT_COLS, PDU_COLS),
            "part": mk(PART_INT_COLS, PART_COLS),
            "addr": mk(ADDR_INT_COLS, ADDR_COLS)}


# -------------------------- 备份：读取 --------------------------

def _pull_db_tar(dest: Path) -> Path:
    """root：把 databases 目录打 tar 拉回（与 legacy 预备份同构）。"""
    ts = int(time.time() * 1000)
    remote = f"/data/local/tmp/sms_db_{ts}.tar"
    size = _tar_remote_dir(PKG_ROOT, "databases", remote)
    if not size:
        raise RuntimeError(f"{PKG_ROOT}/databases 不存在或打包为空")
    try:
        adb.pull(remote, dest)
    finally:
        adb.shell(f"rm -f '{remote}'", check=False)
    return dest


def _pull_and_locate_db(td: Path) -> Path:
    """拉取 databases 目录 tar 到临时目录并解包，返回 mmssms.db 路径。"""
    local_tar = td / "db.tar"
    _pull_db_tar(local_tar)
    db_dir = td / "db"
    with tarfile.open(local_tar) as tf:
        tf.extractall(db_dir)
    db_path = db_dir / "databases" / "mmssms.db"
    if not db_path.exists():
        cand = list(db_dir.rglob("mmssms.db"))
        if not cand:
            raise RuntimeError("备份 tar 中未找到 mmssms.db")
        db_path = cand[0]
    return db_path


def _read_via_sqlite(sms_root: Path
                     ) -> Tuple[List[dict], List[dict], dict, str]:
    """root 通道：宿主 sqlite3 直读——覆盖 content 视图滤掉的行与受限 pdu。"""
    with tempfile.TemporaryDirectory(prefix="sms_bak_") as td:
        db_path = _pull_and_locate_db(Path(td))
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        schema: Dict[str, List[Tuple[str, str]]] = {}
        for t in ("sms", "pdu", "part", "addr"):
            schema[t] = [(r[1], (r[2] or "TEXT").upper())
                         for r in con.execute(f"pragma table_info({t})")]
        sms_rows = [dict(r) for r in con.execute(
            "select * from sms order by date ASC")]
        pdus = [dict(r) for r in con.execute(
            "select * from pdu order by date ASC")]
        parts = [dict(r) for r in con.execute(
            "select * from part order by mid ASC, seq ASC")]
        addrs = [dict(r) for r in con.execute(
            "select * from addr order by msg_id ASC, _id ASC")]
        con.close()

    parts_by_mid: Dict[int, List[dict]] = {}
    for p in parts:
        parts_by_mid.setdefault(int(p.get("mid") or 0), []).append(p)
    addr_by_msg: Dict[int, List[dict]] = {}
    for a in addrs:
        addr_by_msg.setdefault(int(a.get("msg_id") or 0), []).append(a)

    # 二进制 part：_data 指向设备文件 → 批量拉到 parts/
    bin_paths = [p["_data"] for p in parts if p.get("_data")]
    bin_files: Dict[str, str] = {}
    if bin_paths:
        bin_files = _pull_app_parts(bin_paths, sms_root / "parts")

    mms_entries: List[dict] = []
    for pdu in pdus:
        pid = int(pdu.get("_id") or 0)
        plist = []
        for p in parts_by_mid.get(pid, []):
            e = dict(p)
            data_path = e.pop("_data", None)
            if data_path:
                fname = bin_files.get(str(data_path))
                if fname:
                    e["bin"] = fname
                else:
                    e["bin_missing"] = True
            plist.append(e)
        mms_entries.append({
            "pdu": pdu,
            "addr": [dict(a) for a in addr_by_msg.get(pid, [])],
            "parts": plist,
        })

    column_types = {t: {c: ty for c, ty in cols}
                    for t, cols in schema.items()}
    return sms_rows, mms_entries, column_types, "sqlite"


def _pull_app_parts(paths: List[str], parts_dir: Path) -> Dict[str, str]:
    """按父目录分组 tar 拉取二进制 part 文件，返回 {设备路径: 本地文件名}。"""
    parts_dir.mkdir(parents=True, exist_ok=True)
    result: Dict[str, str] = {}
    by_parent: Dict[str, List[str]] = {}
    for p in paths:
        pp = PurePosixPath(p)
        by_parent.setdefault(str(pp.parent), []).append(pp.name)
    ts = int(time.time() * 1000)
    for i, (parent, names) in enumerate(by_parent.items()):
        remote = f"/data/local/tmp/partf_{ts}_{i}.tar"
        quoted = " ".join(content.sh_word(n) for n in names)
        local = parts_dir / f"_pull_{i}.tar"
        try:
            adb.shell(f"cd {content.sh_word(parent)} && "
                      f"tar -cpf {content.sh_word(remote)} {quoted} && "
                      f"chmod 644 {content.sh_word(remote)}")
            adb.pull(remote, local)
            with tarfile.open(local) as tf:
                for m in tf.getmembers():
                    if not m.isfile() or PurePosixPath(m.name).name != m.name:
                        continue
                    tf.extract(m, parts_dir)
                    result[str(PurePosixPath(parent) / m.name)] = m.name
        finally:
            adb.shell(f"rm -f {content.sh_word(remote)}", check=False)
            local.unlink(missing_ok=True)
    return result


def _read_via_content(sms_root: Path
                      ) -> Tuple[List[dict], List[dict], dict, str]:
    """无 root 通道：content URI 逐列读（可见集；受限项见 manifest 说明）。"""
    sms_d = content.query_columns("content://sms", SMS_COLS, sort="date ASC")
    sms_rows = sorted(sms_d.values(),
                      key=lambda r: int(r.get("date") or 0))
    pdu_d = content.query_columns("content://mms", PDU_COLS, sort="date ASC")
    parts_dir = sms_root / "parts"
    mms_entries: List[dict] = []
    for pid in sorted(pdu_d, key=lambda i: int(pdu_d[i].get("date") or 0)):
        pdu = pdu_d[pid]
        parts_d = content.query_columns("content://mms/part", PART_COLS,
                                        where=f"mid={pid}", sort="seq ASC")
        addrs_d = content.query_columns(f"content://mms/{pid}/addr", ADDR_COLS,
                                        sort="_id ASC")
        plist = []
        for p in parts_d.values():
            e = dict(p)
            if e.get("_data"):
                blob = b""
                try:
                    blob = content.read_blob(f"content://mms/part/{e['_id']}")
                except Exception:  # noqa: BLE001
                    logger.warning("part %s 附件读取失败", e["_id"])
                if blob:
                    parts_dir.mkdir(parents=True, exist_ok=True)
                    fname = f"p{pid}_part{e['_id']}"
                    (parts_dir / fname).write_bytes(blob)
                    e["bin"] = fname
                else:
                    e["bin_missing"] = True
            plist.append(e)
        mms_entries.append({"pdu": pdu,
                            "addr": list(addrs_d.values()),
                            "parts": plist})
    return sms_rows, mms_entries, _default_column_types(), "content"


# -------------------------- 备份入口 --------------------------

def backup(dest_dir: Path) -> None:
    ui.progress_start("短信 Provider 读预检")
    content.preflight_read("content://sms", "content://mms")
    ui.progress_done("短信 Provider 读预检", True)

    info = _get_device_info()
    sms_root = dest_dir / "sms"
    sms_root.mkdir(parents=True, exist_ok=True)

    use_root = adb.has_root_access()
    ui.progress_start("停止短信应用（一致性快照）")
    _stop_all_sms_processes()
    time.sleep(0.8)
    ui.progress_done("停止短信应用（一致性快照）", True)

    if use_root:
        step = "直读 mmssms.db（root，完整覆盖）"
        ui.progress_start(step)
        try:
            sms_rows, mms_entries, col_types, channel = _read_via_sqlite(
                sms_root)
        except Exception as exc:
            ui.progress_done(step, False, str(exc))
            raise
    else:
        step = "content URI 读取（无 root）"
        ui.progress_start(step)
        try:
            sms_rows, mms_entries, col_types, channel = _read_via_content(
                sms_root)
        except Exception as exc:
            ui.progress_done(step, False, str(exc))
            raise
    ui.progress_done(step, True,
                     f"短信 {len(sms_rows)} 条 / 彩信 {len(mms_entries)} 条")

    ui.progress_start("写 sms.jsonl / mms.jsonl / manifest.json")
    _jsonl_write(sms_root / "sms.jsonl", sms_rows)
    _jsonl_write(sms_root / "mms.jsonl", mms_entries)
    n_parts = sum(len(e.get("parts") or []) for e in mms_entries)
    n_bin = sum(1 for e in mms_entries for p in (e.get("parts") or [])
                if p.get("bin"))
    n_addr = sum(len(e.get("addr") or []) for e in mms_entries)
    manifest = {
        "format_version": FORMAT_VERSION,
        "channel": "provider",
        "read_channel": channel,
        "created_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "source_package": PKG,
        "source_device": info,
        "counts": {"sms": len(sms_rows), "mms": len(mms_entries),
                   "parts": n_parts, "binary_parts": n_bin, "addr": n_addr},
        "column_types": col_types,
        "files": ["sms.jsonl", "mms.jsonl", "parts/"],
        "notes": ("content 通道仅含 Provider 可见集（sub_id 过滤行、"
                  "受限 msg_box/m_type 的 pdu 不可见）；root 通道为全量"
                  if channel == "content" else "root 直读全量"),
    }
    (sms_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    ui.progress_done("写 sms.jsonl / mms.jsonl / manifest.json", True,
                     f"sms={len(sms_rows)} mms={len(mms_entries)} "
                     f"parts={n_parts}(bin={n_bin})")


# -------------------------- 恢复：辅助 --------------------------

def _snapshot_db(sms_root: Path) -> Path:
    """replace+root：把目标端现有 databases 目录预备份到本地（可整体回滚）。"""
    ts = _dt.datetime.now().strftime("%Y%m%d%H%M%S")
    remote = f"/data/local/tmp/_sms_pre_{ts}.tar"
    local = sms_root / f"_pre_restore_backup_{ts}_databases.tar"
    size = _tar_remote_dir(PKG_ROOT, "databases", remote)
    if not size:
        raise RuntimeError("replace 预快照失败：目标端 databases 不存在")
    try:
        adb.pull(remote, local)
    finally:
        adb.shell(f"rm -f '{remote}'", check=False)
    return local


def _delete_all_mms() -> None:
    """清空 content 可见集的彩信（逐 pdu 删 addr/part 再删 pdu）。"""
    for pid in content.query_ids("content://mms"):
        try:
            content.delete_where(f"content://mms/{pid}/addr", "_id>0")
            content.delete_where(f"content://mms/{pid}/part", "_id>0")
        except Exception:  # noqa: BLE001
            logger.warning("清理 pdu %s 的 addr/part 失败", pid)
    content.delete_where("content://mms", "1=1")
    try:
        content.delete_where("content://mms/part", "1=1")  # 孤儿 part 兜底
    except Exception:  # noqa: BLE001
        logger.warning("全局 part 清理失败（忽略）")


def _rollback(anchors: Dict[str, int], created_pdus: List[int],
              pre_tar: Optional[Path], mode: str) -> None:
    if mode == "replace" and pre_tar is not None and adb.has_root_access():
        # root 快照整体回滚（push+untar+权限修复，复用 legacy 辅助）
        _stop_all_sms_processes()
        ts = _dt.datetime.now().strftime("%H%M%S%f")
        _push_untar_remote(pre_tar, f"/data/local/tmp/_sms_rb_{ts}.tar",
                           PKG_ROOT, "databases")
        _stop_all_sms_processes()
        logger.info("已用预备份整体回滚 databases/")
        return
    # 锚点回滚：只清本次插入的行
    content.delete_where("content://sms", f"_id>{anchors['sms']}")
    for pid in created_pdus:
        try:
            content.delete_where(f"content://mms/{pid}/addr", "_id>0")
            content.delete_where(f"content://mms/{pid}/part", "_id>0")
        except Exception:  # noqa: BLE001
            logger.warning("回滚 pdu %s 的子行失败", pid)
    content.delete_where("content://mms", f"_id>{anchors['mms']}")
    try:
        content.delete_where("content://mms/part", f"_id>{anchors['part']}")
    except Exception:  # noqa: BLE001
        logger.warning("回滚 part 锚点失败（忽略）")


# -------------------------- 恢复：导入 --------------------------

def _root_fingerprints() -> Tuple[set, set]:
    """root：目标端全量指纹 → (精确 (address,date,body), 等价 (address,body))。

    等价指纹用于规避 OEM 内容去重（实测 nubia 按 address+body 拒绝重复
    内容，且目标可能在 content 不可见的行/表中）。
    """
    with tempfile.TemporaryDirectory(prefix="sms_fp_") as td:
        db_path = _pull_and_locate_db(Path(td))
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = con.execute("select address, date, body from sms").fetchall()
        con.close()
    exact = {(str(a or ""), str(d or ""), str(b or "")) for a, d, b in rows}
    equiv = {(str(a or ""), str(b or "")) for a, d, b in rows}
    return exact, equiv


def _root_pdu_fingerprints() -> set:
    """root：目标端全量 (date,sub_id,m_type) 彩信指纹。"""
    with tempfile.TemporaryDirectory(prefix="mms_fp_") as td:
        db_path = _pull_and_locate_db(Path(td))
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        fps = {(str(d or ""), str(s or ""), str(m or ""))
               for d, s, m in con.execute(
                   "select date, sub_id, m_type from pdu")}
        con.close()
    return fps


def _restore_sms(rows: List[dict], col_types: dict, mode: str
                 ) -> Dict[str, int]:
    """导入短信（content 通道），返回统计 dict：
    {"inserted", "dup", "dup_equiv", "refused"}。"""
    int_cols = _int_cols(col_types, SMS_INT_COLS)
    exact_fps: set = set()
    equiv_fps: set = set()
    if mode == "merge" and rows:
        if adb.has_root_access():
            exact_fps, equiv_fps = _root_fingerprints()
        else:
            existing = content.query_columns("content://sms",
                                             ["address", "date", "body"])
            exact_fps = {
                (str(r.get("address") or ""), str(r.get("date") or ""),
                 str(r.get("body") or ""))
                for r in existing.values()
            }
            equiv_fps = {
                (str(r.get("address") or ""), str(r.get("body") or ""))
                for r in existing.values()
            }
    stats = {"inserted": 0, "dup": 0, "dup_equiv": 0, "refused": 0}
    thread_cache: Dict[str, Optional[int]] = {}
    by_type: Dict[int, List[dict]] = {}
    for row in rows:
        addr_s = str(row.get("address") or "")
        body_s = str(row.get("body") or "")
        date_s = str(row.get("date") or "")
        if (addr_s, date_s, body_s) in exact_fps:
            stats["dup"] += 1
            continue
        if (addr_s, body_s) in equiv_fps:
            # 目标已有等价内容（同文不同时间）：Provider 会按内容去重拒绝，
            # 跳过以免硬失败——语义上等价数据已在目标端存在。
            stats["dup_equiv"] += 1
            continue
        out = _typed_row(
            {k: v for k, v in row.items() if k not in SMS_SKIP_RESTORE},
            int_cols)
        addr = row.get("address")
        if addr:
            addr = str(addr)
            if addr not in thread_cache:
                try:
                    thread_cache[addr] = content.query_thread_id(addr)
                except Exception:  # noqa: BLE001
                    logger.warning("获取会话失败 address=%r", addr)
                    thread_cache[addr] = None
            if thread_cache[addr] is not None:
                out["thread_id"] = thread_cache[addr]
        try:
            t = int(out.get("type") or 1)
        except (TypeError, ValueError):
            t = 1
        by_type.setdefault(t, []).append(out)

    def _exists(row: dict) -> bool:
        """存在性核对：date + body 指纹（不用 address——号码可能被归一化）。"""
        clauses = []
        if row.get("date") is not None:
            clauses.append(f"date={int(row['date'])}")
        if row.get("body"):
            clauses.append(f"body={content.sql_quote(str(row['body']))}")
        elif row.get("address"):
            clauses.append(
                f"address={content.sql_quote(str(row['address']))}")
        if not clauses:
            return False
        return bool(content.query_col("content://sms", "_id",
                                      where=" AND ".join(clauses)))

    refused_rows: List[dict] = []
    for t in sorted(by_type):
        rs = by_type[t]
        uri = _SMS_TYPE_URI.get(t, "content://sms")
        content.insert_batch(
            uri, rs,
            exists_check=_exists,
            refused_as_skip=(mode == "merge"),
            refused_out=refused_rows,
            on_batch=lambda d, tt, _t=t: logger.info(
                "插入 type=%s 短信 %d/%d", _t, d, tt))
        stats["inserted"] += len(rs)
    stats["refused"] = len(refused_rows)
    stats["inserted"] -= stats["refused"]
    return stats


def _restore_mms(entries: List[dict], column_types: dict,
                 created_pdus: List[int], sms_root: Path,
                 mode: str, pdu_fps: set) -> Dict[str, int]:
    """导入彩信（pdu → parts → addr），返回统计。"""
    pdu_int = _int_cols((column_types or {}).get("pdu"), PDU_INT_COLS)
    part_int = _int_cols((column_types or {}).get("part"), PART_INT_COLS)
    addr_int = _int_cols((column_types or {}).get("addr"), ADDR_INT_COLS)
    thread_cache: Dict[str, Optional[int]] = {}
    stats = {"mms": 0, "parts": 0, "bin_ok": 0, "bin_fail": 0, "skip": 0,
             "refused": 0}
    total = len(entries)
    for idx, entry in enumerate(entries):
        pdu_raw = entry.get("pdu") or {}
        fp = (str(pdu_raw.get("date") or ""), str(pdu_raw.get("sub_id") or ""),
              str(pdu_raw.get("m_type") or ""))
        if mode == "merge" and fp in pdu_fps:
            stats["skip"] += 1
            continue
        out = _typed_row(
            {k: v for k, v in pdu_raw.items() if k not in PDU_SKIP_RESTORE},
            pdu_int)
        out["sub_id"] = -1  # 实测 -1 在受限视图下可见
        recipients = [str(a.get("address")) for a in (entry.get("addr") or [])
                      if a.get("address")]
        if recipients:
            key = ",".join(recipients)
            if key not in thread_cache:
                try:
                    thread_cache[key] = content.query_thread_id(key)
                except Exception:  # noqa: BLE001
                    logger.warning("获取彩信会话失败 recipients=%r", key)
                    thread_cache[key] = None
            if thread_cache[key] is not None:
                out["thread_id"] = thread_cache[key]
        before_max = _max_id("content://mms")
        content.insert("content://mms", out)
        new_pid = _max_id("content://mms")
        if new_pid == before_max:
            if mode == "merge":
                # OEM 内容去重（nubia：本机曾收到的记录在 Provider 目录之外，
                # pm clear 也清不掉）→ 目标端视为已有等价内容，跳过。
                logger.warning(
                    "彩信 pdu 被 Provider 内容去重拒绝，跳过: date=%s "
                    "msg_box=%s m_type=%s", out.get("date"),
                    out.get("msg_box"), out.get("m_type"))
                stats["refused"] += 1
                continue
            raise RuntimeError(
                f"彩信 pdu 插入被 Provider 静默丢弃: "
                f"date={out.get('date')} msg_box={out.get('msg_box')} "
                f"m_type={out.get('m_type')}")
        created_pdus.append(new_pid)

        parts_expected = len(entry.get("parts") or [])
        for p in (entry.get("parts") or []):
            prow = _typed_row(
                {k: v for k, v in p.items() if k not in PART_SKIP_RESTORE},
                part_int)
            content.insert(f"content://mms/{new_pid}/part", prow)
            stats["parts"] += 1
            bin_name = p.get("bin")
            if bin_name:
                fpath = sms_root / "parts" / str(bin_name)
                if fpath.exists():
                    ids = content.query_ids("content://mms/part",
                                            where=f"mid={new_pid}")
                    try:
                        content.write_blob(
                            f"content://mms/part/{max(ids)}",
                            fpath.read_bytes())
                        stats["bin_ok"] += 1
                    except Exception:  # noqa: BLE001
                        logger.exception("附件写入失败 %s", bin_name)
                        stats["bin_fail"] += 1
                else:
                    logger.warning("附件文件缺失: %s", fpath)
                    stats["bin_fail"] += 1

        if parts_expected:
            got = len(content.query_ids("content://mms/part",
                                        where=f"mid={new_pid}"))
            if got != parts_expected:
                raise RuntimeError(
                    f"pdu {new_pid} part 数不符: 期望 {parts_expected}, "
                    f"实际 {got}")

        for a in (entry.get("addr") or []):
            arow = _typed_row(
                {k: v for k, v in a.items() if k not in ADDR_SKIP_RESTORE},
                addr_int)
            if arow:
                content.insert(f"content://mms/{new_pid}/addr", arow)

        stats["mms"] += 1
        if (idx + 1) % 10 == 0 or idx + 1 == total:
            logger.info("导入彩信 %d/%d", idx + 1, total)
    return stats


# -------------------------- 恢复：replace+root 的 SQL 导行通道 --------------------------
#
# 实测（Phase 0 §10.3）：nubia Provider 对 content 插入做 OEM 内容去重
# （按 address+body，目标可不在 sms 表内、force-stop 也清不掉），replace
# 清空后重插会命中去重被静默拒绝。SQL 导行直接在宿主侧操作 db 文件，
# 完全绕过 Provider 插入钩子：无去重、单事务近原子、且速度为秒级。
# schema 由目标端自己的表定义（pragma 列交集），数据行语义与 content 通道一致。

def _resolve_threads_for_sql(sms_rows: List[dict],
                             mms_entries: List[dict]
                             ) -> Dict[str, Optional[int]]:
    """SQL 通道预解析会话线程。

    **必须在拉库副本之前调用**：threadID 查询会在设备端创建线程行，
    若先拉库后建线程，推回修改版时会抹掉这些新建的线程行。
    """
    cache: Dict[str, Optional[int]] = {}

    def _res(key: str) -> Optional[int]:
        if key not in cache:
            try:
                cache[key] = content.query_thread_id(key)
            except Exception:  # noqa: BLE001
                logger.warning("获取会话失败 recipient=%r", key)
                cache[key] = None
        return cache[key]

    for row in sms_rows:
        a = row.get("address")
        if a:
            _res(str(a))
    for e in mms_entries:
        recips = [str(a.get("address")) for a in (e.get("addr") or [])
                  if a.get("address")]
        if recips:
            _res(",".join(recips))
    return cache


def _sql_insert(con: sqlite3.Connection, table: str, row: dict,
                target_cols: set) -> Optional[int]:
    """按目标表列交集插入一行，返回 rowid（None = 无可用列）。"""
    cols = [k for k in row if k in target_cols]
    if not cols:
        return None
    placeholders = ",".join("?" * len(cols))
    cur = con.execute(
        f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})",
        [row[k] for k in cols])
    return cur.lastrowid


def _replace_via_sql(sms_rows: List[dict], mms_entries: List[dict],
                     column_types: dict, sms_root: Path,
                     thread_cache: Dict[str, Optional[int]]
                     ) -> Dict[str, int]:
    """replace+root：拉库副本 → 本地事务（清空+导行）→ 推回。

    返回 {"sms","mms","parts","bin_ok","bin_fail"}。失败时本地事务回滚，
    设备端未被触碰（推回失败由 _push_untar_remote 自带回滚原目录）。
    """
    stats = {"sms": 0, "mms": 0, "parts": 0, "bin_ok": 0, "bin_fail": 0}
    pending_blobs: List[Tuple[int, str]] = []
    with tempfile.TemporaryDirectory(prefix="sms_sql_") as td:
        db_path = _pull_and_locate_db(Path(td))
        con = sqlite3.connect(db_path)
        try:
            tgt = {t: {r[1] for r in con.execute(f"pragma table_info({t})")}
                   for t in ("sms", "pdu", "part", "addr")}
            # 清空（addr/part/pdu/sms；threads/FTS 由表触发器联动维护）
            con.execute("DELETE FROM addr")
            con.execute("DELETE FROM part")
            con.execute("DELETE FROM pdu")
            con.execute("DELETE FROM sms")

            sms_int = _int_cols((column_types or {}).get("sms"), SMS_INT_COLS)
            for r in sms_rows:
                out = _typed_row(
                    {k: v for k, v in r.items()
                     if k not in SMS_SKIP_RESTORE}, sms_int)
                out["sub_id"] = -1  # 不透传 SIM 槽位（-1 = 默认/任意）
                a = r.get("address")
                tid = thread_cache.get(str(a)) if a else None
                if tid is not None:
                    out["thread_id"] = tid
                _sql_insert(con, "sms", out, tgt["sms"])
                stats["sms"] += 1

            pdu_int = _int_cols((column_types or {}).get("pdu"), PDU_INT_COLS)
            part_int = _int_cols((column_types or {}).get("part"),
                                 PART_INT_COLS)
            addr_int = _int_cols((column_types or {}).get("addr"),
                                 ADDR_INT_COLS)
            for e in mms_entries:
                pdu_raw = e.get("pdu") or {}
                out = _typed_row(
                    {k: v for k, v in pdu_raw.items()
                     if k not in PDU_SKIP_RESTORE}, pdu_int)
                out["sub_id"] = -1
                recips = [str(a.get("address"))
                          for a in (e.get("addr") or [])
                          if a.get("address")]
                if recips:
                    tid = thread_cache.get(",".join(recips))
                    if tid is not None:
                        out["thread_id"] = tid
                pid = _sql_insert(con, "pdu", out, tgt["pdu"])
                stats["mms"] += 1

                for p in (e.get("parts") or []):
                    prow = _typed_row(
                        {k: v for k, v in p.items()
                         if k not in PART_SKIP_RESTORE}, part_int)
                    prow["mid"] = pid
                    prow["sub_id"] = -1
                    prid = _sql_insert(con, "part", prow, tgt["part"])
                    stats["parts"] += 1
                    if p.get("bin") and prid is not None:
                        pending_blobs.append((prid, str(p["bin"])))

                for a in (e.get("addr") or []):
                    arow = _typed_row(
                        {k: v for k, v in a.items()
                         if k not in ADDR_SKIP_RESTORE}, addr_int)
                    arow["msg_id"] = pid
                    arow["sub_id"] = -1
                    _sql_insert(con, "addr", arow, tgt["addr"])
            con.commit()
        except Exception:
            con.rollback()
            con.close()
            raise
        con.close()

        # 打成与 legacy 同构的 tar（member: databases/mmssms.db）推回
        local_tar = Path(td) / "modified.tar"
        with tarfile.open(local_tar, "w") as tf:
            tf.add(db_path, arcname="databases/mmssms.db")
        ts = int(time.time() * 1000)
        _push_untar_remote(local_tar, f"/data/local/tmp/_sms_sql_{ts}.tar",
                           PKG_ROOT, "databases")
        _stop_all_sms_processes()

    # 二进制附件：推回后经 content write 落文件（Provider 自动回填 _data）
    for prid, bin_name in pending_blobs:
        fpath = sms_root / "parts" / bin_name
        if fpath.exists():
            try:
                content.write_blob(f"content://mms/part/{prid}",
                                   fpath.read_bytes())
                stats["bin_ok"] += 1
            except Exception:  # noqa: BLE001
                logger.exception("附件写入失败 %s", bin_name)
                stats["bin_fail"] += 1
        else:
            logger.warning("附件文件缺失: %s", fpath)
            stats["bin_fail"] += 1
    return stats


def _verify_sql_counts(sms_rows: List[dict], mms_entries: List[dict]
                       ) -> None:
    """SQL 通道推回后的全量对账（root 直读，含 content 不可见行）。"""
    with tempfile.TemporaryDirectory(prefix="sms_vfy_") as td:
        db_path = _pull_and_locate_db(Path(td))
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        n_sms = con.execute("select count(*) from sms").fetchone()[0]
        n_mms = con.execute("select count(*) from pdu").fetchone()[0]
        con.close()
    if n_sms != len(sms_rows):
        raise RuntimeError(
            f"SQL 恢复对账失败: 库内短信 {n_sms} != 导出 {len(sms_rows)}")
    if n_mms != len(mms_entries):
        raise RuntimeError(
            f"SQL 恢复对账失败: 库内彩信 {n_mms} != 导出 {len(mms_entries)}")
    logger.info("SQL 恢复对账通过: sms=%d mms=%d", n_sms, n_mms)


# -------------------------- 恢复入口 --------------------------

def restore(src_dir: Path) -> None:
    sms_root = src_dir / "sms"
    manifest_path = sms_root / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"未找到 sms/manifest.json: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("channel") != "provider":
        logger.info("旧格式备份（channel 缺失），走 root tar 恢复路径")
        return _legacy_restore(src_dir)

    sms_rows = _jsonl_read(sms_root / "sms.jsonl")
    mms_entries = _jsonl_read(sms_root / "mms.jsonl")
    column_types = manifest.get("column_types") or {}
    mode = ui.restore_mode()

    ui.progress_start("短信写预检（AppOps 授权 + 占位读写）")
    content.preflight_write_sms()
    content.preflight_read("content://mms")
    ui.progress_done("短信写预检", True, "WRITE_SMS=allow，占位行读写通过")

    ui.progress_start("停止短信应用（释放并发写）")
    _stop_all_sms_processes()
    time.sleep(0.8)
    ui.progress_done("停止短信应用（释放并发写）", True)

    anchors = {"sms": _max_id("content://sms"),
               "mms": _max_id("content://mms"),
               "part": _max_id("content://mms/part")}
    created_pdus: List[int] = []
    pre_tar: Optional[Path] = None
    # replace+root → SQL 导行通道（绕过 OEM 内容去重、单事务、秒级）
    use_sql = (mode == "replace" and adb.has_root_access())
    sms_stats: Dict[str, int] = {"inserted": 0, "dup": 0, "dup_equiv": 0,
                                 "refused": 0}
    mms_stats: Dict[str, int] = {"mms": 0, "parts": 0, "bin_ok": 0,
                                 "bin_fail": 0, "skip": 0}
    try:
        if mode == "replace" and not use_sql:
            if adb.has_root_access():
                ui.progress_start("replace 预快照（root，可整体回滚）")
                pre_tar = _snapshot_db(sms_root)
                ui.progress_done("replace 预快照（root，可整体回滚）", True,
                                 pre_tar.name)
            else:
                ui.show_warning(
                    "replace 模式且无 root：无法快照原数据。恢复失败只能"
                    "清除本次插入的行，原短信/彩信将无法找回，请确认已自行导出。"
                    "（本设备 OEM 对短信插入做内容去重，replace 可能因"
                    "去重拒绝个别行而失败；建议改用 merge 或 root。）")
            ui.progress_start("清空目标端短信/彩信（content 可见集）")
            _delete_all_mms()
            content.delete_where("content://sms", "1=1")
            ui.progress_done("清空目标端短信/彩信（content 可见集）", True)

        if use_sql:
            # 线程预解析必须在拉库之前（threadID 查询会在设备端建线程行）
            ui.progress_start("预解析会话线程（SQL 通道）")
            thread_cache = _resolve_threads_for_sql(sms_rows, mms_entries)
            ui.progress_done("预解析会话线程（SQL 通道）", True,
                             f"{len(thread_cache)} 个会话")
            ui.progress_start(
                f"SQL 导行恢复（事务清空+重写 {len(sms_rows)} 条短信）")
            sql_stats = _replace_via_sql(sms_rows, mms_entries, column_types,
                                         sms_root, thread_cache)
            ui.progress_done(
                f"SQL 导行恢复（事务清空+重写 {len(sms_rows)} 条短信）", True,
                f"sms={sql_stats['sms']} mms={sql_stats['mms']} "
                f"part={sql_stats['parts']} 附件={sql_stats['bin_ok']}"
                + (f"(失败{sql_stats['bin_fail']})"
                   if sql_stats["bin_fail"] else ""))
            sms_stats = {"inserted": sql_stats["sms"], "dup": 0,
                         "dup_equiv": 0, "refused": 0}
            mms_stats = {"mms": sql_stats["mms"], "parts": sql_stats["parts"],
                         "bin_ok": sql_stats["bin_ok"],
                         "bin_fail": sql_stats["bin_fail"], "skip": 0}
        else:
            ui.progress_start(f"导入短信（{len(sms_rows)} 条，模式 {mode}）")
            sms_stats = _restore_sms(sms_rows,
                                     column_types.get("sms") or {}, mode)
            ui.progress_done(f"导入短信（{len(sms_rows)} 条，模式 {mode}）",
                             True,
                             f"新增 {sms_stats['inserted']}，"
                             f"精确去重 {sms_stats['dup']}，"
                             f"等价跳过 "
                             f"{sms_stats['dup_equiv'] + sms_stats['refused']}")

            if mms_entries:
                mms_fps: set = set()
                if mode == "merge":
                    if adb.has_root_access():
                        mms_fps = _root_pdu_fingerprints()
                    else:
                        ex = content.query_columns(
                            "content://mms", ["date", "sub_id", "m_type"])
                        mms_fps = {
                            (str(r.get("date") or ""),
                             str(r.get("sub_id") or ""),
                             str(r.get("m_type") or ""))
                            for r in ex.values()
                        }
                ui.progress_start(f"导入彩信（{len(mms_entries)} 条）")
                mms_stats = _restore_mms(mms_entries, column_types,
                                         created_pdus, sms_root, mode,
                                         mms_fps)
                ui.progress_done(f"导入彩信（{len(mms_entries)} 条）", True,
                                 f"新增 {mms_stats['mms']}，"
                                 f"去重跳过 {mms_stats['skip']}，"
                                 f"拒绝 {mms_stats.get('refused', 0)}，"
                                 f"part={mms_stats['parts']} "
                                 f"附件={mms_stats['bin_ok']}"
                                 + (f"(失败{mms_stats['bin_fail']})"
                                    if mms_stats["bin_fail"] else ""))
    except Exception:
        ui.progress_start("恢复失败回滚")
        rb_ok, rb_err = True, ""
        try:
            _rollback(anchors, created_pdus, pre_tar, mode)
        except Exception as exc:  # noqa: BLE001
            logger.exception("回滚失败")
            rb_ok, rb_err = False, str(exc)
        ui.progress_done("恢复失败回滚", rb_ok, rb_err)
        raise

    # 自检（方案 §6.4）：事故崩溃链路 + 计数
    if use_sql:
        ui.progress_start("SQL 恢复全量对账（root 直读，含隐藏行）")
        try:
            _verify_sql_counts(sms_rows, mms_entries)
        except Exception as exc:  # noqa: BLE001
            ui.progress_done("SQL 恢复全量对账（root 直读，含隐藏行）", False,
                             str(exc))
            try:
                _rollback(anchors, created_pdus, pre_tar, mode)
                ui.show_warning("对账失败已用预备份回滚")
            except Exception:  # noqa: BLE001
                logger.exception("对账失败后回滚也失败")
            raise RuntimeError(f"恢复自检失败: {exc}")
        ui.progress_done("SQL 恢复全量对账（root 直读，含隐藏行）", True,
                         f"sms={len(sms_rows)} mms={len(mms_entries)}")
    ui.progress_start("恢复自检（短信计数 + 会话链路）")
    # ① 计数（硬校验）：insert_batch 已逐批对账，这里再报终态
    after_sms = len(content.query_ids("content://sms"))
    after_mms = len(content.query_ids("content://mms"))
    # ② 事故崩溃链路（软校验）：部分 OEM 构建的 conversations URI 存在
    #    静态 SQL bug（实测 NX888J Android17 引用缺失列 rcs_message_id，
    #    与恢复数据无关），失败仅告警不回滚——回滚判定以计数与逐批对账为准。
    conv_ok, conv_err = True, ""
    try:
        content.query_col("content://mms-sms/conversations", "_id")
    except Exception as exc:  # noqa: BLE001
        conv_ok, conv_err = False, str(exc)
        logger.warning("conversations 链路查询失败（OEM 构建 bug?）: %s", exc)
    detail = (f"可见短信 {after_sms} 行 / 可见彩信 {after_mms} 条"
              + ("" if conv_ok else "；⚠️ conversations URI 查询失败(见日志)"))
    ui.progress_done("恢复自检（短信计数 + 会话链路）", True, detail)
    if not conv_ok:
        ui.show_warning(
            "conversations 会话链路查询失败：该 OEM 构建的 URI 可能存在"
            "静态 SQL 缺陷（与恢复数据无关），短信列表显示异常请先"
            "升级/回滚系统版本验证")

    _stop_all_sms_processes()  # 让 Provider 与短信 App 重新加载
    msg = (
        f"短信/彩信恢复完成（模式 {mode}"
        + ("，SQL 导行" if use_sql else "")
        + f"）：新增短信 {sms_stats['inserted']} 条"
        + (f"、彩信 {mms_stats.get('mms', 0)} 条" if mms_entries else "")
        + (f"（精确去重跳过 {sms_stats['dup']} 条）"
           if sms_stats["dup"] else ""))
    equiv_total = (sms_stats.get("refused", 0) + sms_stats.get("dup_equiv", 0)
                   + mms_stats.get("refused", 0))
    if equiv_total:
        msg += (f"。⚠️ {equiv_total} 条内容等价被跳过/被 Provider 去重拒绝"
                "（nubia OEM 对本机曾收到的短信内容有持久去重记录，无 root "
                "无法写入），请核对目标端确已包含这些内容")
    msg += "。请打开「短信」App 确认会话显示正常。"
    ui.show_warning(msg)
