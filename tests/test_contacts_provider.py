"""contacts.py Provider 通道离线单测。

覆盖：vCard 4.0 组装/解析与折行、类型映射、去重指纹、列探测、分块插入，
以及 fake Provider（内存表，不碰 adb/设备）下的备份与恢复
（merge / replace / 失败回滚 / channel 分派 / 格式版本拒绝）。
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 测试环境不需要启动 PyWebIO：优先用真实安装的包（仅导入，不启动服务）；
# 未安装时提供模块导入所需的最小占位符。
try:
    import pywebio  # noqa: F401
except ImportError:  # pragma: no cover
    pywebio = types.ModuleType("pywebio")
    pywebio.start_server = lambda *args, **kwargs: None
    pywebio_input = types.ModuleType("pywebio.input")
    pywebio_input.checkbox = lambda *args, **kwargs: []
    pywebio_input.actions = lambda *args, **kwargs: "cancel"
    pywebio_input.input = lambda *args, **kwargs: ""
    pywebio_output = types.ModuleType("pywebio.output")
    for name in ("put_markdown", "put_table", "put_text", "popup", "put_html",
                 "put_scrollable"):
        setattr(pywebio_output, name, lambda *args, **kwargs: None)
    pywebio_output.Output = object
    pywebio_output.use_scope = lambda *args, **kwargs: mock.MagicMock()
    sys.modules.update({
        "pywebio": pywebio,
        "pywebio.input": pywebio_input,
        "pywebio.output": pywebio_output,
    })

from android_backup import contacts, content, ui  # noqa: E402


# ======================================================================
# 纯函数：vCard
# ======================================================================

class VCardPureTests(unittest.TestCase):
    def test_fold_line_limits_to_75_octets(self):
        line = "NOTE:" + "a" * 300
        folded = contacts._fold_line(line)
        segments = folded.split("\r\n")
        self.assertGreater(len(segments), 1)
        for seg in segments:
            self.assertLessEqual(len(seg.encode("utf-8")), 75)
        self.assertEqual(folded.replace("\r\n ", ""), line)

    def test_fold_line_never_splits_utf8_chars(self):
        line = "FN:" + "中" * 100          # 每字 3 字节
        folded = contacts._fold_line(line)
        for seg in folded.split("\r\n"):
            self.assertLessEqual(len(seg.encode("utf-8")), 75)
            seg.encode("utf-8").decode("utf-8")   # 不应抛错
        self.assertEqual(folded.replace("\r\n ", ""), line)

    def test_escape_unescape_roundtrip(self):
        text = "a\\b;c,d\ne"
        self.assertEqual(contacts._vcard_unescape(
            contacts._vcard_escape(text)), text)

    def test_split_unescaped_keeps_escapes(self):
        self.assertEqual(contacts._split_unescaped(r"A\;B;C", ";"),
                         [r"A\;B", "C"])
        self.assertEqual(contacts._split_unescaped(r"A\,B,C", ","),
                         [r"A\,B", "C"])

    def test_build_parse_roundtrip(self):
        photo = b"\xff\xd8" + bytes(range(120))     # >75 字节，触发折行
        props = [
            ("TEL", {"TYPE": "CELL"}, "13800138000"),
            ("TEL", {"TYPE": "WORK,FAX"}, "010-1234"),
            ("EMAIL", {"TYPE": "HOME"}, "a@b.com"),
            ("NOTE", {}, contacts._vcard_escape("备注,含逗号;含分号")),
            ("ORG", {}, contacts._vcard_escape("ACME") + ";"
             + contacts._vcard_escape("研发部")),
            ("TITLE", {}, contacts._vcard_escape("工程师")),
        ]
        text = contacts._build_vcard(
            "张三", ["张", "三", "", "", ""], props, photo,
            ["朋友", "同事,同行"])
        # 物理行全部 ≤75 八位字节、CRLF 行尾、无裸 LF
        body = text.replace("\r\n", "")
        self.assertNotIn("\n", body)
        for seg in text.split("\r\n"):
            self.assertLessEqual(len(seg.encode("utf-8")), 75)

        cards = contacts._parse_vcard(text)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["fn"], "张三")
        self.assertEqual(card["n"], ["张", "三", "", "", ""])
        self.assertEqual(card["photo"], photo)
        self.assertEqual(card["categories"], ["朋友", "同事,同行"])
        tels = [(p, v) for n, p, v in card["props"] if n == "TEL"]
        self.assertEqual(len(tels), 2)
        self.assertEqual(contacts._vcard_unescape(tels[0][1]), "13800138000")
        self.assertEqual(tels[0][0].get("TYPE"), "CELL")
        self.assertEqual(tels[1][0].get("TYPE"), "WORK,FAX")
        others = {n: v for n, _p, v in card["props"]
                  if n in ("NOTE", "ORG", "TITLE", "EMAIL")}
        self.assertEqual(contacts._vcard_unescape(others["NOTE"]),
                         "备注,含逗号;含分号")
        self.assertEqual(contacts._vcard_unescape(others["ORG"]),
                         "ACME;研发部")
        self.assertEqual(contacts._vcard_unescape(others["EMAIL"]), "a@b.com")

    def test_parse_multiple_cards_and_group_kind(self):
        text = (contacts._build_vcard("A", None, [])
                + contacts._build_vcard("G", None, [], kind="group"))
        cards = contacts._parse_vcard(text)
        self.assertEqual([c["kind"] for c in cards],
                         ["individual", "group"])

    def test_parse_missing_fn_falls_back_to_n(self):
        text = "BEGIN:VCARD\r\nVERSION:4.0\r\nN:Doe;John;;;\r\nEND:VCARD\r\n"
        cards = contacts._parse_vcard(text)
        self.assertEqual(cards[0]["fn"], "Doe John")

    def test_phone_type_maps_roundtrip(self):
        for code in range(1, 21):
            tokens = contacts._phone_type_tokens(str(code))
            self.assertTrue(tokens, f"code={code} 无 token")
            self.assertEqual(contacts._phone_type_from_tokens(tokens), code,
                             f"code={code} tokens={tokens}")
        # 未知取值经 X-ANDROID-<n> 保留
        self.assertEqual(contacts._phone_type_tokens("99"),
                         ["X-ANDROID-99"])
        self.assertEqual(
            contacts._phone_type_from_tokens(["X-ANDROID-99"]), 99)
        # 无 TYPE → 默认 MOBILE
        self.assertEqual(contacts._phone_type_from_tokens([]), 2)

    def test_email_type_maps_roundtrip(self):
        for code in (1, 2, 3, 4):
            tokens = contacts._email_type_tokens(str(code))
            self.assertEqual(contacts._email_type_from_tokens(tokens), code)
        self.assertEqual(contacts._email_type_from_tokens([]), 3)

    def test_card_to_data_rows_mapping(self):
        card = {
            "fn": "张三",
            "n": ["张", "三", "小", "前", "后"],
            "props": [
                ("TEL", {"TYPE": "CELL"}, "13800138000"),
                ("EMAIL", {"TYPE": "WORK"}, "x@y.z"),
                ("NOTE", {}, "hello"),
                ("ORG", {}, "ACME;研发部"),
                ("TITLE", {}, "工程师"),
                ("URL", {}, "http://example.com"),   # 未映射字段被忽略
            ],
            "photo": b"PNG",
            "categories": ["朋友"],
            "kind": "individual",
        }
        rows, photo, cats = contacts._card_to_data_rows(card)
        self.assertEqual(photo, b"PNG")
        self.assertEqual(cats, ["朋友"])
        by_mime = {r["mimetype"]: r for r in rows}
        name = by_mime[contacts.MIME_NAME]
        # data1..data5 = prefix, middle, given, family, suffix
        self.assertEqual((name["data1"], name["data2"], name["data3"],
                          name["data4"], name["data5"]),
                         ("前", "小", "三", "张", "后"))
        phone = by_mime[contacts.MIME_PHONE]
        self.assertEqual(phone["data1"], "13800138000")
        self.assertEqual(phone["data2"], 2)
        email = by_mime[contacts.MIME_EMAIL]
        self.assertEqual((email["data1"], email["data2"]), ("x@y.z", 2))
        self.assertEqual(by_mime[contacts.MIME_NOTE]["data1"], "hello")
        org = by_mime[contacts.MIME_ORG]
        self.assertEqual((org["data1"], org["data2"], org["data3"]),
                         ("ACME", "研发部", "工程师"))
        self.assertNotIn(contacts.MIME_PHOTO, by_mime)   # 照片单独返回

    def test_card_to_data_rows_fn_fallback_when_no_n(self):
        rows, _photo, _cats = contacts._card_to_data_rows(
            {"fn": "李四", "n": None, "props": [], "photo": None,
             "categories": []})
        self.assertEqual(rows[0]["mimetype"], contacts.MIME_NAME)
        self.assertEqual(rows[0]["data3"], "李四")

    def test_provider_rows_to_card(self):
        rows = [
            {"_row_id": 100, "mimetype": contacts.MIME_NAME,
             "data1": "前", "data2": "中", "data3": "三", "data4": "张",
             "data5": ""},
            {"_row_id": 101, "mimetype": contacts.MIME_PHONE,
             "data1": "13800138000", "data2": "2"},
            {"_row_id": 102, "mimetype": contacts.MIME_EMAIL,
             "data1": "a@b.c", "data2": "4"},
            {"_row_id": 103, "mimetype": contacts.MIME_NOTE,
             "data1": "备注,逗号;分号"},
            {"_row_id": 104, "mimetype": contacts.MIME_ORG,
             "data1": "ACME", "data2": "研发", "data3": "工程师"},
            {"_row_id": 105, "mimetype": contacts.MIME_GROUP_MEMBERSHIP,
             "data1": "10"},
            {"_row_id": 106, "mimetype": contacts.MIME_PHOTO},
            {"_row_id": 107, "mimetype": "vnd.android.cursor.item/website",
             "data1": "http://x"},     # 未映射 mimetype → 忽略
        ]
        with mock.patch.object(content, "read_blob", return_value=b"IMG"):
            card = contacts._provider_rows_to_card(
                1, "张三", rows, {10: "朋友"})
        self.assertEqual(card["fn"], "张三")
        self.assertEqual(card["n"], ["张", "三", "中", "前", ""])
        self.assertEqual(card["photo"], b"IMG")
        self.assertEqual(card["categories"], ["朋友"])
        names = {n for n, _p, _v in card["props"]}
        self.assertEqual(names, {"TEL", "EMAIL", "NOTE", "ORG", "TITLE"})
        tel = next(v for n, _p, v in card["props"] if n == "TEL")
        self.assertEqual(contacts._vcard_unescape(tel), "13800138000")

    def test_provider_rows_to_card_fn_fallback(self):
        with mock.patch.object(content, "read_blob", return_value=b""):
            card = contacts._provider_rows_to_card(
                7, "", [{"_row_id": 1, "mimetype": contacts.MIME_PHONE,
                         "data1": "13900139000", "data2": "1"}], {})
        self.assertEqual(card["fn"], "13900139000")

    def test_fingerprints(self):
        fp1 = contacts._contact_fingerprint("  张三 ", ["138-0013-8000"])
        fp2 = contacts._contact_fingerprint("张三", ["13800138000"])
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(
            fp1, contacts._contact_fingerprint("张三", ["13900139000"]))
        # 号码顺序无关
        self.assertEqual(
            contacts._contact_fingerprint("x", ["1", "2"]),
            contacts._contact_fingerprint("x", ["2", "1"]))
        # 通话记录指纹：number 数字归一 + date/duration 字符串化
        self.assertEqual(
            contacts._calllog_fingerprint(
                {"number": "138 0013 8000", "date": 100, "duration": 5}),
            contacts._calllog_fingerprint(
                {"number": "13800138000", "date": "100", "duration": "5"}))

    def test_card_fingerprint_matches_parsed_card(self):
        text = contacts._build_vcard(
            "张三", ["张", "三", "", "", ""],
            [("TEL", {"TYPE": "CELL"}, "13800138000")])
        card = contacts._parse_vcard(text)[0]
        self.assertEqual(
            contacts._card_fingerprint(card),
            contacts._contact_fingerprint("张三", ["13800138000"]))


# ======================================================================
# 纯函数：列探测 / 值转换 / 分块插入
# ======================================================================

class ProbeAndInsertTests(unittest.TestCase):
    def test_probe_columns_keeps_nonempty_only(self):
        data = {"number": {1: "10086"}, "name": {}, "_id": {1: "1"}}
        with mock.patch.object(content, "query_col",
                               side_effect=lambda u, c, **kw: data.get(c, {})):
            found = contacts._probe_columns("content://call_log/calls",
                                            ["number", "name", "date"])
        self.assertEqual(list(found), ["number"])

    def test_probe_columns_swallows_errors(self):
        with mock.patch.object(content, "query_col",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(
                contacts._probe_columns("content://x", ["a"]), {})

    def test_column_exists_by_command_output(self):
        ok = SimpleNamespace(returncode=0, stdout="No result found.\n",
                             stderr="")
        bad = SimpleNamespace(returncode=1, stdout="",
                              stderr="Error while accessing provider: x")
        err0 = SimpleNamespace(returncode=0, stdout="",
                               stderr="Error while accessing provider: y")
        with mock.patch.object(contacts.adb, "run_adb", return_value=ok):
            self.assertTrue(contacts._column_exists("content://x", "number"))
        with mock.patch.object(contacts.adb, "run_adb", return_value=bad):
            self.assertFalse(contacts._column_exists("content://x", "nope"))
        # 错误文本即使 exit=0 也判为列不存在
        with mock.patch.object(contacts.adb, "run_adb", return_value=err0):
            self.assertFalse(contacts._column_exists("content://x", "nope"))

    def test_coerce_calllog_value(self):
        self.assertEqual(contacts._coerce_calllog_value("date", "1700000000000"),
                         1700000000000)
        self.assertEqual(
            contacts._coerce_calllog_value("geocoded_latitude", "1.5"), 1.5)
        self.assertEqual(contacts._coerce_calllog_value("number", "10086"),
                         "10086")
        self.assertEqual(contacts._coerce_calllog_value("date", "abc"), "abc")
        self.assertEqual(contacts._coerce_calllog_value("date", ""), "")
        self.assertEqual(contacts._coerce_calllog_value("date", 42), 42)

    def test_insert_rows_chunked_falls_back_per_row(self):
        inserted = []

        def ok_insert(uri, values, type_overrides=None):
            inserted.append(values)

        with mock.patch.object(content, "insert_batch",
                               side_effect=RuntimeError("batch boom")), \
             mock.patch.object(content, "insert", side_effect=ok_insert):
            ok = contacts._insert_rows_chunked(
                "content://x", [{"a": 1}, {"a": 2}], "测试", chunk=1)
        self.assertEqual(ok, 2)
        self.assertEqual(inserted, [{"a": 1}, {"a": 2}])

    def test_insert_rows_chunked_counts_failures(self):
        def bad_insert(uri, values, type_overrides=None):
            raise RuntimeError("row boom")

        with mock.patch.object(content, "insert_batch",
                               side_effect=RuntimeError("batch boom")), \
             mock.patch.object(content, "insert", side_effect=bad_insert):
            ok = contacts._insert_rows_chunked(
                "content://x", [{"a": 1}, {"a": 2}], "测试")
        self.assertEqual(ok, 0)


# ======================================================================
# fake Provider（内存表，模拟 content.* 的读写语义）
# ======================================================================

class FakeProvider:
    """按 URI 路由到内存表；列不存在/表为空时 query_col 返回 {}。"""

    def __init__(self):
        self.tables = {"raw_contacts": {}, "data": {}, "groups": {},
                       "calls": {}}
        self.photos: dict = {}
        self.next_id = 1

    def seed_next_id(self):
        maxima = [max(t) for t in self.tables.values() if t]
        self.next_id = max(maxima + [0]) + 1

    @staticmethod
    def _table(uri: str) -> str:
        if uri.startswith("content://call_log"):
            return "calls"
        if "/raw_contacts" in uri:
            return "raw_contacts"
        if uri.rstrip("/").endswith("/groups"):
            return "groups"
        if "/data" in uri:
            return "data"
        if uri.rstrip("/").endswith("/contacts"):
            return "raw_contacts"
        raise AssertionError(f"未知 URI: {uri}")

    @staticmethod
    def _apply_where(rows: dict, where) -> dict:
        if not where:
            return rows
        where = where.strip()
        m = re.fullmatch(r"_id>(\d+)", where)
        if m:
            return {k: v for k, v in rows.items() if k > int(m.group(1))}
        if where == "1=1":
            return dict(rows)
        raise AssertionError(f"fake 不支持 query where: {where}")

    def query_col(self, uri, col, where=None, sort=None, check=True):
        table = self.tables[self._table(uri)]
        if not table:
            return {}
        known = {"_id"}
        for row in table.values():
            known.update(k for k in row)
        if col not in known:
            return {}                       # 列不存在 → {}（与真实 content 一致）
        rows = self._apply_where(dict(table), where)
        out = {}
        for rid, row in rows.items():
            val = rid if col == "_id" else row.get(col, "")
            out[rid] = "" if val is None else str(val)
        return out

    def query_ids(self, uri, where=None, sort=None):
        table = self.tables[self._table(uri)]
        return sorted(self._apply_where(dict(table), where))

    def insert(self, uri, values, type_overrides=None):
        tname = self._table(uri)
        rid = self.next_id
        self.next_id += 1
        self.tables[tname][rid] = dict(values)
        return None

    def insert_batch(self, uri, rows, batch_bytes=None, type_overrides=None,
                     on_batch=None):
        for row in rows:
            self.insert(uri, row)
        return 1

    def delete_where(self, uri, where):
        table_name = self._table(uri)
        table = self.tables[table_name]
        where = where.strip()
        if where == "1=1":
            removed = list(table)
            table.clear()
        else:
            m = re.fullmatch(r"_id>(\d+)", where)
            if m:
                thr = int(m.group(1))
                removed = [k for k in table if k > thr]
            else:
                m = re.fullmatch(r"_id=(\d+)", where)
                if not m:
                    raise AssertionError(f"fake 不支持 delete where: {where}")
                removed = [int(m.group(1))] if int(m.group(1)) in table else []
            for rid in removed:
                table.pop(rid, None)
        # 模拟 Provider 级联：raw_contacts 删除时其 data 行一并删除
        if table_name == "raw_contacts" and removed:
            data = self.tables["data"]
            for did, row in list(data.items()):
                if row.get("raw_contact_id") in removed:
                    del data[did]

    def read_blob(self, uri):
        return self.photos.get(int(uri.rsplit("/", 1)[1]), b"")

    def write_blob(self, uri, data):
        self.photos[int(uri.rsplit("/", 1)[1])] = bytes(data)


# -------------------------- 源/目标数据集 --------------------------

def build_source_fake() -> FakeProvider:
    """源设备：2 个联系人（结构化姓名/电话/邮箱/备注/群组/头像）、1 个群组、2 条通话。"""
    fake = FakeProvider()
    fake.tables["groups"] = {
        10: {"title": "朋友", "deleted": "0"},
        11: {"title": "废弃组", "deleted": "1"},
    }
    fake.tables["raw_contacts"] = {
        1: {"display_name": "张三", "deleted": "0"},
        2: {"display_name": "李四", "deleted": "0"},
        3: {"display_name": "已删除", "deleted": "1"},
    }
    fake.tables["data"] = {
        100: {"mimetype": contacts.MIME_NAME, "raw_contact_id": 1,
              "data1": "", "data2": "", "data3": "三", "data4": "张",
              "data5": ""},
        101: {"mimetype": contacts.MIME_PHONE, "raw_contact_id": 1,
              "data1": "13800138000", "data2": "2"},
        102: {"mimetype": contacts.MIME_EMAIL, "raw_contact_id": 1,
              "data1": "zhang@example.com", "data2": "1"},
        103: {"mimetype": contacts.MIME_NOTE, "raw_contact_id": 1,
              "data1": "备注,含逗号;含分号"},
        104: {"mimetype": contacts.MIME_GROUP_MEMBERSHIP,
              "raw_contact_id": 1, "data1": "10"},
        105: {"mimetype": contacts.MIME_PHOTO, "raw_contact_id": 1},
        106: {"mimetype": contacts.MIME_PHONE, "raw_contact_id": 2,
              "data1": "13900139000", "data2": "17"},
        107: {"mimetype": contacts.MIME_ORG, "raw_contact_id": 2,
              "data1": "ACME", "data2": "研发部", "data3": "工程师"},
        108: {"mimetype": contacts.MIME_PHONE, "raw_contact_id": 3,
              "data1": "13700000000", "data2": "1"},   # 已删除联系人的行
    }
    fake.photos[105] = b"\xff\xd8" + bytes(range(256))
    fake.tables["calls"] = {
        200: {"number": "10086", "date": 1700000000000, "duration": 60,
              "type": 3, "countryiso": "CN"},
        201: {"number": "13800138000", "date": 1700000001000, "duration": 12,
              "type": 1, "countryiso": "CN"},
    }
    fake.seed_next_id()
    return fake


def build_target_fake() -> FakeProvider:
    """目标设备：张三（与源指纹相同）、王五、一个群组、2 条通话（1 条与源重合）。"""
    fake = FakeProvider()
    fake.tables["groups"] = {60: {"title": "家人", "deleted": "0"}}
    fake.tables["raw_contacts"] = {
        50: {"display_name": "张三", "deleted": "0"},
        51: {"display_name": "王五", "deleted": "0"},
    }
    fake.tables["data"] = {
        500: {"mimetype": contacts.MIME_PHONE, "raw_contact_id": 50,
              "data1": "13800138000", "data2": "2"},
        501: {"mimetype": contacts.MIME_PHONE, "raw_contact_id": 51,
              "data1": "13600136000", "data2": "2"},
    }
    fake.tables["calls"] = {
        300: {"number": "10086", "date": 1700000000000, "duration": 60,
              "type": 3, "countryiso": "CN"},
        301: {"number": "10099", "date": 1700000005000, "duration": 5,
              "type": 2, "countryiso": "CN"},
    }
    fake.seed_next_id()
    return fake


# -------------------------- patch 辅助 --------------------------

def _patch_ui(stack: ExitStack):
    for name in ("progress_start", "progress_done", "show_warning",
                 "show_error"):
        stack.enter_context(mock.patch.object(ui, name))


def _patch_content(stack: ExitStack, fake: FakeProvider):
    for name in ("query_col", "query_ids", "insert", "insert_batch",
                 "delete_where", "read_blob", "write_blob"):
        stack.enter_context(mock.patch.object(content, name,
                                              side_effect=getattr(fake, name)))


def _patch_device(stack: ExitStack, *, package_exists: bool = True):
    stack.enter_context(mock.patch.object(contacts, "_stop_provider"))
    stack.enter_context(mock.patch.object(contacts, "_package_exists",
                                          return_value=package_exists))
    stack.enter_context(mock.patch.object(contacts.time, "sleep"))
    stack.enter_context(mock.patch.object(
        contacts.adb, "getprop",
        side_effect=lambda name: {
            "ro.build.version.release": "14",
            "ro.build.version.sdk": "34",
            "ro.build.fingerprint": "fp/test",
            "ro.product.brand": "TestBrand",
            "ro.product.model": "TestModel",
        }.get(name, "?")))


def _non_deleted(fake: FakeProvider, table: str) -> dict:
    rows = fake.tables[table]
    return {rid: r for rid, r in rows.items()
            if str(r.get("deleted", "0")) != "1"}


def _raw_id_with_phone(fake: FakeProvider, number: str):
    for row in fake.tables["data"].values():
        if (row.get("mimetype") == contacts.MIME_PHONE
                and row.get("data1") == number):
            return row.get("raw_contact_id")
    return None


# ======================================================================
# 备份（fake Provider）
# ======================================================================

class BackupProviderTests(unittest.TestCase):
    def _run_backup(self, fake, *, read_blob=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dest = Path(tmp.name)
        with ExitStack() as stack:
            _patch_ui(stack)
            _patch_device(stack)
            _patch_content(stack, fake)
            if read_blob is not None:
                stack.enter_context(mock.patch.object(
                    content, "read_blob", side_effect=read_blob))
            contacts.backup(dest)
        return dest

    def test_backup_writes_vcf_calllog_manifest(self):
        fake = build_source_fake()
        dest = self._run_backup(fake)

        manifest = json.loads(
            (dest / "contacts/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["channel"], "provider")
        self.assertEqual(manifest["format_version"], 1)
        self.assertEqual(manifest["counts"],
                         {"contacts": 2, "groups": 1, "calllog": 2})
        self.assertEqual(manifest["files"],
                         ["manifest.json", "contacts.vcf", "calllog.jsonl"])
        self.assertEqual(manifest["groups"], ["朋友"])
        self.assertEqual(manifest["source_device"]["model"], "TestModel")
        # 探测到的列 = 候选中目标表真实存在的列（"name" 等不存在 → 不在内）
        self.assertEqual(
            manifest["calllog_columns"],
            ["_id", "number", "date", "duration", "type", "countryiso"])
        self.assertEqual(manifest["photos_exported"], 1)
        self.assertEqual(manifest["photos_skipped"], 0)

        vcf = (dest / "contacts/contacts.vcf").read_bytes()
        self.assertNotIn(b"\n", vcf.replace(b"\r\n", b""))   # 纯 CRLF
        text = vcf.decode("utf-8")
        cards = contacts._parse_vcard(text)
        self.assertEqual([c["fn"] for c in cards], ["张三", "李四"])
        zhang = cards[0]
        self.assertEqual(zhang["n"], ["张", "三", "", "", ""])
        self.assertEqual(zhang["categories"], ["朋友"])
        self.assertEqual(zhang["photo"], fake.photos[105])
        tels = [contacts._vcard_unescape(v)
                for n, _p, v in zhang["props"] if n == "TEL"]
        self.assertEqual(tels, ["13800138000"])
        # 已删除联系人/群组不导出
        self.assertNotIn("13700000000", text)
        self.assertNotIn("废弃组", text)
        self.assertNotIn("已删除", text)

        # calllog.jsonl 每行一个对象，数值列已转类型
        lines = [json.loads(ln) for ln in
                 (dest / "contacts/calllog.jsonl").read_text(
                     encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["number"], "10086")
        self.assertIsInstance(lines[0]["date"], int)
        self.assertIsInstance(lines[0]["duration"], int)

    def test_backup_skips_photo_and_warns(self):
        fake = build_source_fake()
        dest = self._run_backup(fake, read_blob=lambda uri: b"")
        manifest = json.loads(
            (dest / "contacts/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["photos_skipped"], 1)
        self.assertEqual(manifest["photos_exported"], 0)
        text = (dest / "contacts/contacts.vcf").read_text(encoding="utf-8")
        self.assertNotIn("PHOTO;", text)

    def test_backup_probe_keeps_only_existing_columns(self):
        fake = build_source_fake()
        with ExitStack() as stack:
            _patch_ui(stack)
            _patch_device(stack)
            _patch_content(stack, fake)
            columns, rows = contacts._export_calllog()
        self.assertEqual(columns,
                         ["_id", "number", "date", "duration", "type",
                          "countryiso"])
        self.assertEqual(len(rows), 2)
        self.assertNotIn("name", columns)


# ======================================================================
# 恢复（fake Provider）
# ======================================================================

class RestoreProviderTests(unittest.TestCase):
    def _prepare(self) -> tuple:
        """跑一次真实 backup 生成备份目录，返回 (dest, source_fake)。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dest = Path(tmp.name)
        source = build_source_fake()
        with ExitStack() as stack:
            _patch_ui(stack)
            _patch_device(stack)
            _patch_content(stack, source)
            contacts.backup(dest)
        return dest, source

    def _restore(self, dest, fake, mode="merge", **patches):
        with ExitStack() as stack:
            _patch_ui(stack)
            _patch_device(stack)
            _patch_content(stack, fake)
            stack.enter_context(mock.patch.object(ui, "restore_mode",
                                                  return_value=mode))
            stack.enter_context(mock.patch.object(
                contacts.adb, "run_adb",
                return_value=SimpleNamespace(returncode=0,
                                             stdout="No result found.\n",
                                             stderr="")))
            for target, kwargs in patches.items():
                stack.enter_context(mock.patch(target, **kwargs))
            contacts.restore(dest)

    def test_restore_merge_dedups_and_creates_group(self):
        dest, _source = self._prepare()
        fake = build_target_fake()
        self._restore(dest, fake, mode="merge")

        # 张三指纹命中 → 跳过；李四新增；王五保留
        rows = _non_deleted(fake, "raw_contacts")
        self.assertEqual(len(rows), 3)
        self.assertIn(50, rows)
        self.assertIn(51, rows)
        li_id = _raw_id_with_phone(fake, "13900139000")
        self.assertIsNotNone(li_id)
        # data2=17（WORK,CELL）→ 导入为 17（token 往返）
        phone_row = next(r for r in fake.tables["data"].values()
                         if r.get("mimetype") == contacts.MIME_PHONE
                         and r.get("data1") == "13900139000")
        self.assertEqual(phone_row["data2"], 17)
        self.assertEqual(phone_row["raw_contact_id"], li_id)
        # 群组「朋友」按 manifest 新建（家人保留）；张三被跳过 → 暂无成员行
        self.assertEqual([r["title"] for r in fake.tables["groups"].values()],
                         ["家人", "朋友"])
        # 通话记录：1 条命中去重，1 条新增 → 3 行 ≥ 导出 2（自检通过）
        self.assertEqual(len(fake.tables["calls"]), 3)

    def test_restore_replace_wipes_then_imports(self):
        dest, source = self._prepare()
        fake = build_target_fake()
        self._restore(dest, fake, mode="replace")

        # 只剩源备份的 2 个联系人（王五被清掉）
        self.assertEqual(len(_non_deleted(fake, "raw_contacts")), 2)
        zhang_id = _raw_id_with_phone(fake, "13800138000")
        self.assertIsNotNone(zhang_id)
        self.assertIsNotNone(_raw_id_with_phone(fake, "13900139000"))
        self.assertIsNone(_raw_id_with_phone(fake, "13600136000"))
        # 通话记录 = 源的 2 条
        self.assertEqual(len(fake.tables["calls"]), 2)
        # 群组保留目标端的并新增源的
        titles = sorted(r["title"] for r in fake.tables["groups"].values())
        self.assertEqual(titles, ["家人", "朋友"])
        friend_id = next(rid for rid, r in fake.tables["groups"].items()
                         if r["title"] == "朋友")
        # 群组成员关系指向新组与张三
        member = next(r for r in fake.tables["data"].values()
                      if r.get("mimetype") == contacts.MIME_GROUP_MEMBERSHIP)
        self.assertEqual(member["data1"], friend_id)
        self.assertEqual(member["raw_contact_id"], zhang_id)
        # 头像经 write_blob 写回
        self.assertIn(source.photos[105], fake.photos.values())
        # 备注原文往返（逗号/分号）
        note = next(r for r in fake.tables["data"].values()
                    if r.get("mimetype") == contacts.MIME_NOTE)
        self.assertEqual(note["data1"], "备注,含逗号;含分号")
        # 结构化姓名往返
        name_row = next(r for r in fake.tables["data"].values()
                        if r.get("mimetype") == contacts.MIME_NAME
                        and r.get("data4") == "张")
        self.assertEqual(name_row["data3"], "三")
        # ORG 往返
        org = next(r for r in fake.tables["data"].values()
                   if r.get("mimetype") == contacts.MIME_ORG)
        self.assertEqual((org["data1"], org["data2"], org["data3"]),
                         ("ACME", "研发部", "工程师"))

    def test_restore_failure_rolls_back_by_anchor(self):
        dest, _source = self._prepare()
        fake = build_target_fake()
        real_insert = fake.insert
        raw_calls = {"n": 0}

        def flaky_insert(uri, values, type_overrides=None):
            if uri == contacts.RAW_CONTACTS_URI:
                raw_calls["n"] += 1
                if raw_calls["n"] >= 2:      # 第 1 次是写预检，第 2 次是导入
                    raise RuntimeError("boom")
            return real_insert(uri, values, type_overrides)

        with self.assertRaisesRegex(RuntimeError, "boom"):
            self._restore(dest, fake, mode="merge",
                          **{"android_backup.content.insert":
                             {"side_effect": flaky_insert}})
        # 目标端回到恢复前状态：原联系人保留、导入期间新建的群组被回滚
        self.assertEqual(set(fake.tables["raw_contacts"]), {50, 51})
        self.assertEqual(set(fake.tables["groups"]), {60})
        self.assertEqual(len(fake.tables["calls"]), 2)

    def test_restore_calllog_missing_column_warns_and_skips(self):
        dest, _source = self._prepare()
        fake = build_target_fake()
        with mock.patch.object(contacts, "_column_exists",
                               side_effect=lambda uri, col:
                               col != "countryiso"):
            self._restore(dest, fake, mode="replace")
        # countryiso 被跳过，其余列照常导入
        self.assertEqual(len(fake.tables["calls"]), 2)
        for row in fake.tables["calls"].values():
            self.assertNotIn("countryiso", row)

    def test_restore_dispatches_to_legacy_for_old_channel(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "contacts").mkdir()
        (root / "contacts/manifest.json").write_text(
            json.dumps({"tar_file": "contacts_databases.tar"}),
            encoding="utf-8")
        with mock.patch.object(contacts, "_legacy_restore") as legacy:
            contacts.restore(root)
        legacy.assert_called_once_with(root)

    def test_restore_rejects_unknown_format_version(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "contacts").mkdir()
        (root / "contacts/manifest.json").write_text(
            json.dumps({"channel": "provider", "format_version": 99}),
            encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "format_version"):
            contacts.restore(root)

    def test_restore_missing_manifest_raises(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "contacts").mkdir()
        with self.assertRaises(FileNotFoundError):
            contacts.restore(root)

    def test_item_files_match_contract(self):
        self.assertEqual(contacts.ITEM["id"], "contacts")
        self.assertEqual(contacts.ITEM["files"],
                         ["contacts/manifest.json", "contacts/contacts.vcf",
                          "contacts/calllog.jsonl"])


if __name__ == "__main__":
    unittest.main()
