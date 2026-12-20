"""content.insert_batch 对账逻辑、解析与 sms 纯函数的离线单测（不触设备）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_backup import content, sms


class ParseTests(unittest.TestCase):
    def test_id_grounded_pair(self):
        out = ("Row: 0 _id=1, hello, world = 'x'\n第二行\n"
               "Row: 1 _id=2, plain\n")
        got = content._parse_id_grounded(out, "body")
        self.assertEqual(got, {1: "hello, world = 'x'\n第二行", 2: "plain"})

    def test_col_prefix_stripped(self):
        got = content._parse_id_grounded("Row: 0 _id=7, body=body=以列名开头",
                                         "body")
        self.assertEqual(got, {7: "body=以列名开头"})

    def test_id_only_projection(self):
        got = content._parse_id_grounded("Row: 0 _id=42\nRow: 1 _id=43",
                                         "_id")
        self.assertEqual(got, {42: "42", 43: "43"})

    def test_null_text(self):
        got = content._parse_id_grounded("Row: 0 _id=5, body=null", "body")
        self.assertEqual(got, {5: ""})


class TypedRowTests(unittest.TestCase):
    def test_int_cast_and_null(self):
        row = {"date": "1775622322702", "read": "", "body": "hi",
               "person": None, "status": "abc", "thread_id": 42}
        out = sms._typed_row(row, sms.SMS_INT_COLS)
        self.assertEqual(out["date"], 1775622322702)
        self.assertIsNone(out["read"])
        self.assertIsNone(out["person"])
        self.assertIsNone(out["status"])
        self.assertEqual(out["body"], "hi")
        self.assertEqual(out["thread_id"], 42)

    def test_int_cols_from_manifest_and_fallback(self):
        self.assertEqual(sms._int_cols(None, {"a"}), {"a"})
        self.assertEqual(sms._int_cols({"date": "INTEGER", "body": "TEXT"},
                                       set()), {"date"})


class JsonlTests(unittest.TestCase):
    def test_roundtrip(self):
        rows = [{"a": 1, "b": "中文,含逗号\n换行"}, {"a": None, "b": ""}]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.jsonl"
            sms._jsonl_write(p, rows)
            self.assertEqual(sms._jsonl_read(p), rows)

    def test_missing_file(self):
        self.assertEqual(sms._jsonl_read(Path("/nonexistent/x.jsonl")), [])


class InsertBatchTests(unittest.TestCase):
    """用假的 _run/query_ids 模拟设备端落库，验证对账状态机。"""

    def _setup(self, first_batch_shortfall=0, retry_lands=True,
               retry_exit_nonzero=False):
        state = {"ids": [100], "calls": 0}

        def fake_run(cmd, check=True, **kw):
            state["calls"] += 1
            stmts = cmd.count("content insert")
            land = stmts
            if state["calls"] == 1 and first_batch_shortfall:
                land = stmts - first_batch_shortfall
            elif state["calls"] > 1 and not retry_lands:
                land = 0
            for _ in range(land):
                state["ids"].append(state["ids"][-1] + 1)
            if (stmts == 1 and land == 0 and retry_lands is False
                    and retry_exit_nonzero):
                raise content.adb.AdbError("insert failed")
            # 静默丢弃：exit=0 但无新行；正常：exit=0 且落库
            return mock.Mock(returncode=0, stdout="", stderr="")

        def fake_query_ids(uri, where=None, sort=None):
            if where and where.startswith("_id>"):
                n = int(where[4:])
                return [i for i in state["ids"] if i > n]
            return list(state["ids"])

        patchers = [
            mock.patch.object(content, "_run", side_effect=fake_run),
            mock.patch.object(content, "query_ids", side_effect=fake_query_ids),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        return state

    def test_all_success(self):
        self._setup()
        rows = [{"date": i, "body": f"b{i}"} for i in range(10)]
        got = content.insert_batch("content://sms/inbox", rows,
                                   batch_bytes=10 ** 9)
        self.assertEqual(got, 10)

    def test_shortfall_detected_and_healed_via_exists(self):
        state = self._setup(first_batch_shortfall=1)
        rows = [{"date": i, "body": f"b{i}"} for i in range(5)]
        missing = rows[-1]  # 假装最后一条被静默丢弃
        got = content.insert_batch("content://sms/inbox", rows,
                                   batch_bytes=10 ** 9,
                                   exists_check=lambda r: r is not missing)
        self.assertEqual(got, 5)
        # 落库总数 = 5（首轮 4 + 重试 1），无重复
        self.assertEqual(len(state["ids"]) - 1, 5)

    def test_silent_drop_without_exists_raises(self):
        self._setup(first_batch_shortfall=1)
        rows = [{"date": i} for i in range(5)]
        with self.assertRaisesRegex(RuntimeError, "仅落库|无法定位"):
            content.insert_batch("content://sms/inbox", rows,
                                 batch_bytes=10 ** 9)

    def test_retry_still_dropped_raises(self):
        # 首批缺 1 条，exists 报缺失，但重试（exit=0）仍不落库 → 抛错
        self._setup(first_batch_shortfall=1, retry_lands=False)
        rows = [{"date": i} for i in range(5)]
        missing = rows[-1]
        with self.assertRaisesRegex(RuntimeError, "拒绝或静默丢弃"):
            content.insert_batch("content://sms/inbox", rows,
                                 batch_bytes=10 ** 9,
                                 exists_check=lambda r: r is not missing)

    def test_retry_hard_fail_propagates(self):
        # 重试时 content 直接报错退出（非零）→ AdbError 原样上抛
        self._setup(first_batch_shortfall=1, retry_lands=False,
                    retry_exit_nonzero=True)
        rows = [{"date": i} for i in range(5)]
        missing = rows[-1]
        with self.assertRaises(content.adb.AdbError):
            content.insert_batch("content://sms/inbox", rows,
                                 batch_bytes=10 ** 9,
                                 exists_check=lambda r: r is not missing)

    def test_overcount_raises(self):
        state = self._setup()

        def flood_query(uri, where=None, sort=None):
            # 模拟并发写入：对账时冒出额外行
            return state["ids"] + [999, 1000]

        with mock.patch.object(content, "query_ids",
                               side_effect=flood_query):
            with self.assertRaisesRegex(RuntimeError, "并发写入"):
                content.insert_batch("content://sms/inbox",
                                     [{"date": 1}], batch_bytes=10 ** 9)


class SmsRestoreDispatchTests(unittest.TestCase):
    def test_provider_channel_dispatch_exists(self):
        import inspect
        src = inspect.getsource(sms.restore)
        self.assertIn('"provider"', src)
        self.assertIn("_legacy_restore", src)

    def test_item_files_updated(self):
        joined = " ".join(sms.ITEM["files"])
        self.assertIn("sms.jsonl", joined)
        self.assertNotIn("mmssms_databases.tar", joined)


if __name__ == "__main__":
    unittest.main()


class InsertBatchRefusedTests(unittest.TestCase):
    """被 OEM 去重拒绝的行不计入最终落库期望（演练 C 教训）。"""

    def _setup(self, shortfall):
        state = {"ids": [100], "calls": 0}

        def fake_run(cmd, check=True, **kw):
            state["calls"] += 1
            stmts = cmd.count("content insert")
            land = stmts - shortfall if state["calls"] == 1 else 0
            for _ in range(land):
                state["ids"].append(state["ids"][-1] + 1)
            return mock.Mock(returncode=0, stdout="", stderr="")

        def fake_query_ids(uri, where=None, sort=None):
            if where and where.startswith("_id>"):
                n = int(where[4:])
                return [i for i in state["ids"] if i > n]
            return list(state["ids"])

        for target in ("_run", "query_ids"):
            p = mock.patch.object(content, target,
                                  side_effect=(fake_run if target == "_run"
                                               else fake_query_ids))
            p.start()
            self.addCleanup(p.stop)
        return state

    def test_all_refused_passes_final_check(self):
        """批内2条被去重拒绝（重试仍不落库）→ 按跳过处理，不误报缺行。"""
        self._setup(shortfall=2)
        rows = [{"date": i} for i in range(8)]
        refused: list = []
        got = content.insert_batch(
            "content://sms/inbox", rows, batch_bytes=10 ** 9,
            exists_check=lambda r: r not in rows[6:],
            refused_as_skip=True, refused_out=refused)
        self.assertEqual(got, 8)          # 进度计数含被跳过行
        self.assertEqual(len(refused), 2)  # 两条被拒被记录
        self.assertEqual(len(refused), 2)

    def test_refused_without_flag_still_raises(self):
        self._setup(shortfall=2)
        rows = [{"date": i} for i in range(8)]
        with self.assertRaises(RuntimeError):
            content.insert_batch(
                "content://sms/inbox", rows, batch_bytes=10 ** 9,
                exists_check=lambda r: r not in rows[6:],
                refused_as_skip=False, refused_out=[])


class NullTextTests(unittest.TestCase):
    def test_uppercase_null_normalized(self):
        """nubia Android17 的 content 把 NULL 打印为大写（演练 B 实测）。"""
        for text in ("NULL", "null", "Null"):
            got = content._parse_id_grounded(f"Row: 0 _id=9, body={text}",
                                             "body")
            self.assertEqual(got[9], "", text)
        # 以 null 开头的真值不被误杀
        got3 = content._parse_id_grounded("Row: 0 _id=9, body=NULLish", "body")
        self.assertEqual(got3[9], "NULLish")
