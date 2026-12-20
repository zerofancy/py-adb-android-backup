"""联系人 + 通话记录 备份/恢复实现（Provider 语义通道，无需 root）。

设计依据：docs/specs/shell-provider-backup-restore.md §5.2 / §6.1 / §6.3 / §8。

模块结构
--------
- ``backup()`` 主入口**只走 Provider 路径**（不再产 root tar），写出
  ``contacts/{manifest.json, contacts.vcf, calllog.jsonl}``；
- ``restore()`` 读 manifest：``channel != "provider"`` → 走 legacy root tar
  恢复（``_legacy_restore``，保留其全部预备份/回滚/警告行为）；否则走
  ``_provider_restore``；
- 旧的 root tar 备份逻辑完整保留在 ``_legacy_backup``（仅作兼容/兜底，
  新备份不再调用）；``_ensure_root`` 等辅助函数原样保留；
- vCard 4.0 组装/解析、类型映射、去重指纹、列探测全部是**纯函数**，
  便于离线单测（见 tests/test_contacts_provider.py）。

vCard 字段映射表（双向）
----------------========
===============================  ==========================================
Provider 侧                      vCard 4.0
===============================  ==========================================
raw_contacts.display_name        FN（无结构化姓名行时兜底写入 N 的 GIVEN 位）
mimetype=name（data1..data5）    N:FAMILY;GIVEN;MIDDLE;PREFIX;SUFFIX
                                 = data4;data3;data2;data1;data5
mimetype=phone_v2（data1,number） TEL;TYPE=<token>:<号码>
            （data2,type）        data2 → token 见 _PHONE_TYPE_TOKENS
mimetype=email_v2（data1 地址）   EMAIL;TYPE=<token>:<地址>
            （data2,type）        data2 → token 见 _EMAIL_TYPE_TOKENS
mimetype=note（data1）           NOTE:<备注>
mimetype=organization            ORG:<company>;<department>、TITLE:<title>
            （data1 公司/data2 部门/data3 职位）
mimetype=photo（blob）           PHOTO;ENCODING=b;VALUE=BINARY:<base64>
mimetype=group_membership        CATEGORIES:<组名>[,<组名>...]
            （data1=group_id）   组名经 groups 表换算
groups.title                     manifest.groups（群组注册表，见下）
===============================  ==========================================

- data2 未知的取值不会丢失：导出为 ``TYPE=X-ANDROID-<n>``，导入时原样还原为
  data2=<n>；data2 缺失时导入默认 phone→2(MOBILE)、email→3(OTHER)。
- 自定义标签（phone/email 的 data3 label）**不导出**（契约未要求）。

群组处理决策（选「manifest 注册表」方案，不产 KIND:group 名片）
--------------------------------------------------------------
- 群组**不**写成 ``KIND:group`` 名片：系统联系人 App 导入 vCard 时会把组名
  误建成普通联系人，破坏 Phase 2「与系统 App 互通」验收；
- 全部未删除群组的 title 列表写进 ``manifest.groups``（含无成员的空群组），
  ``counts.groups`` = 群组数；
- 每个联系人的成员关系写在其名片的 ``CATEGORIES``（组名文本，逗号/分号已转义）；
- 恢复时先按 ``manifest.groups ∪ 各名片 CATEGORIES`` 的组名在目标端
  「同名复用、缺失新建」得到 {组名: group_id}，再逐联系人插 group_membership
  data 行；新建失败仅计数 warning，不中断。

照片处理决策
------------
- 备份：对 mimetype=photo 的 data 行执行
  ``content read --uri content://com.android.contacts/data/<row_id>`` 取字节，
  以 ``PHOTO;ENCODING=b;VALUE=BINARY:<base64>`` 写出，按 RFC 6350 做
  **75 八位字节折行 + CRLF**（续行以空格开头）；读取失败/空 → 计入
  ``manifest.photos_skipped`` 并 show_warning，不中断备份；
- 恢复：先插一条 mimetype=photo 的 data 行取回新 row_id，再
  ``content write --uri .../data/<row_id>`` 写回字节；失败 → 尽力删除空
  照片行、计入 photo_fail 并 show_warning，不中断恢复（blob 写回属
  spec §5.3/Phase 0 V3 待真机验证项）。

自检与回滚（spec §6.4 / §6.5）
------------------------------
- 联系人自检：恢复后未删除的 raw_contacts 数 ≥ manifest.counts.contacts
  （merge = 已有+新增 ≥ 导出数；replace = 新增 ≥ 导出数）；不通过 → 按锚点
  回滚本次插入并抛错；
- 通话记录自检：目标端行数 ≥ counts.calllog；不通过 → **仅**回滚本次插入的
  通话记录 + show_warning（联系人结果不受影响，避免通话记录问题毁掉整次恢复）；
- 失败回滚：``delete_where(raw_contacts/call_log/groups, "_id>锚点")``；
  replace 模式在清空后把锚点重置为 0（原数据已清除，回滚 = 清掉本次插入）。
"""

from __future__ import annotations

import base64
import datetime as _dt
import json
import logging
import re
import sqlite3
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from . import adb, content, ui

logger = logging.getLogger("android_backup.contacts")

ITEM = {
    "id": "contacts",
    "label": "联系人（含群组/头像/通话记录等）",
    "files": ["contacts/manifest.json", "contacts/contacts.vcf",
              "contacts/calllog.jsonl"],
}

PKG = "com.android.providers.contacts"
PKG_ROOT = f"/data/data/{PKG}"
SUB_DIR = "databases"
TAR_NAME = "contacts_databases.tar"

# -------------------------- Provider URI --------------------------
CONTACTS_URI = "content://com.android.contacts"
CONTACTS_MAIN_URI = f"{CONTACTS_URI}/contacts"      # 主表（读预检用）
RAW_CONTACTS_URI = f"{CONTACTS_URI}/raw_contacts"
DATA_URI = f"{CONTACTS_URI}/data"
GROUPS_URI = f"{CONTACTS_URI}/groups"
CALLLOG_URI = "content://call_log/calls"

VCARD_NAME = "contacts.vcf"
CALLLOG_NAME = "calllog.jsonl"
FORMAT_VERSION = 1

# -------------------------- mimetype 常量 --------------------------
MIME_NAME = "vnd.android.cursor.item/name"
MIME_PHONE = "vnd.android.cursor.item/phone_v2"
MIME_EMAIL = "vnd.android.cursor.item/email_v2"
MIME_NOTE = "vnd.android.cursor.item/note"
MIME_ORG = "vnd.android.cursor.item/organization"
MIME_PHOTO = "vnd.android.cursor.item/photo"
MIME_GROUP_MEMBERSHIP = "vnd.android.cursor.item/group_membership"

# -------------------------- 通话记录列探测候选 --------------------------
# 备份时逐列 query_col，**保留有结果的列**，实际导出列写进 manifest.calllog_columns。
CALLLOG_CANDIDATE_COLUMNS = [
    "_id", "number", "date", "duration", "type", "name", "geocoded_latitude",
    "geocoded_longitude", "location_type", "subscription_id", "new", "features",
    "countryiso", "simid", "subscription_component_name",
]
_CALLLOG_INT_COLUMNS = {
    "_id", "date", "duration", "type", "new", "features", "location_type",
    "subscription_id",
}
_CALLLOG_FLOAT_COLUMNS = {"geocoded_latitude", "geocoded_longitude"}

# -------------------------- 联系人类型映射 --------------------------
_X_TYPE_PREFIX = "X-ANDROID-"


def _x_type(code: int) -> List[str]:
    """无对应 vCard 预定义 token 的 Android 类型 → X-ANDROID-<n>（保证往返）。"""
    return [f"{_X_TYPE_PREFIX}{code}"]


# Android CommonDataKinds.Phone.TYPE_* → vCard TEL token（可多个）。
# 仅当反向映射无歧义时才用预定义 token，否则用 X-ANDROID-<n> 精确保留。
_PHONE_TYPE_TOKENS: Dict[int, List[str]] = {
    1: ["HOME"], 2: ["CELL"], 3: ["WORK"], 4: ["WORK", "FAX"],
    5: ["HOME", "FAX"], 6: ["PAGER"], 7: ["OTHER"],
    8: _x_type(8), 9: _x_type(9), 10: _x_type(10),          # CALLBACK/CAR/COMPANY_MAIN
    11: ["ISDN"], 12: ["MAIN"], 13: ["OTHER", "FAX"],
    14: _x_type(14), 15: _x_type(15),                        # RADIO/TELEX
    16: ["TEXTPHONE"],                                       # TTY
    17: ["WORK", "CELL"],                                    # WORK_MOBILE
    18: _x_type(18), 19: _x_type(19), 20: _x_type(20),       # WORK_PAGER/ASSISTANT/MMS
}
# Android CommonDataKinds.Email.TYPE_* → vCard EMAIL token。
_EMAIL_TYPE_TOKENS: Dict[int, List[str]] = {
    1: ["HOME"], 2: ["WORK"], 3: ["OTHER"], 4: ["CELL"],
}

# 无 TYPE 时的导入默认值（data2 NOT NULL，不能缺省）。
_DEFAULT_PHONE_TYPE = 2   # MOBILE
_DEFAULT_EMAIL_TYPE = 3   # OTHER


# -------------------------- 辅助函数（legacy 与 provider 共用） --------------------------

def _human_size(n: int) -> str:
    step = 1024
    for unit in ("B", "KB", "MB", "GB"):
        if n < step:
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= step
    return f"{n:.1f} TB"


def _ensure_root() -> None:
    """若当前 adb 无 root 权限，抛异常（仅 legacy tar 路径使用）。"""
    if not adb.has_root_access():
        raise RuntimeError(
            "联系人数据库（tar）备份需要 root 权限：当前 adb shell 非 root，"
            f"无法访问 {PKG_ROOT}/databases。请先对设备 root 后重试。"
        )


def _package_exists(pkg: str) -> bool:
    """检查设备上是否存在该包（pm path）。"""
    proc = adb.run_adb(["shell", f"pm path {pkg} 2>/dev/null"], check=False)
    return proc.returncode == 0 and "package:" in proc.stdout


def _get_device_info() -> Dict[str, str]:
    """读 getprop 返回 {release, sdk, fingerprint, brand, model}。"""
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
                    tmp_remote_tar: str) -> Optional[int]:
    """在远端把 <pkg_root>/<sub_dir> tar 打包到 tmp_remote_tar。

    返回 tar 的字节数；目录不存在返回 None，打包失败则抛异常。
    """
    target = f"{pkg_root}/{sub_dir}"
    if not _remote_exists(target):
        return None
    # 解析真实路径（防御 symlink）
    real_proc = adb.run_adb(
        ["shell", f"readlink -f {target}"], check=False
    )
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
    """把本地 tar 推到 tmp_remote，解覆盖 pkg_root/sub_dir（legacy 恢复用）。"""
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
    """权限修复或验证失败时，恢复刚才移走的原目录。"""
    target = f"{pkg_root}/{sub_dir}"
    adb.shell(f"rm -rf '{target}'", check=False)
    if backup_dir:
        adb.shell(f"mv '{backup_dir}' '{target}'", check=True)


def _discard_remote_backup(backup_dir: Optional[str]) -> None:
    if backup_dir:
        adb.shell(f"rm -rf '{backup_dir}'", check=False)


def _validate_restore_tar(local_tar: Path, expected_root: str) -> None:
    """拒绝越界路径和链接，避免损坏/被篡改的 tar 写出数据目录。"""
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


def _fix_owner_selinux(pkg_root: str, sub_dir: str) -> Tuple[str, str]:
    """chown + chmod + 双跑 restorecon。返回 (owner_uid, 最后 ls -ldZ 输出)。"""
    stat = adb.run_adb(
        ["shell", f"stat -c '%u:%g' '{pkg_root}'"], check=False
    )
    if stat.returncode != 0 or not stat.stdout.strip():
        raise RuntimeError(
            f"无法读取 {pkg_root} 的 owner uid/gid（stat 失败）"
        )
    ug = stat.stdout.strip()
    target = f"{pkg_root}/{sub_dir}"
    # 顶层目录权限 0771，文件 0660
    adb.shell(f"chmod 0771 '{target}'", check=False)
    adb.shell(f"find '{target}' -type d -exec chmod 0771 {{}} +", check=False)
    adb.shell(f"find '{target}' -type f -exec chmod 0660 {{}} +", check=False)
    # 用 find -exec chown，避免 toybox chown -R 在特殊文件上中断
    adb.shell(f"find '{target}' -exec chown {ug} {{}} +", check=False)
    # 双跑 restorecon
    adb.shell(f"restorecon -RF '{target}'", check=False)
    adb.shell(f"restorecon -RF '{target}'", check=False)
    z_proc = adb.run_adb(
        ["shell", f"ls -ldZ '{target}'"], check=False
    )
    z_info = z_proc.stdout.strip() if z_proc.returncode == 0 else ""
    logger.info("修复后 %s: owner=%s  context=%s", target, ug, z_info)
    return ug, z_info


def _stop_provider() -> None:
    """force-stop 联系人 Provider 与联系人 App（shell 即可执行，无需 root）。"""
    for extra in ("com.android.contacts",
                  "com.google.android.contacts"):
        adb.shell(f"am force-stop {extra}", check=False)
    adb.shell(f"am force-stop {PKG}", check=True)


def _read_schema_versions(local_tar: Path) -> Dict[str, int]:
    """从本地 tar 包中提取 *.db 文件，每个读 PRAGMA user_version 返回 dict。"""
    schemas: Dict[str, int] = {}
    try:
        with tarfile.open(local_tar, "r") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                name = Path(member.name).name
                if not name.endswith(".db"):
                    continue
                data = tf.extractfile(member)
                if data is None:
                    continue
                buf = data.read()
                try:
                    con = sqlite3.connect(f"file:memdb1?mode=memory&cache=shared",
                                          uri=True)
                    try:
                        con.execute("ATTACH DATABASE ':memory:' AS attached")
                        # 直接把 buf 写到临时文件更稳妥
                        import tempfile
                        import os
                        with tempfile.NamedTemporaryFile(delete=False,
                                                         suffix=".db") as tmp:
                            tmp.write(buf)
                            tmp_path = tmp.name
                        try:
                            with sqlite3.connect(tmp_path) as c:
                                cur = c.execute("PRAGMA user_version")
                                ver = cur.fetchone()
                                schemas[name] = int(ver[0]) if ver else 0
                        finally:
                            try:
                                os.unlink(tmp_path)
                            except OSError:
                                pass
                    finally:
                        con.close()
                except sqlite3.Error as exc:
                    logger.warning("读取 sqlite schema 失败 %s: %s", name, exc)
                    schemas[name] = -1
    except (tarfile.TarError, OSError) as exc:
        logger.warning("打开 tar 读 schema 失败: %s", exc)
    return schemas


# ========================== vCard 4.0 纯函数 ==========================
#
# 约定（组装与解析必须对称）：
#   - card["fn"]、card["n"]、card["categories"] 是**逻辑文本**（未转义）；
#   - card["props"] 里每项 (NAME, params, value) 的 value 是 **vCard 转义原文**
#     （RAW），与文件中冒号后的字节一致——这样 ORG:comp;dept 的分量边界不会
#     被逻辑文本里的分号破坏；消费方按需 _vcard_unescape / _split_unescaped。

def _vcard_escape(text: Any) -> str:
    """逻辑文本 → vCard TEXT 转义（反斜杠/换行/分号/逗号）。"""
    s = "" if text is None else str(text)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("\\", "\\\\").replace("\n", "\\n")
    s = s.replace(";", "\\;").replace(",", "\\,")
    return s


def _vcard_unescape(text: str) -> str:
    """vCard 转义 → 逻辑文本。"""
    out: List[str] = []
    i, n = 0, len(text or "")
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt in ("n", "N"):
                out.append("\n")
            elif nxt in ("\\", ";", ","):
                out.append(nxt)
            else:
                out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_unescaped(text: str, sep: str) -> List[str]:
    """按未转义的分隔符切分（保留各段的转义原文）。"""
    parts: List[str] = []
    buf: List[str] = []
    i, n = 0, len(text or "")
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            buf.append(text[i:i + 2])
            i += 2
            continue
        if ch == sep:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _fold_line(line: str, limit: int = 75) -> str:
    """vCard 折行：每行 ≤75 八位字节，续行以空格开头（RFC 6350 §3.2）。

    在 UTF-8 字节边界上回退，绝不把多字节字符截断。
    """
    data = line.encode("utf-8")
    if len(data) <= limit:
        return line
    chunks: List[str] = []
    first = True
    while data:
        budget = limit if first else limit - 1   # 续行的空格计入 75 字节
        if len(data) <= budget:
            chunks.append(data.decode("utf-8"))
            break
        cut = budget
        while cut > 0 and (data[cut] & 0xC0) == 0x80:
            cut -= 1
        if cut <= 0:
            cut = budget                          # 极端兜底（limit≥4 时不会触发）
        chunks.append(data[:cut].decode("utf-8"))
        data = data[cut:]
        first = False
    return "\r\n ".join(chunks)


def _prop_line(name: str, params: Optional[Mapping[str, str]], value: str) -> str:
    """拼 `NAME;PARAM=VAL:value`（params 值为空则省略该参数）。"""
    bits = [name]
    for key, val in (params or {}).items():
        if val:
            bits.append(f"{key}={val}")
    return ";".join(bits) + ":" + value


def _build_vcard(fn: str, n_parts: Optional[Sequence[str]],
                 props: Sequence[Tuple[str, Mapping[str, str], str]],
                 photo: Optional[bytes] = None,
                 categories: Sequence[str] = (),
                 kind: str = "individual") -> str:
    """组装一张 vCard 4.0 名片（CRLF 行尾、75 字节折行）。

    fn / n_parts / categories 为逻辑文本（内部转义）；props 的 value 为转义原文。
    """
    lines: List[str] = ["BEGIN:VCARD", "VERSION:4.0", "FN:" + _vcard_escape(fn or "")]
    if n_parts:
        parts = list(n_parts) + [""] * (5 - len(n_parts))
        lines.append("N:" + ";".join(_vcard_escape(p) for p in parts[:5]))
    if kind and kind != "individual":
        lines.append("KIND:" + kind)
    for name, params, value in props or ():
        lines.append(_prop_line(name, params, value))
    if photo:
        b64 = base64.b64encode(photo).decode("ascii")
        lines.append("PHOTO;ENCODING=b;VALUE=BINARY:" + b64)
    if categories:
        lines.append("CATEGORIES:" + ",".join(
            _vcard_escape(str(c)) for c in categories if str(c).strip()))
    lines.append("END:VCARD")
    return "".join(_fold_line(ln) + "\r\n" for ln in lines)


def _parse_prop_line(line: str) -> Optional[Tuple[str, Dict[str, str], str]]:
    """解析一条属性行 → (NAME大写, {PARAM: 值}, value转义原文)。"""
    in_quote = False
    colon = -1
    for i, ch in enumerate(line):
        if ch == '"':
            in_quote = not in_quote
        elif ch == ":" and not in_quote:
            colon = i
            break
    if colon < 0:
        return None
    head, value = line[:colon], line[colon + 1:]
    if not head:
        return None
    bits = head.split(";")
    name = bits[0]
    if "." in name:                      # 去掉 group 前缀（item1.TEL）
        name = name.split(".", 1)[1]
    name = name.upper()
    params: Dict[str, str] = {}
    for bit in bits[1:]:
        if "=" in bit:
            key, val = bit.split("=", 1)
            key, val = key.upper(), val.strip().strip('"')
        else:
            key, val = bit.upper(), ""
        if params.get(key) and val:
            params[key] = params[key] + "," + val
        else:
            params[key] = val
    return name, params, value


def _first_tel(card: Mapping[str, Any]) -> str:
    for name, _params, value in card.get("props") or ():
        if name == "TEL" and str(value).strip():
            return _vcard_unescape(str(value))
    return ""


def _parse_vcard(text: str) -> List[Dict[str, Any]]:
    """解析 vCard 文本 → 名片 dict 列表。

    每张名片：{"fn": str, "n": [5 段] | None, "props": [(NAME, params, RAW值)],
              "photo": bytes | None, "categories": [组名], "kind": str}
    折行先展开（CRLF/CR/LF + 空格/制表），再逐行解析；宽容处理缺 FN、
    缺 END 的名片。
    """
    flat = re.sub(r"\r?\n[ \t]", "", text or "")
    cards: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None

    def _finish(card: Optional[Dict[str, Any]]) -> None:
        if card is None:
            return
        if not card["fn"]:
            composed = " ".join(p for p in (card["n"] or []) if p).strip()
            card["fn"] = composed or _first_tel(card)
        cards.append(card)

    for line in re.split(r"\r\n|\n|\r", flat):
        if not line.strip():
            continue
        upper = line.upper()
        if upper.startswith("BEGIN:VCARD"):
            _finish(cur)
            cur = {"fn": "", "n": None, "props": [], "photo": None,
                   "categories": [], "kind": "individual"}
            continue
        if upper.startswith("END:VCARD"):
            _finish(cur)
            cur = None
            continue
        if cur is None:
            continue
        parsed = _parse_prop_line(line)
        if parsed is None:
            logger.debug("跳过无法解析的 vCard 行: %.80s", line)
            continue
        name, params, value = parsed
        if name == "PHOTO":
            enc = (params.get("ENCODING") or "").upper()
            if enc in ("B", "BASE64"):
                try:
                    cur["photo"] = base64.b64decode(re.sub(r"\s+", "", value))
                except (ValueError, TypeError) as exc:
                    logger.warning("PHOTO base64 解码失败: %s", exc)
            continue
        if name == "KIND":
            cur["kind"] = ("group"
                           if value.strip().lower() == "group"
                           else "individual")
            continue
        if name == "FN":
            cur["fn"] = _vcard_unescape(value)
            continue
        if name == "N":
            parts = _split_unescaped(value, ";")
            cur["n"] = ([_vcard_unescape(p) for p in parts] + [""] * 5)[:5]
            continue
        if name == "CATEGORIES":
            names = [_vcard_unescape(p).strip()
                     for p in _split_unescaped(value, ",")]
            cur["categories"] = [n for n in names if n]
            continue
        cur["props"].append((name, params, value))
    _finish(cur)
    return cards


# -------------------------- 类型映射（data2 ↔ vCard TYPE） --------------------------

def _as_int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _phone_type_tokens(data2: Any) -> List[str]:
    """phone data2 → vCard TEL TYPE token 列表（未知取值保留为 X-ANDROID-<n>）。"""
    code = _as_int(data2)
    if code is None or code < 0:
        return []
    return list(_PHONE_TYPE_TOKENS.get(code, [f"{_X_TYPE_PREFIX}{code}"]))


def _email_type_tokens(data2: Any) -> List[str]:
    """email data2 → vCard EMAIL TYPE token 列表。"""
    code = _as_int(data2)
    if code is None or code < 0:
        return []
    return list(_EMAIL_TYPE_TOKENS.get(code, [f"{_X_TYPE_PREFIX}{code}"]))


def _x_type_code(tokens: Sequence[str]) -> Optional[int]:
    for tok in tokens:
        if tok.startswith(_X_TYPE_PREFIX):
            try:
                return int(tok[len(_X_TYPE_PREFIX):])
            except ValueError:
                continue
    return None


def _phone_type_from_tokens(tokens: Sequence[str]) -> int:
    """vCard TEL TYPE token → phone data2（无 TYPE 时默认 MOBILE）。"""
    code = _x_type_code(tokens)
    if code is not None:
        return code
    t = {str(x).upper() for x in tokens if x}
    if "FAX" in t:
        if "HOME" in t:
            return 5
        if "OTHER" in t:
            return 13
        return 4
    if "WORK" in t and ("CELL" in t or "MOBILE" in t):
        return 17                                  # WORK_MOBILE 往返
    if "CELL" in t or "MOBILE" in t:
        return 2
    if "PAGER" in t:
        return 6
    if "MAIN" in t:
        return 12
    if "ISDN" in t:
        return 11
    if "TEXTPHONE" in t:
        return 16
    if "CAR" in t:
        return 9                                   # TYPE_CAR（外来名片兼容）
    if "WORK" in t:
        return 3
    if "HOME" in t:
        return 1
    if "OTHER" in t:
        return 7
    return _DEFAULT_PHONE_TYPE


def _email_type_from_tokens(tokens: Sequence[str]) -> int:
    """vCard EMAIL TYPE token → email data2（无 TYPE 时默认 OTHER）。"""
    code = _x_type_code(tokens)
    if code is not None:
        return code
    t = {str(x).upper() for x in tokens if x}
    if "CELL" in t or "MOBILE" in t:
        return 4
    if "WORK" in t:
        return 2
    if "HOME" in t:
        return 1
    return _DEFAULT_EMAIL_TYPE


def _param_tokens(params: Optional[Mapping[str, str]]) -> List[str]:
    raw = (params or {}).get("TYPE", "") or ""
    return [t.strip().upper() for t in raw.split(",") if t.strip()]


# -------------------------- 指纹（merge 去重） --------------------------

def _normalize_digits(text: Any) -> str:
    """号码归一化：只保留数字（+、空格、-、括号等全部丢弃）。"""
    return re.sub(r"\D", "", str(text or ""))


def _contact_fingerprint(name: str,
                         phones: Sequence[str]) -> Tuple[str, Tuple[str, ...]]:
    """联系人去重指纹：display_name（折叠空白）+ 排序后的电话号码数字串集合。"""
    name_key = " ".join(str(name or "").split())
    digits = sorted(d for d in (_normalize_digits(p) for p in phones) if d)
    return name_key, tuple(digits)


def _card_fingerprint(card: Mapping[str, Any]) -> Tuple[str, Tuple[str, ...]]:
    """名片（解析或组装得到的 card dict）→ 联系人指纹。"""
    phones = [_vcard_unescape(str(v))
              for n, _p, v in card.get("props") or () if n == "TEL"]
    return _contact_fingerprint(str(card.get("fn") or ""), phones)


def _calllog_fingerprint(row: Mapping[str, Any]) -> Tuple[str, str, str]:
    """通话记录去重指纹：number(数字串) + date + duration。"""
    return (_normalize_digits(row.get("number")),
            str(row.get("date") if row.get("date") is not None else ""),
            str(row.get("duration") if row.get("duration") is not None else ""))


# -------------------------- Provider 读取 → card --------------------------

def _provider_rows_to_card(raw_id: int, display_name: str,
                           rows: Sequence[Mapping[str, Any]],
                           group_titles: Mapping[int, str]
                           ) -> Dict[str, Any]:
    """把某个 raw_contact 的 data 行组装成 card dict（与 _parse_vcard 同构）。

    props 的 value 为转义原文；fn / n / categories 为逻辑文本。
    """
    n_parts: Optional[List[str]] = None
    props: List[Tuple[str, Dict[str, str], str]] = []
    photo: Optional[bytes] = None
    categories: List[str] = []
    phones: List[str] = []
    emails: List[str] = []
    org_comp = org_dept = org_title = ""

    for row in rows:
        mime = str(row.get("mimetype") or "")
        if mime == MIME_NAME:
            # data1..data5 = prefix, middle, given, family, suffix
            prefix = str(row.get("data1") or "")
            middle = str(row.get("data2") or "")
            given = str(row.get("data3") or "")
            family = str(row.get("data4") or "")
            suffix = str(row.get("data5") or "")
            if any((family, given, middle, prefix, suffix)):
                # vCard N = FAMILY;GIVEN;MIDDLE;PREFIX;SUFFIX
                n_parts = [family, given, middle, prefix, suffix]
        elif mime == MIME_PHONE:
            num = str(row.get("data1") or "").strip()
            if num:
                tokens = _phone_type_tokens(row.get("data2"))
                props.append(("TEL", {"TYPE": ",".join(tokens)},
                              _vcard_escape(num)))
                phones.append(num)
        elif mime == MIME_EMAIL:
            addr = str(row.get("data1") or "").strip()
            if addr:
                tokens = _email_type_tokens(row.get("data2"))
                props.append(("EMAIL", {"TYPE": ",".join(tokens)},
                              _vcard_escape(addr)))
                emails.append(addr)
        elif mime == MIME_NOTE:
            note = str(row.get("data1") or "")
            if note:
                props.append(("NOTE", {}, _vcard_escape(note)))
        elif mime == MIME_ORG:
            org_comp = org_comp or str(row.get("data1") or "")
            org_dept = org_dept or str(row.get("data2") or "")
            org_title = org_title or str(row.get("data3") or "")
        elif mime == MIME_PHOTO:
            row_id = row.get("_row_id")
            try:
                blob = content.read_blob(f"{DATA_URI}/{row_id}")
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取头像失败 data_row=%s: %s", row_id, exc)
                blob = b""
            if blob:
                photo = blob
        elif mime == MIME_GROUP_MEMBERSHIP:
            gid = _as_int(row.get("data1"))
            title = group_titles.get(gid) if gid is not None else None
            if title and title not in categories:
                categories.append(title)
        else:
            logger.debug("联系人 %s: 忽略未映射的 mimetype %s", raw_id, mime)

    if org_comp or org_dept:
        # 每个分量各自转义后用未转义分号连接（ORG:company;department）
        props.append(("ORG", {},
                      _vcard_escape(org_comp) + ";" + _vcard_escape(org_dept)))
    if org_title:
        props.append(("TITLE", {}, _vcard_escape(org_title)))

    fn = str(display_name or "").strip()
    if not fn:
        composed = " ".join(p for p in (n_parts or []) if p).strip()
        fn = composed or (phones[0] if phones else "") or (
            emails[0] if emails else "") or "未命名联系人"
    if n_parts is None:
        # display_name → N：无结构化姓名行时整体放入 GIVEN 位
        n_parts = ["", fn, "", "", ""]
    return {"fn": fn, "n": n_parts, "props": props, "photo": photo,
            "categories": categories, "kind": "individual"}


# -------------------------- card → Provider data 行 --------------------------

def _card_to_data_rows(card: Mapping[str, Any]
                       ) -> Tuple[List[Dict[str, Any]], Optional[bytes], List[str]]:
    """名片 → contacts data 行（不含 raw_contact_id）。

    返回 (rows, photo_bytes, categories)。props 的 value 为转义原文，
    写入 data 列前做反转义。
    """
    rows: List[Dict[str, Any]] = []
    photo = card.get("photo")
    categories = [str(c).strip()
                  for c in (card.get("categories") or []) if str(c).strip()]
    fn = str(card.get("fn") or "").strip()

    name_row: Dict[str, Any] = {}
    n = card.get("n")
    if n:
        parts = (list(n) + [""] * 5)[:5]
        family, given, middle, prefix, suffix = parts
        for key, val in (("data1", prefix), ("data2", middle),
                         ("data3", given), ("data4", family),
                         ("data5", suffix)):
            if val:
                name_row[key] = val
    if not name_row and fn:
        name_row["data3"] = fn
    if name_row:
        rows.append({"mimetype": MIME_NAME, **name_row})

    org_row: Dict[str, Any] = {}
    for name, params, value in card.get("props") or ():
        if name == "TEL":
            num = _vcard_unescape(str(value)).strip()
            if num:
                rows.append({"mimetype": MIME_PHONE, "data1": num,
                             "data2": _phone_type_from_tokens(
                                 _param_tokens(params))})
        elif name == "EMAIL":
            addr = _vcard_unescape(str(value)).strip()
            if addr:
                rows.append({"mimetype": MIME_EMAIL, "data1": addr,
                             "data2": _email_type_from_tokens(
                                 _param_tokens(params))})
        elif name == "NOTE":
            note = _vcard_unescape(str(value))
            if note:
                rows.append({"mimetype": MIME_NOTE, "data1": note})
        elif name == "ORG":
            parts = _split_unescaped(str(value), ";")
            comp = _vcard_unescape(parts[0]) if parts else ""
            dept = _vcard_unescape(parts[1]) if len(parts) > 1 else ""
            if comp:
                org_row["data1"] = comp
            if dept:
                org_row["data2"] = dept
        elif name == "TITLE":
            title = _vcard_unescape(str(value))
            if title:
                org_row["data3"] = title
        elif name in ("VERSION", "PHOTO", "CATEGORIES", "KIND"):
            continue
        else:
            logger.debug("vCard 字段 %s 未映射到 data 行，已忽略", name)
    if org_row:
        rows.append({"mimetype": MIME_ORG, **org_row})
    return rows, photo, categories


# ========================== 备份（Provider 通道） ==========================

def _probe_columns(uri: str, candidates: Sequence[str]
                   ) -> Dict[str, Dict[int, str]]:
    """逐列探测：保留**有结果**（非空 dict）的列 → {col: {row_id: 值}}。

    列不存在时 query_col 返回 {}（不抛错），据此区分；表为空时全部列都为空，
    结果同样为空（此时也确实无行可导出）。
    """
    found: Dict[str, Dict[int, str]] = {}
    for col in candidates:
        try:
            data = content.query_col(uri, col, check=False)
        except Exception as exc:  # noqa: BLE001
            logger.debug("探测列 %s@%s 失败: %s", col, uri, exc)
            data = {}
        if data:
            found[col] = data
    return found


def _coerce_calllog_value(col: str, value: Any) -> Any:
    """通话记录值按列类型转换（JSON 里存 int/float，其余保持字符串）。"""
    if not isinstance(value, str):
        return value
    if value == "":
        return value
    if col in _CALLLOG_INT_COLUMNS:
        try:
            return int(value)
        except ValueError:
            return value
    if col in _CALLLOG_FLOAT_COLUMNS:
        try:
            return float(value)
        except ValueError:
            return value
    return value


def _export_calllog() -> Tuple[List[str], List[Dict[str, Any]]]:
    """读 content://call_log/calls：探测实际存在的列 → 导出 JSON 行。

    返回 (columns, rows)；表为空或不可读时返回 ([], [])。
    """
    probed = _probe_columns(CALLLOG_URI, CALLLOG_CANDIDATE_COLUMNS)
    columns = [c for c in CALLLOG_CANDIDATE_COLUMNS if c in probed]
    if not columns:
        logger.info("通话记录为空或不可读，导出 0 行")
        return [], []
    ids: Set[int] = set()
    for col in columns:
        ids.update(probed[col])
    rows: List[Dict[str, Any]] = []
    for rid in sorted(ids):
        row: Dict[str, Any] = {}
        for col in columns:
            row[col] = _coerce_calllog_value(col, probed[col].get(rid, ""))
        rows.append(row)
    return columns, rows


def _export_vcards() -> Tuple[str, Dict[str, Any]]:
    """读 Provider 组装全部联系人名片（纯读，无副作用）。

    返回 (vcf_text, stats)，stats 键：
    contacts / groups / group_titles / photos_exported / photos_skipped。
    """
    # --- 群组（非删除；组名去重） ---
    g_ids = content.query_ids(GROUPS_URI)
    g_title = content.query_col(GROUPS_URI, "title")
    g_deleted = content.query_col(GROUPS_URI, "deleted")
    gid_to_title: Dict[int, str] = {}
    group_titles: List[str] = []
    seen_titles: Set[str] = set()
    for gid in g_ids:
        if g_deleted.get(gid, "0") == "1":
            continue
        title = (g_title.get(gid, "") or "").strip()
        if not title or title in seen_titles:
            continue
        seen_titles.add(title)
        gid_to_title[gid] = title
        group_titles.append(title)

    # --- raw_contacts（过滤已删除） ---
    rc_ids = content.query_ids(RAW_CONTACTS_URI)
    rc_name = content.query_col(RAW_CONTACTS_URI, "display_name")
    rc_deleted = content.query_col(RAW_CONTACTS_URI, "deleted")
    kept = [rid for rid in rc_ids if rc_deleted.get(rid, "0") != "1"]

    # --- data 表：mimetype + raw_contact_id + data1..data15（按 _id 对齐） ---
    d_ids = content.query_ids(DATA_URI)
    d_mime = content.query_col(DATA_URI, "mimetype")
    d_raw = content.query_col(DATA_URI, "raw_contact_id")
    d_cols = {f"data{i}": content.query_col(DATA_URI, f"data{i}")
              for i in range(1, 16)}
    per_raw: Dict[int, List[Dict[str, Any]]] = {rid: [] for rid in kept}
    for did in d_ids:
        rid = _as_int(d_raw.get(did, ""))
        if rid is None:
            continue
        bucket = per_raw.get(rid)
        if bucket is None:
            continue                       # 属于已删除 raw_contact 或外部行
        mime = d_mime.get(did, "")
        if not mime:
            continue
        row: Dict[str, Any] = {"_row_id": did, "mimetype": mime}
        for col, vals in d_cols.items():
            val = vals.get(did, "")
            if val not in ("", None):
                row[col] = val
        bucket.append(row)

    stats: Dict[str, Any] = {
        "contacts": 0, "groups": len(group_titles),
        "group_titles": group_titles, "photos_exported": 0,
        "photos_skipped": 0,
    }
    parts: List[str] = []
    for rid in sorted(kept):
        rows = per_raw.get(rid, [])
        card = _provider_rows_to_card(rid, rc_name.get(rid, ""), rows,
                                      gid_to_title)
        if any(r.get("mimetype") == MIME_PHOTO for r in rows):
            if card.get("photo"):
                stats["photos_exported"] += 1
            else:
                stats["photos_skipped"] += 1
        parts.append(_build_vcard(card["fn"], card["n"], card["props"],
                                  card["photo"], card["categories"],
                                  card.get("kind", "individual")))
        stats["contacts"] += 1
        if stats["contacts"] % 100 == 0:
            logger.info("已组装 %d 个联系人名片", stats["contacts"])
    return "".join(parts), stats


def _write_text(path: Path, text: str) -> None:
    """按原样写文本（newline=""，保证 vCard 的 CRLF 不被翻译）。"""
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def backup(dest_dir: Path) -> None:
    """Provider 通道备份：写出 contacts/{manifest.json, contacts.vcf, calllog.jsonl}。

    只走 Provider 语义读取（无需 root、不产 tar）；旧 root tar 备份逻辑保留在
    ``_legacy_backup``（新备份不再调用）。
    """
    contacts_root = dest_dir / "contacts"
    contacts_root.mkdir(parents=True, exist_ok=True)

    # 阶段 1：读预检
    ui.progress_start("联系人/通话记录读预检")
    try:
        content.preflight_read(CONTACTS_MAIN_URI, CALLLOG_URI)
    except Exception as exc:  # noqa: BLE001
        ui.progress_done("联系人/通话记录读预检", False, str(exc))
        ui.show_error(
            f"Provider 读预检失败，无法备份联系人/通话记录：{exc}。"
            f"请确认设备已连接、shell 具备 READ_CONTACTS/READ_CALL_LOG 权限。"
        )
        raise
    ui.progress_done("联系人/通话记录读预检", True, "contacts / call_log 可读")

    # 阶段 2：Provider 包检查（仅提示，不中断）
    ui.progress_start("检查联系人 Provider 包")
    if _package_exists(PKG):
        ui.progress_done("检查联系人 Provider 包", True, f"已找到 {PKG}")
    else:
        ui.progress_done(
            "检查联系人 Provider 包", False,
            f"设备上未找到 {PKG}（厂商可能使用自定义包），"
            f"备份内容可能为空或不完整")

    # 阶段 3：设备信息
    ui.progress_start("读取设备版本信息")
    info = _get_device_info()
    ui.progress_done("读取设备版本信息", True,
                     f"Android {info['release']} / SDK {info['sdk']} / "
                     f"{info['brand']} {info['model']}")

    # 阶段 4：force-stop 保证各列快照一致
    ui.progress_start("停止联系人 Provider（创建一致性快照）")
    _stop_provider()
    time.sleep(0.8)
    ui.progress_done("停止联系人 Provider（创建一致性快照）", True)

    # 阶段 5：联系人 → vCard 4.0
    ui.progress_start("读取联系人并组装 vCard 4.0")
    vcf_text, stats = _export_vcards()
    _write_text(contacts_root / VCARD_NAME, vcf_text)
    ui.progress_done(
        "读取联系人并组装 vCard 4.0", True,
        f"{stats['contacts']} 个联系人, {stats['groups']} 个群组, "
        f"头像 {stats['photos_exported']} 成功 / {stats['photos_skipped']} 跳过")
    if stats["photos_skipped"]:
        ui.show_warning(
            f"{stats['photos_skipped']} 个头像读取失败（content read 不可用或"
            f"返回空），已跳过；姓名/号码/邮箱等其余字段不受影响。")

    # 阶段 6：通话记录 → calllog.jsonl
    ui.progress_start("读取通话记录")
    calllog_columns, calllog_rows = _export_calllog()
    _write_text(contacts_root / CALLLOG_NAME,
                "".join(json.dumps(r, ensure_ascii=False) + "\n"
                        for r in calllog_rows))
    ui.progress_done("读取通话记录", True,
                     f"{len(calllog_rows)} 行 / {len(calllog_columns)} 列")

    # 阶段 7：写 manifest
    ui.progress_start("写 contacts/manifest.json")
    manifest = {
        "format_version": FORMAT_VERSION,
        "channel": "provider",
        "created_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "source_device": info,
        "counts": {"contacts": stats["contacts"], "groups": stats["groups"],
                   "calllog": len(calllog_rows)},
        "files": ["manifest.json", VCARD_NAME, CALLLOG_NAME],
        "calllog_columns": calllog_columns,
        # 群组注册表：恢复时据此「同名复用 / 缺失新建」（含无成员的空群组）
        "groups": stats["group_titles"],
        "photos_exported": stats["photos_exported"],
        "photos_skipped": stats["photos_skipped"],
    }
    (contacts_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    ui.progress_done(
        "写 contacts/manifest.json", True,
        f"contacts={stats['contacts']} groups={stats['groups']} "
        f"calllog={len(calllog_rows)} 列={len(calllog_columns)}")


# ========================== 恢复：分派入口 ==========================

def restore(src_dir: Path) -> None:
    """恢复入口：按 manifest.channel 分派到 Provider 路径或 legacy tar 路径。"""
    contacts_root = src_dir / "contacts"
    if not contacts_root.exists():
        raise FileNotFoundError(f"contacts 目录不存在: {contacts_root}")
    manifest_path = contacts_root / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"未找到 contacts/manifest.json: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"contacts/manifest.json 解析失败: {exc}") from exc

    if not isinstance(manifest, dict) or manifest.get("channel") != "provider":
        logger.info("contacts 备份为旧格式（channel=%r），走 root tar 恢复路径",
                    manifest.get("channel") if isinstance(manifest, dict) else None)
        return _legacy_restore(src_dir)
    return _provider_restore(contacts_root, manifest)


# ========================== 恢复（Provider 通道） ==========================

def _max_id(uri: str) -> int:
    """表当前最大 _id（表为空返回 0）。"""
    data = content.query_col(uri, "_id")
    try:
        return max(int(k) for k in data) if data else 0
    except (TypeError, ValueError):
        return 0


def _insert_and_new_id(uri: str, values: Mapping[str, Any]) -> int:
    """插入一行并取回新 _id（恢复期间无并发写，用 id 集合差分法）。"""
    before = set(content.query_ids(uri))
    content.insert(uri, dict(values))
    after = set(content.query_ids(uri))
    new = after - before
    if not new:
        raise RuntimeError(
            f"插入 {uri} 未产生新行（可能被 Provider 静默拒绝/权限不足）")
    return max(new)


def _insert_rows_chunked(uri: str, rows: Sequence[Mapping[str, Any]],
                         label: str, chunk: int = 20) -> int:
    """分块批量插入；失败块降级逐行定位（spec §7.2）。返回成功行数。"""
    if not rows:
        return 0
    total = len(rows)
    ok = 0
    failures = 0
    for start in range(0, total, chunk):
        part = [dict(r) for r in rows[start:start + chunk]]
        try:
            content.insert_batch(uri, part)
            ok += len(part)
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s 第 %d-%d 行批量插入失败，降级逐行: %s",
                           label, start + 1, start + len(part), exc)
        for row in part:
            try:
                content.insert(uri, row)
                ok += 1
            except Exception as row_exc:  # noqa: BLE001
                failures += 1
                logger.warning("%s 单行插入失败: %s | %.200s",
                               label, row_exc, row)
    if failures:
        logger.warning("%s: %d/%d 行插入失败", label, failures, total)
    return ok


def _column_exists(uri: str, col: str) -> bool:
    """探测目标端列是否存在（`--where _id=0` 空结果集，不扫全表）。

    无法从 query_col 区分「列不存在」与「表为空」，因此直接看命令输出：
    content 工具报 provider 错误（或非零退出）→ 列不存在。
    """
    args = ["--uri", uri, "--projection", f"_id:{col}", "--where", "_id=0"]
    cmd = " ".join(["content", "query",
                    *[content.sh_word(a) for a in args]])
    proc = adb.run_adb(["shell", cmd], check=False)
    out = f"{proc.stdout or ''}{proc.stderr or ''}"
    if proc.returncode != 0 or "rror" in out:
        return False
    return True


def _count_contacts() -> int:
    """目标端未删除的 raw_contacts 数。"""
    deleted = content.query_col(RAW_CONTACTS_URI, "deleted")
    ids = content.query_ids(RAW_CONTACTS_URI)
    return sum(1 for rid in ids if deleted.get(rid, "0") != "1")


def _existing_contact_fingerprints() -> Set[Tuple[str, Tuple[str, ...]]]:
    """读目标端现有联系人 → 指纹集合（merge 去重基线）。"""
    rc_ids = content.query_ids(RAW_CONTACTS_URI)
    rc_name = content.query_col(RAW_CONTACTS_URI, "display_name")
    rc_deleted = content.query_col(RAW_CONTACTS_URI, "deleted")
    d_mime = content.query_col(DATA_URI, "mimetype")
    d_raw = content.query_col(DATA_URI, "raw_contact_id")
    d_data1 = content.query_col(DATA_URI, "data1")
    phones: Dict[int, List[str]] = {}
    for did, mime in d_mime.items():
        if mime != MIME_PHONE:
            continue
        rid = _as_int(d_raw.get(did, ""))
        if rid is None:
            continue
        phones.setdefault(rid, []).append(d_data1.get(did, ""))
    fps: Set[Tuple[str, Tuple[str, ...]]] = set()
    for rid in rc_ids:
        if rc_deleted.get(rid, "0") == "1":
            continue
        fps.add(_contact_fingerprint(rc_name.get(rid, ""), phones.get(rid, [])))
    return fps


def _ensure_groups(titles: Sequence[str]
                   ) -> Tuple[Dict[str, int], int, int]:
    """按标题复用目标端已有群组，缺失的新建。

    返回 ({组名: group_id}, 新建数, 失败数)。失败仅计数（由调用方 warning）。
    """
    mapping: Dict[str, int] = {}
    id_to_title = content.query_col(GROUPS_URI, "title")
    for gid in content.query_ids(GROUPS_URI):
        title = (id_to_title.get(gid, "") or "").strip()
        if title and title not in mapping:
            mapping[title] = gid
    created = failed = 0
    for raw_title in titles:
        title = str(raw_title).strip()
        if not title or title in mapping:
            continue
        try:
            mapping[title] = _insert_and_new_id(
                GROUPS_URI,
                {"title": title, "account_name": None, "account_type": None})
            created += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            logger.warning("新建群组失败 %r: %s", title, exc)
    return mapping, created, failed


def _insert_photo(raw_contact_id: int, photo: bytes) -> bool:
    """插入 mimetype=photo 的 data 行并 content write 写回字节。

    失败 → 尽力删除空照片行并返回 False（调用方计数 + warning，不中断）。
    """
    row_id: Optional[int] = None
    try:
        row_id = _insert_and_new_id(
            DATA_URI, {"raw_contact_id": raw_contact_id,
                       "mimetype": MIME_PHOTO})
        content.write_blob(f"{DATA_URI}/{row_id}", photo)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("头像写回失败（raw_contact=%s）: %s", raw_contact_id, exc)
        if row_id is not None:
            try:
                content.delete_where(DATA_URI, f"_id={row_id}")
            except Exception:  # noqa: BLE001
                logger.debug("清理空照片行失败", exc_info=True)
        return False


def _import_persons(cards: Sequence[Mapping[str, Any]], mode: str,
                    existing_fps: Set[Tuple[str, Tuple[str, ...]]],
                    group_map: Mapping[str, int]) -> Dict[str, int]:
    """逐张名片插入 raw_contacts + data 行（含群组成员关系与头像）。"""
    stats = {"inserted": 0, "skipped": 0, "photo_ok": 0, "photo_fail": 0,
             "data_fail": 0, "member_missing": 0}
    total = len(cards)
    for idx, card in enumerate(cards, 1):
        if mode == "merge" and _card_fingerprint(card) in existing_fps:
            stats["skipped"] += 1
            continue
        raw_id = _insert_and_new_id(
            RAW_CONTACTS_URI, {"account_name": None, "account_type": None})
        rows, photo, categories = _card_to_data_rows(card)
        for title in categories:
            gid = group_map.get(title.strip())
            if gid is None:
                stats["member_missing"] += 1
                continue
            rows.append({"mimetype": MIME_GROUP_MEMBERSHIP,
                         "data1": int(gid)})
        if rows:
            ok = _insert_rows_chunked(
                DATA_URI,
                [{"raw_contact_id": raw_id, **r} for r in rows],
                f"联系人 data(raw_contact={raw_id})")
            stats["data_fail"] += len(rows) - ok
        if photo:
            if _insert_photo(raw_id, photo):
                stats["photo_ok"] += 1
            else:
                stats["photo_fail"] += 1
        stats["inserted"] += 1
        if idx % 50 == 0:
            logger.info("已导入 %d/%d 个联系人", idx, total)
    return stats


def _import_calllog(rows: Sequence[Mapping[str, Any]],
                    manifest: Mapping[str, Any], mode: str
                    ) -> Dict[str, Any]:
    """把 calllog.jsonl 的行按「manifest 列 ∩ 目标端列」导入。

    缺列跳过并计入 warnings；merge 模式按 (number,date,duration) 指纹去重。
    """
    stats: Dict[str, Any] = {"inserted": 0, "skipped": 0, "warnings": []}
    manifest_cols = [str(c) for c in (manifest.get("calllog_columns") or [])]
    if not manifest_cols:
        stats["warnings"].append(
            "备份 manifest 未记录通话记录列（calllog_columns 为空），"
            "跳过通话记录恢复")
        return stats
    target_cols = [c for c in manifest_cols if _column_exists(CALLLOG_URI, c)]
    missing = [c for c in manifest_cols if c not in target_cols]
    if missing:
        stats["warnings"].append(
            "目标端缺少以下通话记录列，已跳过: " + ", ".join(missing))
    cols = [c for c in target_cols if c != "_id"]
    if not cols:
        stats["warnings"].append(
            "目标端与备份没有任何可写通话记录列，跳过通话记录恢复")
        return stats

    # merge 去重：需要 number/date/duration 三列在两端都存在，否则不去重
    dedup_cols = {"number", "date", "duration"}
    existing: Set[Tuple[str, str, str]] = set()
    if mode == "merge":
        if dedup_cols.issubset(set(cols)) and dedup_cols.issubset(set(manifest_cols)):
            col_data = {c: content.query_col(CALLLOG_URI, c)
                        for c in dedup_cols}
            ids: Set[int] = set()
            for data in col_data.values():
                ids.update(data)
            for rid in ids:
                existing.add(_calllog_fingerprint(
                    {c: col_data[c].get(rid, "") for c in dedup_cols}))
        else:
            stats["warnings"].append(
                "缺少去重所需列（number/date/duration），本次不做合并去重")

    to_insert: List[Dict[str, Any]] = []
    for row in rows:
        if existing and _calllog_fingerprint(row) in existing:
            stats["skipped"] += 1
            continue
        values: Dict[str, Any] = {}
        for col in cols:
            val = row.get(col, "")
            if val == "" or val is None:
                continue
            values[col] = _coerce_calllog_value(col, val)
        if not values:
            stats["skipped"] += 1
            continue
        to_insert.append(values)
    stats["inserted"] = _insert_rows_chunked(CALLLOG_URI, to_insert,
                                             "通话记录")
    return stats


def _rollback_inserts(anchor_raw: int, anchor_call: int,
                      anchor_group: int) -> None:
    """按锚点回滚本次插入（raw_contacts 级联删除 data；群组仅本次新建的）。"""
    failures: List[str] = []
    for uri, anchor, name in ((RAW_CONTACTS_URI, anchor_raw, "联系人"),
                              (CALLLOG_URI, anchor_call, "通话记录"),
                              (GROUPS_URI, anchor_group, "群组")):
        try:
            content.delete_where(uri, f"_id>{anchor}")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{name}: {exc}")
            logger.exception("回滚 %s 失败（锚点 %s）", name, anchor)
    if failures:
        ui.show_warning(
            "回滚未完全成功：" + "；".join(failures) +
            "。目标设备联系人/通话记录可能处于中间态，请手动检查或用旧 tar "
            "预备份（如有）回滚。")


def _provider_restore(contacts_root: Path,
                      manifest: Mapping[str, Any]) -> None:
    """Provider 通道恢复（spec §6.1/§6.3）：预检 → 锚点 → 导入 → 自检 → 回滚。"""
    fmt = manifest.get("format_version")
    if fmt != FORMAT_VERSION:
        raise ValueError(
            f"contacts 备份 format_version={fmt!r} 不受支持"
            f"（当前支持 {FORMAT_VERSION}），请升级工具后再恢复")
    counts = manifest.get("counts") or {}
    exp_contacts = int(counts.get("contacts") or 0)
    exp_calllog = int(counts.get("calllog") or 0)
    mode = ui.restore_mode()

    # 阶段 0：先解析本地文件（损坏尽早失败，不碰设备）
    ui.progress_start("解析 contacts.vcf 与 calllog.jsonl")
    vcf_path = contacts_root / VCARD_NAME
    if not vcf_path.exists():
        raise FileNotFoundError(f"备份 vCard 不存在: {vcf_path}")
    cards = _parse_vcard(vcf_path.read_text(encoding="utf-8"))
    persons = [c for c in cards if c.get("kind") != "group"]
    extra_groups = [str(c.get("fn") or "").strip()
                    for c in cards if c.get("kind") == "group"]
    calllog_rows: List[Dict[str, Any]] = []
    bad_lines = 0
    calllog_path = contacts_root / CALLLOG_NAME
    if calllog_path.exists():
        for line in calllog_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                bad_lines += 1
                continue
            if isinstance(obj, dict):
                calllog_rows.append(obj)
            else:
                bad_lines += 1
    ui.progress_done("解析 contacts.vcf 与 calllog.jsonl", True,
                     f"{len(persons)} 张名片 / {len(calllog_rows)} 条通话记录"
                     + (f"（{bad_lines} 行 JSON 损坏已跳过）" if bad_lines else ""))
    if bad_lines:
        ui.show_warning(f"calllog.jsonl 有 {bad_lines} 行无法解析，已跳过。")

    # 阶段 1：读预检
    ui.progress_start("联系人/通话记录读预检")
    try:
        content.preflight_read(CONTACTS_MAIN_URI, CALLLOG_URI)
    except Exception as exc:  # noqa: BLE001
        ui.progress_done("联系人/通话记录读预检", False, str(exc))
        ui.show_error(
            f"Provider 读预检失败，无法恢复联系人/通话记录：{exc}。"
            f"请确认 shell 具备 READ_CONTACTS/READ_CALL_LOG 权限。")
        raise
    ui.progress_done("联系人/通话记录读预检", True, "contacts / call_log 可读")

    # 阶段 2：联系人写预检（插一条 raw_contact → 读回 → 删）
    ui.progress_start("联系人写预检")
    try:
        before = _max_id(RAW_CONTACTS_URI)
        content.preflight_write_generic(
            RAW_CONTACTS_URI, {"account_name": None, "account_type": None},
            f"_id>{before}")
    except Exception as exc:  # noqa: BLE001
        ui.progress_done("联系人写预检", False, str(exc))
        ui.show_error(
            f"联系人写预检失败，无法恢复联系人：{exc}。"
            f"请确认 shell 具备 WRITE_CONTACTS 权限（不做半吊子恢复，已中止）。")
        raise
    ui.progress_done("联系人写预检", True, "raw_contacts 可写")

    # 阶段 3：通话记录写预检（失败仅禁用通话记录，联系人继续）
    calllog_enabled = True
    ui.progress_start("通话记录写预检")
    try:
        before = _max_id(CALLLOG_URI)
        content.preflight_write_generic(
            CALLLOG_URI,
            {"number": "00000000000", "date": 1, "duration": 0, "type": 1},
            f"_id>{before}")
        ui.progress_done("通话记录写预检", True, "call_log 可写")
    except Exception as exc:  # noqa: BLE001
        calllog_enabled = False
        ui.progress_done("通话记录写预检", False, str(exc))
        ui.show_warning(
            f"通话记录写预检失败（{exc}），本次仅恢复联系人，跳过通话记录。")

    # 阶段 4：回滚锚点（spec §6.1 第 3 步）
    anchor_raw = _max_id(RAW_CONTACTS_URI)
    anchor_call = _max_id(CALLLOG_URI)
    anchor_group = _max_id(GROUPS_URI)

    # 阶段 5：force-stop（恢复期间静默）
    ui.progress_start("停止联系人 Provider（恢复期间静默）")
    _stop_provider()
    time.sleep(0.8)
    ui.progress_done("停止联系人 Provider（恢复期间静默）", True,
                     f"模式={mode}")

    warns: List[str] = []
    try:
        # 阶段 6：replace 清空 / merge 读指纹基线
        if mode == "replace":
            ui.progress_start("清空目标端联系人与通话记录（replace 模式）")
            content.delete_where(RAW_CONTACTS_URI, "1=1")
            content.delete_where(CALLLOG_URI, "1=1")
            # 原数据已清除：锚点重置为 0，回滚 = 清掉本次插入的所有行
            anchor_raw = 0
            anchor_call = 0
            ui.progress_done("清空目标端联系人与通话记录（replace 模式）", True,
                             "已清空（群组保留，按标题复用）")
        existing_fps: Set[Tuple[str, Tuple[str, ...]]] = set()
        if mode == "merge":
            ui.progress_start("读取目标端现有联系人（合并去重基线）")
            existing_fps = _existing_contact_fingerprints()
            ui.progress_done("读取目标端现有联系人（合并去重基线）", True,
                             f"{len(existing_fps)} 个指纹")

        # 阶段 7：群组（manifest.groups ∪ 名片 CATEGORIES）
        group_titles: List[str] = []
        seen: Set[str] = set()
        for title in list(manifest.get("groups") or []) + extra_groups:
            title = str(title).strip()
            if title and title not in seen:
                seen.add(title)
                group_titles.append(title)
        for card in persons:
            for title in card.get("categories") or []:
                title = str(title).strip()
                if title and title not in seen:
                    seen.add(title)
                    group_titles.append(title)
        ui.progress_start("准备群组（同名复用 / 缺失新建）")
        group_map, groups_created, groups_failed = _ensure_groups(group_titles)
        ui.progress_done("准备群组（同名复用 / 缺失新建）", True,
                         f"可用 {len(group_map)} 个（新建 {groups_created}，"
                         f"失败 {groups_failed}）")
        if groups_failed:
            warns.append(f"{groups_failed} 个群组新建失败，其成员关系将被跳过")

        # 阶段 8：联系人导入
        ui.progress_start(f"导入联系人名片（{len(persons)} 张，模式={mode}）")
        person_stats = _import_persons(persons, mode, existing_fps, group_map)
        ui.progress_done(
            "导入联系人名片", True,
            f"新增 {person_stats['inserted']}，去重跳过 {person_stats['skipped']}，"
            f"头像 {person_stats['photo_ok']} 成功/{person_stats['photo_fail']} 失败")
        if person_stats["photo_fail"]:
            warns.append(f"{person_stats['photo_fail']} 个头像写回失败"
                         f"（content write 不支持？），已跳过头像")
        if person_stats["data_fail"]:
            warns.append(f"{person_stats['data_fail']} 行联系人数据插入失败")
        if person_stats["member_missing"]:
            warns.append(f"{person_stats['member_missing']} 条群组成员关系"
                         f"因群组缺失被跳过")

        # 阶段 9：通话记录导入
        calllog_stats: Optional[Dict[str, Any]] = None
        if calllog_enabled:
            ui.progress_start("导入通话记录")
            calllog_stats = _import_calllog(calllog_rows, manifest, mode)
            ui.progress_done(
                "导入通话记录", True,
                f"新增 {calllog_stats['inserted']}，"
                f"去重跳过 {calllog_stats['skipped']}，共 {len(calllog_rows)} 条")
            warns.extend(calllog_stats.get("warnings") or [])

        # 阶段 10：自检（spec §6.4 计数对账）
        ui.progress_start("恢复自检（联系人计数对账）")
        now_contacts = _count_contacts()
        contacts_ok = now_contacts >= exp_contacts
        detail = (f"目标端 {now_contacts} 个联系人（本次新增 "
                  f"{person_stats['inserted']}，去重跳过 "
                  f"{person_stats['skipped']}，导出 {exp_contacts}）")
        ui.progress_done("恢复自检（联系人计数对账）", contacts_ok, detail)
        if not contacts_ok:
            raise RuntimeError(
                f"联系人恢复自检未通过：{detail}。已按锚点回滚本次插入（spec §6.4）。")

        if calllog_stats is not None and exp_calllog:
            ui.progress_start("恢复自检（通话记录计数对账）")
            now_call = len(content.query_col(CALLLOG_URI, "_id"))
            calllog_ok = now_call >= exp_calllog
            call_detail = (f"目标端 {now_call} 条（本次新增 "
                           f"{calllog_stats['inserted']}，去重跳过 "
                           f"{calllog_stats['skipped']}，导出 {exp_calllog}）")
            ui.progress_done("恢复自检（通话记录计数对账）", calllog_ok,
                             call_detail)
            if not calllog_ok:
                # 仅回滚通话记录，不影响联系人恢复结果
                content.delete_where(CALLLOG_URI, f"_id>{anchor_call}")
                ui.show_warning(
                    f"通话记录自检未通过（{call_detail}），已回滚本次插入的"
                    f"通话记录；联系人恢复不受影响。")

        # 阶段 11：收尾 force-stop（让 Provider 重新加载）
        ui.progress_start("重启联系人 Provider（让数据生效）")
        try:
            _stop_provider()
        except Exception as exc:  # noqa: BLE001
            logger.warning("恢复后 force-stop 失败: %s", exc)
            ui.show_warning(
                f"恢复后重启联系人 Provider 失败（{exc}），请手动关闭并重新"
                f"打开「联系人」App 让数据生效。")
        ui.progress_done("重启联系人 Provider（让数据生效）", True,
                         "已 force-stop；下次打开「联系人」App 自动加载")
    except Exception:
        _rollback_inserts(anchor_raw, anchor_call, anchor_group)
        raise

    for msg in warns:
        ui.show_warning("联系人恢复：" + msg)


# ========================== legacy root tar 路径（保留兜底） ==========================

def _legacy_backup(dest_dir: Path) -> None:
    """旧版 root tar 备份（仅保留兼容；backup() 主入口已不调用）。"""
    _ensure_root()
    if not _package_exists(PKG):
        # 没有标准联系人 provider（罕见）——发出 warning 但继续，以进度行形式告知
        ui.progress_start("检查联系人 Provider 包")
        ui.progress_done("检查联系人 Provider 包", False,
                         f"设备上未找到 {PKG}（厂商可能使用自定义包），"
                         f"备份内容可能为空或不完整")
    else:
        ui.progress_start("检查联系人 Provider 包")
        ui.progress_done("检查联系人 Provider 包", True, f"已找到 {PKG}")

    # 阶段 1：读取设备信息
    ui.progress_start("读取设备版本信息")
    info = _get_device_info()
    detail = (f"Android {info['release']} / SDK {info['sdk']} / "
              f"{info['brand']} {info['model']}")
    ui.progress_done("读取设备版本信息", True, detail)

    ts = _dt.datetime.now().strftime("%H%M%S%f")
    remote_tar = f"/data/local/tmp/contacts_bak_{ts}.tar"

    # 先停止 Provider，确保主库/WAL/SHM 来自同一静态时点。
    ui.progress_start("停止联系人 Provider（创建一致性快照）")
    _stop_provider()
    time.sleep(0.8)
    ui.progress_done("停止联系人 Provider（创建一致性快照）", True)

    # 阶段 2：打包
    ui.progress_start("打包 contacts databases (tar)")
    try:
        size = _tar_remote_dir(PKG_ROOT, SUB_DIR, remote_tar)
    except Exception as exc:
        ui.progress_done("打包 contacts databases (tar)", False, str(exc))
        adb.shell(f"rm -f '{remote_tar}'", check=False)
        raise
    if size is None:
        ui.progress_done("打包 contacts databases (tar)", False,
                         f"{PKG_ROOT}/{SUB_DIR} 不存在或打包失败")
        # 清理
        adb.shell(f"rm -f '{remote_tar}'", check=False)
        raise RuntimeError(
            f"打包联系人数据库失败：{PKG_ROOT}/{SUB_DIR} 不存在或不可访问"
        )
    ui.progress_done("打包 contacts databases (tar)", True, _human_size(size))

    # 阶段 3：拉取
    contacts_root = dest_dir / "contacts"
    contacts_root.mkdir(parents=True, exist_ok=True)
    local_tar = contacts_root / TAR_NAME
    ui.progress_start("拉取 contacts_databases.tar")
    t0 = time.time()
    try:
        adb.pull(remote_tar, local_tar)
    finally:
        adb.shell(f"rm -f '{remote_tar}'", check=False)
    elapsed = time.time() - t0
    ui.progress_done("拉取 contacts_databases.tar", True,
                     f"用时 {elapsed:.1f}s, {_human_size(local_tar.stat().st_size)}")

    # 阶段 4：schema + manifest
    ui.progress_start("解析 DB schema 并写 manifest")
    schemas = _read_schema_versions(local_tar)
    manifest = {
        "created_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "source_package": PKG,
        "source_device": info,
        "tar_file": TAR_NAME,
        "tar_size_bytes": local_tar.stat().st_size,
        "db_schemas": schemas,
    }
    (contacts_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if schemas:
        first_name, first_ver = next(iter(schemas.items()))
        detail = f"{len(schemas)} 个 db，主库 {first_name} schema={first_ver}"
    else:
        detail = "未能读取 schema（可能数据库为空或异常）"
    ui.progress_done("解析 DB schema 并写 manifest", True, detail)


def _confirm_version_mismatch(src_release: str, src_sdk: str,
                               dst_release: str, dst_sdk: str) -> bool:
    """跨版本时弹 warning + 单步确认。返回 True 表示用户确认继续。"""
    ui.show_warning(
        f"⚠️ 联系人备份来自 Android {src_release}（SDK {src_sdk}），"
        f"当前目标设备是 Android {dst_release}（SDK {dst_sdk}）。"
        f"不同 Android 版本的联系人数据库 schema 可能不兼容，"
        f"直接覆盖可能导致系统联系人 App 无法启动或丢失数据。"
        f"本工具已自动预备份目标设备现有联系人数据库到 "
        f"本地 contacts/_pre_restore_backup_*.tar 供回滚。"
    )
    # 用 select_items 做单步确认
    chosen = ui.select_items(
        [{"id": "yes", "label": "我了解风险，仍然恢复联系人数据库（可能需手动回滚）"}],
        title="跨 Android 版本恢复联系人：请确认是否继续",
        default_all=False,
    )
    return "yes" in chosen


def _legacy_restore(src_dir: Path) -> None:
    """旧版 root tar 恢复（channel != "provider" 时由 restore() 分派）。

    保留原有全部行为：跨版本确认、目标库预备份、解包、owner/SELinux 修复、
    失败回滚与结束提示。
    """
    _ensure_root()
    contacts_root = src_dir / "contacts"
    if not contacts_root.exists():
        raise FileNotFoundError(f"contacts 目录不存在: {contacts_root}")
    manifest_path = contacts_root / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"未找到 contacts/manifest.json: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tar_name = manifest.get("tar_file") or TAR_NAME
    if tar_name != TAR_NAME:
        raise ValueError(f"contacts manifest 中 tar_file 非法: {tar_name!r}")
    src_tar = contacts_root / tar_name
    if not src_tar.exists():
        raise FileNotFoundError(f"备份 tar 不存在: {src_tar}")

    # 阶段 A：兼容性检查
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
                         f"源={src_release}(SDK {src_sdk})  目标={dst_release}(SDK {dst_sdk})  — 不一致")
        if not _confirm_version_mismatch(src_release, src_sdk, dst_release, dst_sdk):
            logger.warning("用户取消跨版本联系人恢复")
            raise RuntimeError("用户在跨版本警告下取消了联系人恢复")
    else:
        ui.progress_done("检查 Android 版本兼容性", True,
                         f"源=目标={dst_release}(SDK {dst_sdk})")

    # 阶段 B：先停止 Provider，再预备份目标设备现有数据库。
    ui.progress_start("停止联系人 Provider 进程（释放 DB 锁）")
    _stop_provider()
    time.sleep(0.8)
    ui.progress_done("停止联系人 Provider 进程（释放 DB 锁）", True)

    ts = _dt.datetime.now().strftime("%Y%m%d%H%M%S")
    pre_basename = f"_pre_restore_backup_{ts}.tar"
    pre_remote = f"/data/local/tmp/{pre_basename}"
    pre_local = contacts_root / pre_basename
    ui.progress_start("预备份目标设备现有联系人数据库")
    try:
        pre_size = _tar_remote_dir(PKG_ROOT, SUB_DIR, pre_remote)
        if pre_size is None:
            # 目标没有 databases（新设备）—— 也算正常
            adb.shell(f"rm -f '{pre_remote}'", check=False)
            ui.progress_done("预备份目标设备现有联系人数据库", True,
                             "目标暂无 contacts databases（新机），无需备份")
        else:
            adb.pull(pre_remote, pre_local)
            adb.shell(f"rm -f '{pre_remote}'", check=False)
            ui.progress_done("预备份目标设备现有联系人数据库", True,
                             f"{pre_basename}  ({_human_size(pre_local.stat().st_size)})"
                             f"  — 如需回滚请手动恢复此文件")
    except Exception as exc:  # noqa: BLE001
        adb.shell(f"rm -f '{pre_remote}'", check=False)
        ui.progress_done("预备份目标设备现有联系人数据库", False, str(exc))
        ui.show_warning(
            "目标设备联系人预备份失败！继续恢复将无法回滚。"
            "建议取消并手动备份后重试。"
        )
        cancel_items = ui.select_items(
            [{"id": "cancel", "label": "取消联系人恢复（推荐）"},
             {"id": "continue", "label": "忽略预备份失败，仍继续恢复（风险自负）"}],
            title="预备份失败，是否继续？",
            default_all=False,
        )
        if "cancel" in cancel_items or "continue" not in cancel_items:
            raise RuntimeError("用户在预备份失败后取消联系人恢复")

    # 阶段 C：推送并解包
    tmp_remote = f"/data/local/tmp/_restore_contacts_{ts}.tar"
    ui.progress_start("推送并解包 databases")
    remote_backup: Optional[str] = None
    try:
        remote_backup = _push_untar_remote(src_tar, tmp_remote, PKG_ROOT, SUB_DIR)
    except Exception as exc:  # noqa: BLE001
        adb.shell(f"rm -f '{tmp_remote}'", check=False)
        ui.progress_done("推送并解包 databases", False, str(exc))
        raise
    ui.progress_done("推送并解包 databases", True)

    # 阶段 E：权限 + SELinux
    ui.progress_start("修复 owner/permission/SELinux 标签")
    try:
        ug, z_info = _fix_owner_selinux(PKG_ROOT, SUB_DIR)
    except Exception as exc:  # noqa: BLE001
        ui.progress_done("修复 owner/permission/SELinux 标签", False, str(exc))
        try:
            _rollback_remote_dir(PKG_ROOT, SUB_DIR, remote_backup)
        except Exception:  # noqa: BLE001
            logger.exception("权限修复失败后自动回滚联系人数据库也失败")
        raise
    detail = f"owner={ug}"
    if z_info:
        detail += f"  context='{z_info.strip()[-80:]}'"
    ui.progress_done("修复 owner/permission/SELinux 标签", True, detail)
    _discard_remote_backup(remote_backup)

    # 阶段 F：重启 provider
    ui.progress_start("重启联系人 Provider（让数据库生效）")
    _stop_provider()
    ui.progress_done("重启联系人 Provider（让数据库生效）", True,
                     "已 force-stop；下次打开「联系人」App 会自动加载")

    ui.show_warning(
        "联系人恢复已完成。如「联系人」App 出现闪退，请先尝试「设置 → 应用 → 联系人"
        " → 存储 → 清空数据」后重试；若仍不可用，请手动使用 "
        f"`{contacts_root / pre_basename}` 预备份文件进行回滚。"
    )
