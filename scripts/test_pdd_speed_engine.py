#!/usr/bin/env python3
"""Deterministic unit tests for pddauto v3.6 high-throughput PDD ADB, warm OCR, dedup/reuse, and H5 parser."""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from lib.adb_pdd import PddPhone, decode_raw_screencap
from lib.cdp_pdd_h5 import parse_pdd_raw_data
import step2_pdd_search


class _MockPhone(PddPhone):
    """Lightweight offline PddPhone double that counts every ocr_frame() call without touching ADB."""

    def __init__(self, tmp: Path):
        self.adb = "adb"
        self.ocr_bin = "mac_ocr"
        self.device = "MOCK"
        self.tmp_dir = tmp
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.frame_path = self.tmp_dir / "frame.jpg"
        self.frame_png = self.frame_path
        self.last_frame_img = Image.new("RGB", (1216, 2640), (240, 240, 240))
        self._use_raw_screencap = True
        self._daemon_supported = False
        self._ocr_proc = None
        self._last_wakeup = 0.0
        self.screen_w, self.screen_h = 1216, 2640
        self.ocr_calls = 0
        self.taps = []
        self.swipes = 0
        self.backs = 0
        self.ocr_script = []
        self.activity_script = []

    def shell(self, *args, timeout: float = 15.0) -> str:
        return ""

    def go(self, url: str) -> str:
        return ""

    def tap(self, x: float, y: float) -> None:
        self.taps.append((x, y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 260) -> None:
        self.swipes += 1

    def back(self) -> None:
        self.backs += 1

    def inspect_pdd_activity(self):
        if self.activity_script:
            return self.activity_script.pop(0)
        return None, True

    def ocr_frame(self, save_jpg=None):
        self.ocr_calls += 1
        if self.ocr_script:
            return self.ocr_script.pop(0)
        return []


class TestPddSpeedEngine(unittest.TestCase):
    def test_decode_raw_screencap_16byte_and_12byte_headers(self):
        w, h = 32, 48
        px = bytes([10, 20, 30, 255]) * (w * h)
        buf16 = struct.pack("<IIII", w, h, 1, 0) + px
        im16 = decode_raw_screencap(buf16)
        self.assertIsNotNone(im16)
        self.assertEqual(im16.size, (w, h))
        self.assertEqual(im16.getpixel((0, 0)), (10, 20, 30))

        buf12 = struct.pack("<III", w, h, 2) + px
        im12 = decode_raw_screencap(buf12)
        self.assertIsNotNone(im12)
        self.assertEqual(im12.size, (w, h))

        # Unsupported format -> returns None so caller falls back to screencap -p
        bad_fmt = struct.pack("<IIII", w, h, 4, 0) + px
        self.assertIsNone(decode_raw_screencap(bad_fmt))
        self.assertIsNone(decode_raw_screencap(b"short"))

    def test_capture_detail_reuses_det_and_skips_short_drawer_swipe(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            phone = _MockPhone(tmp)
            det = [
                (400, 1400, "可口可乐 330ml*12罐"),
                (900, 2400, "¥22.9 发起拼单"),
            ]
            # Short SKU drawer: only 2 lines, all above y=1800 -> should NOT swipe
            phone.ocr_script = [
                [(300, 1200, "已选: 12罐整箱"), (300, 1500, "12罐整箱"), (900, 2400, "确认下单")],
            ]
            with mock.patch("lib.adb_pdd.time.sleep"):
                det_lines, sku_lines = phone._capture_detail_and_sku(tmp, "hero.jpg", det=det)
            # Zero duplicate detail OCR: only 1 OCR call (for the SKU drawer itself)!
            self.assertEqual(phone.ocr_calls, 1)
            self.assertEqual(phone.swipes, 0)
            self.assertTrue((tmp / "hero.jpg").is_file())
            self.assertIn("可口可乐 330ml*12罐", det_lines)
            self.assertIn("12罐整箱", sku_lines)

    def test_smart_kw_skips_duplicate_gid_with_zero_ocr(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            phone = _MockPhone(tmp)
            # 1 search load OCR, then card0 detail + drawer; card1 has same gid -> 0 OCR; card2 new gid -> detail + drawer
            phone.ocr_script = [
                [(400, 500, "销量"), (700, 500, "价格")],  # search loaded
                [(400, 1400, "商品A"), (900, 2400, "¥12.5 拼单")],  # card0 detail
                [(300, 1200, "已选: 1盒"), (300, 1500, "1盒")],  # card0 drawer (short)
                [(400, 1400, "商品B"), (900, 2400, "¥15.9 拼单")],  # card2 detail
                [(300, 1200, "已选: 2盒"), (300, 1500, "2盒")],  # card2 drawer (short)
            ]
            phone.activity_script = [
                ("111111111111", False),  # tap pt0 -> gid A
                (None, True),             # pt1 _ensure_back_on_search -> already back!
                ("111111111111", False),  # tap pt1 -> duplicate gid A! skipped with 0 OCR
                (None, True),             # pt2 _ensure_back_on_search -> already back!
                ("222222222222", False),  # tap pt2 -> gid B
            ]
            with mock.patch("lib.adb_pdd.time.sleep"):
                res = phone.smart_kw_search("可口可乐", tmp, "R1", max_cards=2, sort_sales=True)
            self.assertFalse(res["blocked"])
            self.assertEqual([c["gid"] for c in res["cands"]], ["111111111111", "222222222222"])
            # Total OCR calls for 2 full cards + 1 duplicate skip = ONLY 5 calls (old engine took 11-16!)
            self.assertEqual(phone.ocr_calls, 5)

    def test_screen_locked_aborts_immediately(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            phone = _MockPhone(tmp)
            phone.is_screen_locked = lambda: True  # type: ignore[method-assign]
            res = phone.smart_kw_search("可口可乐", tmp, "R1", max_cards=2)
            self.assertEqual(res.get("err"), "screen_locked")
            self.assertEqual(res.get("cands"), [])
            self.assertEqual(phone.ocr_calls, 0)

    def test_smart_kw_halts_immediately_on_risk_block(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            phone = _MockPhone(tmp)
            phone.ocr_script = [
                [(400, 500, "销量")],
                [(500, 900, "请完成验证以继续访问")],  # unexpected non-goods page -> risk!
            ]
            phone.activity_script = [
                (None, False), (None, False), (None, False),  # _wait_for_card_goods_id -> neither gid nor search
            ]
            with mock.patch("lib.adb_pdd.time.sleep"):
                res = phone.smart_kw_search("可口可乐", tmp, "R1", max_cards=2)
            self.assertTrue(res["blocked"])
            self.assertEqual(res["cands"], [])

    def test_parse_pdd_raw_data_verbatim_skus(self):
        raw = {
            "goodsID": "660888771938",
            "goodsName": "自由点益生菌安睡裤",
            "minGroupPrice": "19.90",
            "minNormalPrice": "25.90",
            "sideSalesTip": "已拼10万+件",
            "groupID": "998877",
            "thumbUrl": "https://img.pddpic.com/a.jpg",
            "coupons": ["店铺满20减2"],
            "skus": [
                {
                    "skuID": "123456789",
                    "groupPrice": "19.9",
                    "normalPrice": "25.9",
                    "quantity": 500,
                    "thumbUrl": "https://img.pddpic.com/s1.jpg",
                    "specs": [
                        {"spec_key": "型号", "spec_value": "M-L码"},
                        {"spec_key": "包装", "spec_value": "4片*3包【共12片】"},
                    ],
                }
            ],
        }
        parsed = parse_pdd_raw_data(raw, "660888771938")
        self.assertEqual(parsed["gid"], "660888771938")
        self.assertEqual(parsed["min_group_price"], 19.9)
        self.assertEqual(len(parsed["skus"]), 1)
        sku = parsed["skus"][0]
        self.assertEqual(sku["spec"], "M-L码; 4片*3包【共12片】")
        self.assertEqual(sku["stock"], 500)
        self.assertIn("order_checkout.html", sku["checkout_url"])
        self.assertIn("sku_id=123456789", sku["checkout_url"])
        self.assertNotIn("group_id=", sku["checkout_url"])

        # v3.7: match_spec_to_sku verbatim + normalized + multi-part matching
        from lib.cdp_pdd_h5 import match_spec_to_sku
        matched, kind = match_spec_to_sku("M-L码; 4片*3包【共12片】", parsed["skus"])
        self.assertIsNotNone(matched)
        self.assertEqual(kind, "exact")
        self.assertEqual(matched["sku_id"], "123456789")
        matched2, kind2 = match_spec_to_sku("4片*3包【共12片】; M-L码", parsed["skus"])
        self.assertIsNotNone(matched2)
        self.assertEqual(matched2["sku_id"], "123456789")

    def test_step2_dedup_and_reuse_from(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            jobs_f = tmp / "jobs.json"
            jobs_f.write_text(
                json.dumps(
                    [
                        {"row": 1, "kw": "自由点 益生菌 卫生巾", "max_cards": 2, "sort_sales": True},
                        {"row": 2, "kw": "自由点   益生菌 卫生巾", "max_cards": 2, "sort_sales": True},  # auto dedup!
                        {"row": 3, "kw": "自由点 益生菌 夜用", "reuse_from": 1},  # explicit reuse_from!
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            calls = []

            class _FakePhone:
                device = "FAKE"
                screen_w = 1216
                screen_h = 2640

                def __init__(self, *a, **kw):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

                def smart_kw_search(self, kw, out_dir, tag, max_cards=2, sort_sales=True):
                    calls.append((tag, kw, max_cards, sort_sales))
                    return {
                        "mode": "smart_kw",
                        "keyword": kw,
                        "blocked": False,
                        "cands": [{"idx": 0, "gid": "660888771938", "hero": str(out_dir / f"{tag}_k0.jpg"), "detail": [], "sku": []}],
                    }

            with (
                mock.patch.object(step2_pdd_search, "PddPhone", _FakePhone),
                mock.patch.object(step2_pdd_search.time, "sleep"),
                mock.patch.object(
                    sys,
                    "argv",
                    ["step2_pdd_search.py", "--workdir", str(tmp), "--mode", "smart-kw", "--jobs-file", str(jobs_f)],
                ),
            ):
                rc = step2_pdd_search.main()

            self.assertEqual(rc, 0)
            # Only R1 actually touched the phone! R2 deduped, R3 reused!
            self.assertEqual(len(calls), 1)
            r1 = json.loads((tmp / "pdd_kw" / "R1.json").read_text(encoding="utf-8"))
            r2 = json.loads((tmp / "pdd_kw" / "R2.json").read_text(encoding="utf-8"))
            r3 = json.loads((tmp / "pdd_kw" / "R3.json").read_text(encoding="utf-8"))
            self.assertEqual(r1["row"], 1)
            self.assertEqual(r2["row"], 2)
            self.assertEqual(r2["reused_from"], 1)
            self.assertEqual(r3["row"], 3)
            self.assertEqual(r3["reused_from"], 1)
            self.assertEqual(r3["cands"][0]["gid"], "660888771938")

    def test_step2_batch_inspect_sku_single_session(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            jobs_f = tmp / "inspect_jobs.json"
            jobs_f.write_text(
                json.dumps(
                    [
                        {"gid": "660888771938", "taps": ["M-L码"], "tag": "R01"},
                        {"gid": "659419354955", "taps": "日用,夜用", "tag": "R02"},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            init_count = 0
            inspected = []

            class _FakePhone:
                device = "FAKE"
                screen_w = 1216
                screen_h = 2640

                def __init__(self, *a, **kw):
                    nonlocal init_count
                    init_count += 1

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

                def inspect_goods_skus(self, gid, taps, out_dir, tag):
                    inspected.append((gid, taps, tag))
                    return {"gid": gid, "blocked": False, "detail": [], "snaps": [{"label": "initial", "lines": ["¥19.9"]}]}

            with (
                mock.patch.object(step2_pdd_search, "PddPhone", _FakePhone),
                mock.patch.object(step2_pdd_search.time, "sleep"),
                mock.patch.object(
                    sys,
                    "argv",
                    ["step2_pdd_search.py", "--workdir", str(tmp), "--mode", "inspect-sku", "--jobs-file", str(jobs_f)],
                ),
            ):
                rc = step2_pdd_search.main()

            self.assertEqual(rc, 0)
            self.assertEqual(init_count, 1)  # Single warm phone session for entire batch!
            self.assertEqual(inspected, [("660888771938", ["M-L码"], "R01"), ("659419354955", ["日用", "夜用"], "R02")])
            self.assertTrue((tmp / "pdd_inspect" / "R01_660888771938.json").is_file())
            self.assertTrue((tmp / "pdd_inspect" / "R02_659419354955.json").is_file())


if __name__ == "__main__":
    unittest.main()
