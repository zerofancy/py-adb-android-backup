"""content CLI 封装：经 adb shell 走 Provider 语义读写（无需 root）。

设计要点（对应 docs/specs/shell-provider-backup-restore.md）：

1. **转义栈**：本模块把每条命令拼装成"设备端 shell 命令字符串"，每个参数
   经 _sh_word 单引号转义后作为单个 argv 交给 adb shell（adb 原样拼接下发，
   由设备 shell 解析一次）。若 adb.py 处于 su 模式，外层会再包
   `su -c '<整条命令>'`（adb._sh_quote 处理嵌套），层层独立、互不干扰。

2. **读取解析（§4 _id 锚定单列投影）**：`content query` 输出的值不做转义，
   自由文本含 `", "` 时按分隔符切列会错位。因此每次只投影 `_id:<目标列>`，
   用正则从 `_id=<数字>, ` 之后截取**全部剩余文本**作为值原样收下，
   再按 _id 组成字典——不依赖行序，值内含 ", "、"="、换行均不受影响。

3. **写入（§7.2 批量）**：insert_batch 把多条 content insert 用 `;` 连成
   一条 shell 命令（按字节预算分批），避免每行一次 adb 往返。

4. NULL 与空串的区分：content 工具将 NULL 打印为 `null` 文本（实测见
   _NULL_TEXT），值恰为字符串 "null" 时会与之混淆——短信/联系人数据中
   该歧义可接受，恢复时按空值处理。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from . import adb

logger = logging.getLogger("android_backup.content")

# NULL 列的打印文本。AOSP 为 "null"，nubia Android17 实测为 "NULL" ——
# 大小写不敏感处理。代价：值恰为字面 "null"/"NULL" 的真数据会被当 NULL
# （短信/联系人数据中该巧合可接受，已在 docstring 声明）。
_NULL_TEXT = "null"

# 单批 insert 语句的字节预算。注意 su 模式下整条命令还会被 su -c 二次
# 转义（单引号翻倍），必须给设备端 argv（ARG_MAX）留足余量——实测 48KB
# 批次会把设备 shell 打挂（adb "error: closed"），8KB 安全。
DEFAULT_BATCH_BYTES = 8 * 1024

# 组内并行度。实测（NX888J）：每条 content 命令的 app_process 冷启动
# ≈1.06s，是插入吞吐的唯一瓶颈（adb 往返仅 20ms）——顺序执行上限≈1 行/秒；
# 组内用 `&`+`wait` 并发可线性提升（K=8 ≈ 7.5 行/秒）。计数对账基于
# `_id > max_seen` 增量，与执行顺序无关，天然兼容并行。
PARALLELISM = 8

_INT32_MIN, _INT32_MAX = -2147483648, 2147483647


# -------------------------- 转义与拼装 --------------------------

def sh_word(s: str) -> str:
    """POSIX 单引号包裹一个词（内部单引号转义为 '\\'''）。"""
    return "'" + str(s).replace("'", "'\\''") + "'"


def sql_quote(value: str) -> str:
    """SQL 字符串字面量（单引号 doubling）。"""
    return "'" + str(value).replace("'", "''") + "'"


def _run(cmd: str, check: bool = True, binary: bool = False,
         input_data: Optional[bytes] = None):
    """把整条设备端命令作为单个 argv 下发（adb 原样拼接给设备 shell）。

    注意：`content` 命令在 Provider 抛异常时**打印错误但退出码仍为 0**
    （Phase 0 实测），check=True 时须扫描 stderr 的 provider 错误标记，
    否则查询类失败会被静默放过（自检空过）。
    """
    proc = adb.run_adb(["shell", cmd], check=check, binary=binary,
                       input_data=input_data)
    if check:
        err = proc.stderr or b""
        if isinstance(err, bytes):
            err = err.decode("utf-8", errors="replace")
        if "Error while accessing provider" in err:
            raise adb.AdbError(
                f"Provider 操作失败: {cmd[:160]}\n{err.strip()[:400]}")
    return proc


def _content_cmd(sub: str, args: Sequence[str]) -> str:
    """拼 `content <sub> <每个参数单引号转义>`。"""
    parts = ["content", sub, *[sh_word(a) for a in args]]
    return " ".join(parts)


# -------------------------- 读取 --------------------------

_ROW_RE = re.compile(r"^Row: (\d+) (.*)$", re.S)
_ID_PAIR_RE = re.compile(r"^_id=(-?\d+), (.*)$", re.S)
_ID_ONLY_RE = re.compile(r"^_id=(-?\d+)$", re.S)


def _parse_id_grounded(output: str, col: str) -> Dict[int, str]:
    """解析 `_id,<col>` 双列投影输出 → {id: 值}。

    行格式: `Row: N _id=<id>, <值...>`；值内换行会产生不以 `Row: ` 开头的
    续行，拼回上一条记录。
    """
    result: Dict[int, str] = {}
    records: List[str] = []
    for line in output.splitlines():
        if _ROW_RE.match(line):
            records.append(line)
        elif records:
            records[-1] += "\n" + line
    for rec in records:
        m = _ROW_RE.match(rec)
        assert m is not None
        body = m.group(2)
        if col == "_id":
            m2 = _ID_ONLY_RE.match(body)
            if not m2:
                continue
            result[int(m2.group(1))] = m2.group(1)
            continue
        m2 = _ID_PAIR_RE.match(body)
        if not m2:
            logger.warning("无法解析的行(缺 _id 锚点): %.120s", body)
            continue
        value = m2.group(2)
        # 剥掉列名前缀（`<col>=`），其后才是纯值
        prefix = f"{col}="
        if value.startswith(prefix):
            value = value[len(prefix):]
        if value.lower() == _NULL_TEXT:
            value = ""
        result[int(m2.group(1))] = value
    return result


def query_col(uri: str, col: str, where: Optional[str] = None,
              sort: Optional[str] = None, check: bool = True
              ) -> Dict[int, str]:
    """单列查询（带 _id 锚点），返回 {row_id: 该列的值}。"""
    projection = "_id" if col == "_id" else f"_id:{col}"
    args = ["--uri", uri, "--projection", projection]
    if where:
        args += ["--where", where]          # where 由调用方给 SQL 文本
    if sort:
        args += ["--sort", sort]
    proc = _run(_content_cmd("query", args), check=check)
    if not check and proc.returncode != 0:
        return {}
    return _parse_id_grounded(proc.stdout or "", col)


def query_ids(uri: str, where: Optional[str] = None,
              sort: Optional[str] = None) -> List[int]:
    """返回满足条件的全部 _id（升序，若未指定 sort）。"""
    data = query_col(uri, "_id", where=where, sort=sort or "_id ASC")
    return sorted(data)


def query_columns(uri: str, cols: Sequence[str],
                  where: Optional[str] = None, sort: Optional[str] = None
                  ) -> Dict[int, Dict[str, str]]:
    """多列查询：每列一次单列投影，按 _id 合并 → {id: {col: 值}}。"""
    rows: Dict[int, Dict[str, str]] = {}
    cols = [c for c in cols if c != "_id"]
    for col in cols:
        col_data = query_col(uri, col, where=where, sort=sort)
        for rid, val in col_data.items():
            rows.setdefault(rid, {})[col] = val
    return rows


def query_thread_id(recipient: str) -> int:
    """获取/创建与 recipient 的会话线程 id（content://mms-sms/threadID）。

    实测（Phase 0 V6）：该 URI 返回列名为 _id（即 thread_id）。
    """
    uri = f"content://mms-sms/threadID?recipient={recipient}"
    data = query_col(uri, "_id")
    if not data:
        raise RuntimeError(f"无法获取会话 thread_id: recipient={recipient!r}")
    return int(next(iter(data.values())))


# -------------------------- 写入 --------------------------

def _bind_token(col: str, value: Any, typ: Optional[str] = None) -> str:
    """生成 `col:<type>:<value>` 绑定串；类型按值自动推断或显式指定。"""
    if typ is None:
        if value is None:
            typ, value = "n", ""
        elif isinstance(value, bool):
            typ, value = "b", ("true" if value else "false")
        elif isinstance(value, int):
            typ = "l" if value > _INT32_MAX or value < _INT32_MIN else "i"
            value = str(value)
        elif isinstance(value, float):
            typ, value = "d", repr(value)
        else:
            typ, value = "s", str(value)
    if value is None:
        value = ""
    return f"{col}:{typ}:{value}"


def insert(uri: str, values: Dict[str, Any],
           type_overrides: Optional[Dict[str, str]] = None) -> None:
    """插入单行。type_overrides: {col: 'i'|'l'|'s'|...} 强制绑定类型。"""
    type_overrides = type_overrides or {}
    args = ["--uri", uri]
    for col, val in values.items():
        args += ["--bind", _bind_token(col, val, type_overrides.get(col))]
    _run(_content_cmd("insert", args))


def insert_batch(uri: str, rows: Iterable[Dict[str, Any]],
                 batch_bytes: int = DEFAULT_BATCH_BYTES,
                 type_overrides: Optional[Dict[str, str]] = None,
                 on_batch: Optional[Any] = None,
                 exists_check: Optional[Any] = None,
                 refused_as_skip: bool = False,
                 refused_out: Optional[List[Dict[str, Any]]] = None) -> int:
    """批量插入：组内并行执行（`&`+`wait`），并做**落库计数校验**。

    正确性设计（Phase 0/演练实测教训）：
      - 吞吐瓶颈是每条 content 命令 ~1s 的进程冷启动（非 adb），组内
        并行（PARALLELISM）摊薄；执行顺序不影响对账（_id 增量天然有序）；
      - 每批执行后按 `_id > max_seen` 查新增行数对账：
        * 新增 == 批大小 → 成功；
        * 新增 < 批大小 → 失败/静默丢弃：
          - 提供了 exists_check(row)：逐条核对组内每行（仅失败路径才付
            查询成本），缺失的单条重跑并验证 +1；全部重跑后仍缺 → 抛错；
          - 未提供 exists_check：按缺失条数定位重试第一条；rc==0 的
            位置不明静默丢弃 → 抛错回滚。
        * 新增 > 批大小 → 恢复期间出现并发写入（不应发生）→ 抛错。

    exists_check 建议用**稳定且不被 Provider 归一化**的字段组合
    （如 sms 的 date+body，勿用 address——号码可能被归一化）。
    返回成功提交的行数。失败抛错（调用方按 §6.5 锚点回滚）。
    on_batch(done_rows, total_rows) 为进度回调。
    """
    type_overrides = type_overrides or {}
    rows = list(rows)
    stmts: List[str] = []
    for row in rows:
        args = ["--uri", uri]
        for col, val in row.items():
            args += ["--bind", _bind_token(col, val, type_overrides.get(col))]
        stmts.append(_content_cmd("insert", args))
    if not stmts:
        return 0

    ids0 = query_ids(uri)
    max_seen = max(ids0) if ids0 else 0

    done = 0
    i = 0
    n = len(stmts)
    while i < n:
        # 按字节预算 + 并行度取一批
        j, size = i, 0
        while j < n:
            add = len(stmts[j]) + 4
            if j > i and (size + add > batch_bytes or j - i >= PARALLELISM):
                break
            size += add
            j += 1
        group = stmts[i:j]
        group_rows = rows[i:j]

        # 组内并行（& + wait）：content 进程冷启动是吞吐瓶颈（§10.1），
        # 并发摊薄；失败/静默丢弃一律由下方计数对账发现并逐条修复。
        rc = _run(" & ".join(group) + " & wait", check=False)
        new_ids = [x for x in query_ids(uri, where=f"_id>{max_seen}")]
        delta = len(new_ids)

        if delta == len(group):
            if rc.returncode != 0:
                logger.warning("批次退出码异常但全部落库（exit=%s）",
                               rc.returncode)
            max_seen = max(new_ids)
            done += delta
            i = j
            if on_batch:
                on_batch(done, n)
            continue

        if delta > len(group):
            raise RuntimeError(
                f"插入计数异常: 新增 {delta} > 批大小 {len(group)}"
                f"（恢复期间出现并发写入？）")

        # 对账失败：定位缺失行
        if exists_check is not None:
            start_max = max_seen
            if new_ids:
                # 先把本批已落库的行推进到 max_seen，重试的期望值才是 +1
                max_seen = max(new_ids)
            missing = [(i + idx, row) for idx, row in enumerate(group_rows)
                       if not exists_check(row)]
            logger.warning("批次对账失败（%d/%d 落库，exit=%s），"
                           "逐条核对缺失 %d 条", delta, len(group),
                           rc.returncode, len(missing))
            retries_ok = 0
            refused_n = 0
            for k, row in missing:
                _run(stmts[k], check=True)
                new2 = [x for x in query_ids(uri, where=f"_id>{max_seen}")]
                if len(new2) != 1:
                    if refused_as_skip and refused_out is not None:
                        # OEM 内容去重：Provider 拒绝等价内容（实测 nubia
                        # 按 address+body 去重且目标可不在 sms 表内）。
                        # merge 模式下按"目标端已有等价内容"跳过。
                        logger.warning(
                            "第 %s 行被 Provider 内容去重拒绝，按等价重复跳过: "
                            "%.100s", k + 1, stmts[k])
                        refused_out.append(row)
                        refused_n += 1
                        continue
                    raise RuntimeError(
                        f"第 {k + 1} 行被 Provider 拒绝或静默丢弃"
                        f"（AppOps/权限?）: {stmts[k][:160]}")
                max_seen = new2[0]
                retries_ok += 1
            final_ids = [x for x in query_ids(uri, where=f"_id>{start_max}")]
            # 被去重拒绝的行本就不存在于目标端，不计入期望
            expected = delta + retries_ok
            if len(final_ids) != expected:
                raise RuntimeError(
                    f"批次核对后落库数不符: 实际 {len(final_ids)} "
                    f"!= 预期 {expected}（批 {len(group)} 条，"
                    f"拒绝 {refused_n} 条）")
            if final_ids:
                max_seen = max(final_ids)
            done += len(group)
            i = j
        else:
            raise RuntimeError(
                f"批次 {len(group)} 条仅落库 {delta} 条（并行执行下未提供 "
                f"exists_check 无法定位缺失行）→ 中止回滚")
        if on_batch:
            on_batch(done, n)
    return done


def delete_where(uri: str, where: str) -> None:
    """按条件删除（where 为 SQL 文本，值引号由调用方用 sql_quote 处理）。"""
    _run(_content_cmd("delete", ["--uri", uri, "--where", where]))


# -------------------------- blob 流式读写 --------------------------

def read_blob(uri: str) -> bytes:
    """读取 Uri 的二进制流（content read，Android 11+）。"""
    proc = _run(_content_cmd("read", ["--uri", uri]), binary=True)
    return proc.stdout or b""


def write_blob(uri: str, data: bytes) -> None:
    """把二进制流写入 Uri（content write，Android 11+），data 走 stdin。"""
    _run(_content_cmd("write", ["--uri", uri]), binary=True, input_data=data)


# -------------------------- 预检（方案 §2.2） --------------------------

_PREFLIGHT_SMS_BODY = "_restore_preflight_"


def ensure_sms_appops() -> bool:
    """确保 shell 的 WRITE_SMS AppOps 为 allow。

    实测（Phase 0 V1）：量产 ROM 常把 com.android.shell 的 WRITE_SMS 设为
    ignore，此时 content insert 返回 exit=0 但行被 Provider 经 AppOps
    **静默丢弃**。恢复/预检前必须先授权。返回是否成功。
    """
    proc = adb.run_adb(
        ["shell", "appops set com.android.shell WRITE_SMS allow"],
        check=False,
    )
    ok = proc.returncode == 0
    if not ok:
        logger.warning("appops set WRITE_SMS allow 失败: %s",
                       (proc.stderr or proc.stdout or "").strip())
    return ok


def preflight_read(*uris: str) -> None:
    """读预检：任一 URI 查询失败即抛错（用于禁用对应备份项）。"""
    for uri in uris:
        try:
            query_col(uri, "_id")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Provider 读预检失败 {uri}: {exc}") from exc


def preflight_write_sms() -> None:
    """短信写预检：授权 AppOps → 插入占位行 → 读回 → 删除，失败即抛错。"""
    ensure_sms_appops()
    uri = "content://sms/inbox"
    insert(uri, {
        "address": "00000000000",
        "body": _PREFLIGHT_SMS_BODY,
        "type": 1,
        "date": 1700000000000,
        "read": 1,
        "sub_id": -1,
    })
    try:
        found = query_col("content://sms", "_id",
                          where=f"body={sql_quote(_PREFLIGHT_SMS_BODY)}")
        if not found:
            raise RuntimeError("占位短信插入后不可见（sub_id/权限过滤？）")
    finally:
        delete_where("content://sms", f"body={sql_quote(_PREFLIGHT_SMS_BODY)}")
    left = query_col("content://sms", "_id",
                     where=f"body={sql_quote(_PREFLIGHT_SMS_BODY)}")
    if left:
        raise RuntimeError("占位短信清理失败")


def preflight_write_generic(uri: str, values: Dict[str, Any],
                            where: str) -> None:
    """通用写预检：插入 → 按 where 读回 → 删除。"""
    insert(uri, values)
    try:
        found = query_col(uri, "_id", where=where)
        if not found:
            raise RuntimeError(f"占位行插入后不可见: {uri}")
    finally:
        delete_where(uri, where)
