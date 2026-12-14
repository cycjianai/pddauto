#!/usr/bin/env python3
"""Deterministic unit tests for pddauto v4.1 high-throughput PDD ADB, warm OCR, dedup/reuse, Likes-Primary checkout synthesis, H5 circuit breaker & rate-limit detection."""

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

    def test_favorite_and_unfavorite_goods_only_taps_bottom_left(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            phone = _MockPhone(tmp)
            # Decoy "收藏" near top & right-side Buy button MUST be ignored; only bottom-left (265, 2534) tapped
            phone.ocr_script = [
                [(265, 300, "收藏夹推荐"), (900, 2534, "收藏立减 ¥9.9 发起拼单"), (265, 2534, "收藏")],
                [(265, 2534, "已收藏"), (900, 2534, "发起拼单")],
            ]
            phone.activity_script = [("976578205665", False)]
            with mock.patch("lib.adb_pdd.time.sleep"):
                res = phone.favorite_goods("976578205665")
            self.assertTrue(res["ok"])
            self.assertTrue(res["toggled"])
            self.assertFalse(res["already_favorited"])
            self.assertEqual(phone.taps, [(265, 2534)])

            # Pre-existing favorite -> 0 taps, already_favorited=True, toggled=False
            phone.taps.clear()
            phone.ocr_script = [[(265, 2534, "已收藏"), (900, 2534, "发起拼单")]]
            phone.activity_script = [("976578205665", False)]
            with mock.patch("lib.adb_pdd.time.sleep"):
                res_pre = phone.favorite_goods("976578205665")
            self.assertTrue(res_pre["ok"])
            self.assertTrue(res_pre["already_favorited"])
            self.assertFalse(res_pre["toggled"])
            self.assertEqual(phone.taps, [])

            # Unfavorite cleanly toggles 已收藏 -> 收藏
            phone.ocr_script = [
                [(265, 2534, "已收藏")],
                [(265, 2534, "收藏")],
            ]
            phone.activity_script = [("976578205665", False)]
            with mock.patch("lib.adb_pdd.time.sleep"):
                res_unfav = phone.unfavorite_goods("976578205665")
            self.assertTrue(res_unfav["ok"])
            self.assertTrue(res_unfav["removed"])
            self.assertEqual(phone.taps, [(265, 2534)])

    def test_favorite_goods_detects_sold_out_or_deeplink_mask_immediately(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            phone = _MockPhone(tmp)
            phone.ocr_script = [
                [(608, 374, "商品已售罄，推荐以下相似商品"), (652, 568, "相似商品")],
            ]
            phone.activity_script = [("215721005840", False)]
            with mock.patch("lib.adb_pdd.time.sleep"):
                res = phone.favorite_goods("215721005840")
            self.assertFalse(res["ok"])
            self.assertFalse(res["blocked"])
            self.assertEqual(res["err"], "goods_sold_out_or_deeplink_masked")
            self.assertEqual(phone.ocr_calls, 1)
            self.assertEqual(phone.taps, [])

    def test_resolve_checkout_likes_primary_default_zero_goods_h5_hits(self):
        from lib.cdp_pdd_h5 import build_pdd_checkout_url, resolve_pdd_checkout_links

        likes_calls = []

        def forbidden_goods_h5(gids):
            raise AssertionError("Default v4.1 Likes-Primary MUST NOT touch web goods.html!")

        def fake_likes_primary(gids):
            likes_calls.append(list(gids))
            return {
                "logged_in": True,
                "blocked": False,
                "reason": "ok",
                "errors": {},
                "cleanup": {"removed": list(gids), "failed": [], "pre_existing_preserved": []},
                "items": {
                    "111000111": {
                        "gid": "111000111",
                        "hydrated_from": "likes_batch_checkout",
                        "skus": [
                            {
                                "sku_id": "999000111",
                                "spec": "500ml*6瓶",
                                "group_price": 19.9,
                                "stock": 100,
                                "checkout_url": build_pdd_checkout_url("111000111", "999000111"),
                            }
                        ],
                    }
                },
            }

        res = resolve_pdd_checkout_links(
            jobs=[{"row": 1, "gid": "111000111", "spec": "500ml*6瓶"}],
            plan_a_fetcher=forbidden_goods_h5,
            likes_fetcher=fake_likes_primary,
        )
        self.assertEqual(res["primary_plan"], "likes_primary")
        self.assertEqual(likes_calls, [["111000111"]])
        self.assertFalse(res["goods_fallback_triggered"])
        self.assertEqual(res["plan_a_gids"], [])
        self.assertEqual(len(res["resolved"]), 1)
        self.assertEqual(res["resolved"][0]["checkout_plan"], "likes_primary")
        self.assertEqual(res["resolved"][0]["sku_id"], "999000111")

    def test_resolve_checkout_likes_primary_opt_in_goods_fallback_only_for_failed(self):
        from lib.cdp_pdd_h5 import build_pdd_checkout_url, resolve_pdd_checkout_links

        call_order = []

        def fake_likes_primary(gids):
            call_order.append(("likes_primary", list(gids)))
            return {
                "logged_in": True,
                "blocked": False,
                "reason": "ok",
                "errors": {"222000222": "phone_favorite_failed:goods_sold_out_or_deeplink_masked"},
                "cleanup": {"removed": ["111000111"], "failed": [], "pre_existing_preserved": []},
                "items": {
                    "111000111": {
                        "gid": "111000111",
                        "hydrated_from": "likes_batch_checkout",
                        "skus": [
                            {
                                "sku_id": "9001",
                                "spec": "原味 10包",
                                "group_price": 12.5,
                                "stock": 50,
                                "checkout_url": build_pdd_checkout_url("111000111", "9001"),
                            }
                        ],
                    }
                },
            }

        def fake_goods_fallback(gids):
            call_order.append(("goods_fallback", list(gids)))
            return {
                "logged_in": True,
                "blocked": False,
                "reason": "ok",
                "errors": {},
                "items": {
                    "222000222": {
                        "gid": "222000222",
                        "hydrated_from": "batch_checkout",
                        "skus": [
                            {
                                "sku_id": "9002",
                                "spec": "草莓味 6盒",
                                "group_price": 24.8,
                                "stock": 80,
                                "checkout_url": build_pdd_checkout_url("222000222", "9002"),
                            }
                        ],
                    }
                },
            }

        # Without allow_goods_fallback -> goods.html NEVER runs
        res_no_fb = resolve_pdd_checkout_links(
            jobs=[
                {"row": 1, "gid": "111000111", "spec": "原味 10包"},
                {"row": 2, "gid": "222000222", "spec": "草莓味 6盒"},
            ],
            allow_goods_fallback=False,
            plan_a_fetcher=fake_goods_fallback,
            likes_fetcher=fake_likes_primary,
        )
        self.assertEqual(call_order, [("likes_primary", ["111000111", "222000222"])])
        self.assertFalse(res_no_fb["goods_fallback_triggered"])
        self.assertEqual(len(res_no_fb["resolved"]), 1)
        self.assertEqual(len(res_no_fb["unresolved"]), 1)

        # With explicit allow_goods_fallback=True -> goods.html runs ONLY for the 1 failed gid
        call_order.clear()
        res_fb = resolve_pdd_checkout_links(
            jobs=[
                {"row": 1, "gid": "111000111", "spec": "原味 10包"},
                {"row": 2, "gid": "222000222", "spec": "草莓味 6盒"},
            ],
            allow_goods_fallback=True,
            plan_a_fetcher=fake_goods_fallback,
            likes_fetcher=fake_likes_primary,
        )
        self.assertEqual(
            call_order,
            [("likes_primary", ["111000111", "222000222"]), ("goods_fallback", ["222000222"])],
        )
        self.assertTrue(res_fb["goods_fallback_triggered"])
        self.assertEqual(len(res_fb["resolved"]), 2)
        plans_by_row = {r["row"]: r["checkout_plan"] for r in res_fb["resolved"]}
        self.assertEqual(plans_by_row, {1: "likes_primary", 2: "goods_h5_fallback"})

    def test_fetch_pdd_h5_goods_trips_circuit_breaker_after_two_consecutive_no_raw(self):
        from lib import cdp_pdd_h5

        nav_urls = []

        def fake_nav(tab_sess, url, timeout_s=5.5):
            nav_urls.append(url)
            return {"readyState": "complete", "url": url, "loginRedirect": False, "risk": False, "hasGoods": False, "goods": None}

        with (
            mock.patch.object(cdp_pdd_h5, "_open_temp_background_tab", return_value=("B", "T", "TID")),
            mock.patch.object(cdp_pdd_h5, "_close_temp_background_tab"),
            mock.patch.object(cdp_pdd_h5, "_navigate_and_poll", side_effect=fake_nav),
            mock.patch.object(cdp_pdd_h5.time, "sleep"),
        ):
            res = cdp_pdd_h5.fetch_pdd_h5_goods(
                ["1001", "1002", "1003", "1004", "1005"],
                max_consecutive_no_raw=2,
            )

        # Circuit breaker MUST halt after 2 consecutive no_raw_data (never hammering items 3..5!)
        self.assertEqual(len(nav_urls), 2)
        self.assertTrue(res.get("circuit_breaker_tripped"))
        self.assertEqual(res.get("reason"), "goods_h5_circuit_breaker")
        self.assertEqual(res["errors"]["1001"], "no_raw_data")
        self.assertEqual(res["errors"]["1002"], "no_raw_data")
        self.assertEqual(res["errors"]["1003"], "aborted_after_consecutive_no_raw_data")
        self.assertEqual(res["errors"]["1005"], "aborted_after_consecutive_no_raw_data")

    def test_likes_rate_limited_network_busy_halts_without_false_account_mismatch(self):
        from lib import cdp_pdd_h5

        unfav_calls = []

        class _FakePhone:
            def favorite_goods(self, gid):
                return {"gid": gid, "ok": True, "blocked": False, "already_favorited": False, "toggled": True}

            def unfavorite_goods(self, gid):
                unfav_calls.append(gid)
                return {"gid": gid, "ok": True, "blocked": False, "removed": True}

            def close(self):
                pass

        # Case 1: Initial likes.html already shows 网络繁忙 -> halts immediately with 0 phone calls!
        busy_state = {"loaded": True, "risk": False, "rateLimited": True, "networkBusy": True, "loginRedirect": False, "goodsSet": {}}
        with (
            mock.patch.object(cdp_pdd_h5, "_open_temp_background_tab", return_value=("B", "T", "TID")),
            mock.patch.object(cdp_pdd_h5, "_close_temp_background_tab"),
            mock.patch.object(cdp_pdd_h5, "_navigate_likes_and_poll", return_value=busy_state),
            mock.patch.object(cdp_pdd_h5.time, "sleep"),
        ):
            res0 = cdp_pdd_h5.fetch_pdd_h5_goods_via_likes(["976578205665"], phone_factory=_FakePhone)
        self.assertTrue(res0["blocked"])
        self.assertEqual(res0["reason"], "h5_network_busy_rate_limited")
        self.assertEqual(unfav_calls, [])

        # Case 2: Reload after phone favorite hits 网络繁忙 -> reports h5_network_busy_rate_limited (NOT account_mismatch!) AND cleans up phone!
        snapshots = [
            {"loaded": True, "risk": False, "rateLimited": False, "loginRedirect": False, "goodsSet": {}},
            busy_state,
        ]
        with (
            mock.patch.object(cdp_pdd_h5, "_open_temp_background_tab", return_value=("B", "T", "TID")),
            mock.patch.object(cdp_pdd_h5, "_close_temp_background_tab"),
            mock.patch.object(cdp_pdd_h5, "_navigate_likes_and_poll", side_effect=snapshots),
            mock.patch.object(cdp_pdd_h5.time, "sleep"),
        ):
            res1 = cdp_pdd_h5.fetch_pdd_h5_goods_via_likes(["976578205665"], phone_factory=_FakePhone)
        self.assertTrue(res1["blocked"])
        self.assertEqual(res1["reason"], "h5_network_busy_rate_limited")
        self.assertNotEqual(res1["reason"], "account_mismatch_phone_vs_h5")
        self.assertEqual(unfav_calls, ["976578205665"])

    def test_resolve_checkout_legacy_prefer_goods_h5_mode(self):
        from lib.cdp_pdd_h5 import build_pdd_checkout_url, resolve_pdd_checkout_links

        call_order = []
        plan_b_received = []

        def fake_plan_a(gids):
            call_order.append(("plan_a", list(gids)))
            return {
                "logged_in": True,
                "blocked": False,
                "reason": "ok",
                "errors": {"222000222": "no_raw_data"},
                "items": {
                    "111000111": {
                        "gid": "111000111",
                        "hydrated_from": "batch_checkout",
                        "skus": [
                            {
                                "sku_id": "9001",
                                "spec": "原味 10包",
                                "group_price": 12.5,
                                "stock": 50,
                                "checkout_url": build_pdd_checkout_url("111000111", "9001"),
                            }
                        ],
                    },
                    "333000333": {
                        "gid": "333000333",
                        "hydrated_from": "goods_raw_data",
                        "ambiguous_price": True,
                        "skus": [],
                    },
                },
            }

        def fake_plan_b(gids):
            call_order.append(("plan_b", list(gids)))
            plan_b_received.extend(gids)
            return {
                "logged_in": True,
                "blocked": False,
                "reason": "ok",
                "errors": {},
                "cleanup": {"removed": list(gids), "failed": [], "pre_existing_preserved": []},
                "items": {
                    "222000222": {
                        "gid": "222000222",
                        "hydrated_from": "likes_batch_checkout",
                        "skus": [
                            {
                                "sku_id": "9002",
                                "spec": "草莓味 6盒",
                                "group_price": 24.8,
                                "stock": 80,
                                "checkout_url": build_pdd_checkout_url("222000222", "9002"),
                            }
                        ],
                    },
                    "333000333": {
                        "gid": "333000333",
                        "hydrated_from": "likes_oak_sku",
                        "skus": [
                            {
                                "sku_id": "9003",
                                "spec": "大号 2个装",
                                "group_price": 9.9,
                                "stock": 40,
                                "checkout_url": build_pdd_checkout_url("333000333", "9003"),
                            }
                        ],
                    },
                },
            }

        res = resolve_pdd_checkout_links(
            jobs=[
                {"row": 1, "gid": "111000111", "spec": "原味 10包"},
                {"row": 2, "gid": "222000222", "spec": "草莓味 6盒"},
                {"row": 3, "gid": "333000333", "spec": "大号 2个装"},
            ],
            prefer_likes_primary=False,
            plan_a_fetcher=fake_plan_a,
            likes_fetcher=fake_plan_b,
        )
        self.assertEqual(call_order[0], ("plan_a", ["111000111", "222000222", "333000333"]))
        self.assertEqual(call_order[1], ("plan_b", ["222000222", "333000333"]))
        self.assertEqual(plan_b_received, ["222000222", "333000333"])
        self.assertTrue(res["plan_b_triggered"])
        self.assertEqual(len(res["resolved"]), 3)
        self.assertEqual(len(res["unresolved"]), 0)
        plans_by_row = {r["row"]: r["checkout_plan"] for r in res["resolved"]}
        self.assertEqual(plans_by_row, {1: "plan_a_goods_h5", 2: "plan_b_likes", 3: "plan_b_likes"})
        self.assertTrue(all("order_checkout.html" in r["checkout_url"] and "group_id=" not in r["checkout_url"] for r in res["resolved"]))

    def test_likes_fallback_preserves_pre_existing_and_cleans_temp_favorites(self):
        from lib import cdp_pdd_h5

        fav_calls = []
        unfav_calls = []
        phone_closed = []
        tab_closed = []

        class _FakePhone:
            def favorite_goods(self, gid):
                fav_calls.append(gid)
                return {"gid": gid, "ok": True, "blocked": False, "already_favorited": False, "toggled": True}

            def unfavorite_goods(self, gid):
                unfav_calls.append(gid)
                return {"gid": gid, "ok": True, "blocked": False, "removed": True}

            def close(self):
                phone_closed.append(True)

        likes_snapshots = [
            # Initial snapshot: 940901139291 is ALREADY favorited by the user!
            {
                "loaded": True,
                "risk": False,
                "loginRedirect": False,
                "goodsSet": {
                    "940901139291": {
                        "goodsId": "940901139291",
                        "goodsName": "已有收藏商品",
                        "price": 1990,
                        "isOnSale": True,
                        "skuIdList": ["500001"],
                        "mergePayList": [],
                    }
                },
            },
            # Reload after phone favorited 976578205665
            {
                "loaded": True,
                "risk": False,
                "loginRedirect": False,
                "goodsSet": {
                    "940901139291": {
                        "goodsId": "940901139291",
                        "goodsName": "已有收藏商品",
                        "price": 1990,
                        "isOnSale": True,
                        "skuIdList": ["500001"],
                        "mergePayList": [],
                    },
                    "976578205665": {
                        "goodsId": "976578205665",
                        "goodsName": "临时收藏商品",
                        "price": 2590,
                        "isOnSale": True,
                        "skuIdList": ["600001", "600002"],
                        "mergePayList": [],
                    },
                },
            },
        ]

        def fake_hydrate(tab_sess, raw_goods, gid):
            updated = dict(raw_goods)
            updated["hydratedFrom"] = "batch_checkout"
            updated["skus"] = [
                {
                    "skuID": s["skuID"],
                    "groupPrice": 19.9 if gid == "940901139291" else 25.9,
                    "normalPrice": "",
                    "quantity": 99,
                    "isOnsale": 1,
                    "thumbUrl": "",
                    "specs": [{"spec_key": "规格", "spec_value": f"规格_{s['skuID']}"}],
                }
                for s in raw_goods["skus"]
            ]
            return updated, False, False

        with (
            mock.patch.object(cdp_pdd_h5, "_open_temp_background_tab", return_value=("B", "T", "TID")),
            mock.patch.object(cdp_pdd_h5, "_close_temp_background_tab", side_effect=lambda *a: tab_closed.append(True)),
            mock.patch.object(cdp_pdd_h5, "_navigate_likes_and_poll", side_effect=likes_snapshots),
            mock.patch.object(cdp_pdd_h5, "_hydrate_raw_goods_in_tab", side_effect=fake_hydrate),
            mock.patch.object(cdp_pdd_h5.time, "sleep"),
        ):
            res = cdp_pdd_h5.fetch_pdd_h5_goods_via_likes(
                ["940901139291", "976578205665"],
                phone_factory=_FakePhone,
            )

        self.assertTrue(res["logged_in"])
        self.assertFalse(res["blocked"])
        self.assertEqual(res["reason"], "ok")
        # Phone ONLY touched the missing item, NEVER the user's pre-existing favorite!
        self.assertEqual(fav_calls, ["976578205665"])
        self.assertEqual(unfav_calls, ["976578205665"])
        self.assertEqual(res["cleanup"]["pre_existing_preserved"], ["940901139291"])
        self.assertEqual(res["cleanup"]["removed"], ["976578205665"])
        self.assertEqual(res["cleanup"]["failed"], [])
        self.assertEqual(res["items"]["940901139291"]["hydrated_from"], "likes_batch_checkout")
        self.assertEqual(res["items"]["976578205665"]["hydrated_from"], "likes_batch_checkout")
        self.assertEqual(len(res["items"]["976578205665"]["skus"]), 2)
        self.assertEqual(phone_closed, [True])
        self.assertEqual(tab_closed, [True])

    def test_likes_fallback_account_mismatch_still_cleans_up_phone(self):
        from lib import cdp_pdd_h5

        unfav_calls = []

        class _FakePhone:
            def favorite_goods(self, gid):
                return {"gid": gid, "ok": True, "blocked": False, "already_favorited": False, "toggled": True}

            def unfavorite_goods(self, gid):
                unfav_calls.append(gid)
                return {"gid": gid, "ok": True, "blocked": False, "removed": True}

            def close(self):
                pass

        empty_likes = {"loaded": True, "risk": False, "loginRedirect": False, "goodsSet": {}}
        with (
            mock.patch.object(cdp_pdd_h5, "_open_temp_background_tab", return_value=("B", "T", "TID")),
            mock.patch.object(cdp_pdd_h5, "_close_temp_background_tab"),
            mock.patch.object(cdp_pdd_h5, "_navigate_likes_and_poll", return_value=empty_likes),
            mock.patch.object(cdp_pdd_h5.time, "sleep"),
        ):
            res = cdp_pdd_h5.fetch_pdd_h5_goods_via_likes(["976578205665", "1026719412222"], phone_factory=_FakePhone)

        self.assertEqual(res["reason"], "account_mismatch_phone_vs_h5")
        self.assertEqual(res["errors"]["976578205665"], "account_mismatch_phone_vs_h5")
        # Both temp favorites MUST be removed in reverse order despite account mismatch!
        self.assertEqual(unfav_calls, ["1026719412222", "976578205665"])
        self.assertEqual(res["cleanup"]["removed"], ["1026719412222", "976578205665"])
        self.assertEqual(res["cleanup"]["failed"], [])

    def test_likes_fallback_exception_still_runs_finally_cleanup(self):
        from lib import cdp_pdd_h5

        unfav_calls = []
        tab_closed = []

        class _FakePhone:
            def favorite_goods(self, gid):
                return {"gid": gid, "ok": True, "blocked": False, "already_favorited": False, "toggled": True}

            def unfavorite_goods(self, gid):
                unfav_calls.append(gid)
                return {"gid": gid, "ok": True, "blocked": False, "removed": True}

            def close(self):
                pass

        snapshots = [
            {"loaded": True, "risk": False, "loginRedirect": False, "goodsSet": {}},
            {
                "loaded": True,
                "risk": False,
                "loginRedirect": False,
                "goodsSet": {
                    "976578205665": {"goodsId": "976578205665", "skuIdList": ["111"], "mergePayList": []},
                    "1026719412222": {"goodsId": "1026719412222", "skuIdList": ["222"], "mergePayList": []},
                },
            },
        ]
        with (
            mock.patch.object(cdp_pdd_h5, "_open_temp_background_tab", return_value=("B", "T", "TID")),
            mock.patch.object(cdp_pdd_h5, "_close_temp_background_tab", side_effect=lambda *a: tab_closed.append(True)),
            mock.patch.object(cdp_pdd_h5, "_navigate_likes_and_poll", side_effect=snapshots),
            mock.patch.object(cdp_pdd_h5, "_hydrate_raw_goods_in_tab", side_effect=RuntimeError("cdp_dropped")),
            mock.patch.object(cdp_pdd_h5.time, "sleep"),
        ):
            with self.assertRaises(RuntimeError):
                cdp_pdd_h5.fetch_pdd_h5_goods_via_likes(["976578205665", "1026719412222"], phone_factory=_FakePhone)

        # Even on unexpected crash, finally MUST clean up temp favorites AND close temp tab!
        self.assertEqual(unfav_calls, ["1026719412222", "976578205665"])
        self.assertEqual(tab_closed, [True])


class TestPddRegionalFreightGate(unittest.TestCase):
    def test_match_pdd_addresses_by_region_found_and_missing(self):
        from lib import cdp_pdd_h5

        addrs = [
            {
                "address_id": "1001",
                "address_snapshot_id": "snap1",
                "province": "浙江省",
                "city": "宁波市",
                "district": "慈溪市",
                "address": "坎墩街道1号",
                "is_default": "1",
            },
            {
                "address_id": "2002",
                "address_snapshot_id": "snap2",
                "province": "西藏自治区",
                "city": "林芝市",
                "district": "巴宜区",
                "address": "八一镇2号",
                "is_default": "0",
            },
        ]

        hit = cdp_pdd_h5.match_pdd_addresses_by_region(addrs, "西藏")
        self.assertTrue(hit["found"])
        self.assertFalse(hit["needs_user_confirmation_to_add"])
        self.assertEqual(hit["recommended_address_id"], "2002")
        self.assertEqual(hit["recommended_snapshot_id"], "snap2")

        hit_city = cdp_pdd_h5.match_pdd_addresses_by_region(addrs, "林芝")
        self.assertTrue(hit_city["found"])
        self.assertEqual(hit_city["match_level"], "exact")
        self.assertEqual(hit_city["recommended_address_id"], "2002")

        # v4.0 same-province fallback: '拉萨' automatically reuses saved '西藏自治区林芝市' address!
        hit_prov_fb = cdp_pdd_h5.match_pdd_addresses_by_region(addrs, "拉萨")
        self.assertTrue(hit_prov_fb["found"])
        self.assertEqual(hit_prov_fb["match_level"], "province_fallback")
        self.assertEqual(hit_prov_fb["resolved_province"], "西藏")
        self.assertEqual(hit_prov_fb["recommended_address_id"], "2002")

        miss = cdp_pdd_h5.match_pdd_addresses_by_region(addrs, "新疆")
        self.assertFalse(miss["found"])
        self.assertEqual(miss["match_level"], "none")
        self.assertTrue(miss["is_remote_region"])
        self.assertTrue(miss["needs_user_confirmation_to_add"])
        self.assertEqual(miss["recommended_address_id"], "")
        self.assertIn("新疆", miss["prompt_for_user"])
        self.assertIn("是否确认添加一个", miss["prompt_for_user"])
        self.assertTrue(any("西藏自治区" in r for r in miss["existing_regions"]))

    def test_check_region_non_blocking_falls_back_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_missing = {
                "logged_in": True,
                "blocked": False,
                "reason": "region_address_missing",
                "region": "新疆",
                "found": False,
                "recommended_address_id": "",
                "recommended_snapshot_id": "",
                "existing_regions": ["浙江省宁波市慈溪市"],
                "needs_user_confirmation_to_add": True,
                "prompt_for_user": "missing",
            }
            with mock.patch("lib.cdp_pdd_h5.check_pdd_region_addresses", return_value=dict(fake_missing)):
                rc_strict = step2_pdd_search.run_check_region(tmp, "新疆", port=9222, non_blocking=False)
                self.assertEqual(rc_strict, 4)
            with mock.patch("lib.cdp_pdd_h5.check_pdd_region_addresses", return_value=dict(fake_missing)):
                rc_auto = step2_pdd_search.run_check_region(tmp, "新疆", port=9222, non_blocking=True)
                self.assertEqual(rc_auto, 0)
                saved = json.loads((tmp / "pdd_region_check.json").read_text(encoding="utf-8"))
                self.assertTrue(saved["fallback_to_default"])

    def test_check_pdd_region_addresses_returns_missing_without_mutation(self):
        from lib import cdp_pdd_h5

        class _FakeTab:
            def call(self, *a, **k):
                return {}
            def js(self, *a, **k):
                return {
                    "ok": True,
                    "loginRedirect": False,
                    "risk": False,
                    "source": "/proxy/api/addresses",
                    "addresses": [
                        {"address_id": "1001", "address_snapshot_id": "s1", "province": "浙江省", "city": "宁波市", "district": "慈溪市", "is_default": "1"}
                    ],
                }

        with (
            mock.patch.object(cdp_pdd_h5, "_open_temp_background_tab", return_value=("B", _FakeTab(), "TID")),
            mock.patch.object(cdp_pdd_h5, "_close_temp_background_tab"),
            mock.patch.object(cdp_pdd_h5.time, "sleep"),
        ):
            res = cdp_pdd_h5.check_pdd_region_addresses("西藏", port=9222)
        self.assertTrue(res["logged_in"])
        self.assertFalse(res["found"])
        self.assertEqual(res["reason"], "region_address_missing")
        self.assertTrue(res["needs_user_confirmation_to_add"])

    def test_checkout_rate_limit_and_empty_store_detection(self):
        from lib import cdp_pdd_h5

        # 1. Both hydration JS and freight probe JS must detect PDD 130KB SSR queue pages (renderError / 当前访问人数较多)
        self.assertIn("renderError === true", cdp_pdd_h5.H5_HYDRATE_JS_TMPL)
        self.assertIn("当前访问人数较多", cdp_pdd_h5.H5_HYDRATE_JS_TMPL)
        self.assertIn("排队中", cdp_pdd_h5.H5_HYDRATE_JS_TMPL)

        freight_js = cdp_pdd_h5._build_freight_probe_js(
            [{"row": 1, "gid": "1022257178495", "sku_id": "1987951041913", "goods_number": 1}],
            sel_address_id="58657072737",
            address_snapshot_id="1000000058304932013",
        )
        self.assertIn("renderError === true", freight_js)
        self.assertIn("当前访问人数较多", freight_js)
        self.assertIn("empty_checkout_store", freight_js)
        self.assertIn("cacheByKey", freight_js)

        # 2. check_pdd_checkout_freight propagates explicit h5_checkout_rate_limited reason
        class _FakeBlockedTab:
            def call(self, *a, **k):
                return {}

            def js(self, *a, **k):
                return {"blocked": True, "loginRedirect": False, "reason": "h5_checkout_rate_limited", "results": []}

        with (
            mock.patch.object(cdp_pdd_h5, "_open_temp_background_tab", return_value=("B", _FakeBlockedTab(), "TID")),
            mock.patch.object(cdp_pdd_h5, "_close_temp_background_tab"),
            mock.patch.object(cdp_pdd_h5.time, "sleep"),
        ):
            res = cdp_pdd_h5.check_pdd_checkout_freight(
                items=[{"row": 1, "gid": "1022257178495", "sku_id": "1987951041913", "goods_number": 1}],
                sel_address_id="58657072737",
                port=59711,
            )
        self.assertTrue(res["blocked"])
        self.assertEqual(res["reason"], "h5_checkout_rate_limited")


if __name__ == "__main__":
    unittest.main()
