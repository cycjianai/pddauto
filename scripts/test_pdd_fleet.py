#!/usr/bin/env python3
"""Deterministic unit tests for v4.3.0 multi-device fleet manager & PDD soft-block circuit breakers."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pdd_fleet  # noqa: E402
import step2_pdd_search  # noqa: E402


class FakeInspectPhone:
    def __init__(self, responses):
        self.device = "FAKE_DEV"
        self.screen_w = 1440
        self.screen_h = 2304
        self._responses = list(responses)
        self.calls = []

    def inspect_goods_skus(self, gid, taps, out_dir, tag):
        self.calls.append((gid, tag))
        return self._responses.pop(0)


class FakeSearchPhone:
    def __init__(self, responses):
        self.device = "FAKE_SEARCH_DEV"
        self.screen_w = 1440
        self.screen_h = 3200
        self._responses = list(responses)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def smart_kw_search(self, kw, out_dir, tag, max_cards=2, sort_sales=True):
        self.calls.append((tag, kw))
        return self._responses.pop(0)

    def atomic_image_search(self, img_path, out_dir, tag, max_cards=2, sort_sales=False):
        self.calls.append((tag, str(img_path)))
        return self._responses.pop(0)


class TestPddCircuitBreakers(unittest.TestCase):
    def test_inspect_sku_fake_soldout_circuit_breaker_halts_and_cleans_bogus_files(self):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            # Item 1 succeeds, then 4 consecutive distinct gids return fake sold-out -> must halt at item 5 & clean 4 bogus files
            fake_soldout = {
                "gid": "0",
                "blocked": False,
                "detail": ["商品已售罄，推荐以下相似商品", "相似商品"],
                "snaps": [],
            }
            responses = [
                {"gid": "100", "blocked": False, "detail": ["正常商品"], "snaps": [{"label": "initial", "lines": ["¥12"]}]},
                dict(fake_soldout, gid="201"),
                dict(fake_soldout, gid="202"),
                dict(fake_soldout, gid="203"),
                dict(fake_soldout, gid="204"),
                {"gid": "205", "blocked": False, "detail": ["不应跑到"], "snaps": [{"label": "initial", "lines": ["¥9"]}]},
            ]
            jobs = [
                {"row": 1, "tag": "R1", "gid": "100", "taps": []},
                {"row": 2, "tag": "R2", "gid": "201", "taps": []},
                {"row": 3, "tag": "R3", "gid": "202", "taps": []},
                {"row": 4, "tag": "R4", "gid": "203", "taps": []},
                {"row": 5, "tag": "R5", "gid": "204", "taps": []},
                {"row": 6, "tag": "R6", "gid": "205", "taps": []},
            ]
            phone = FakeInspectPhone(responses)
            rc = step2_pdd_search.run_inspect_sku_batch(
                phone=phone,
                workdir=wd,
                subdir="pdd_inspect",
                jobs=jobs,
                overwrite=True,
                delay_min=0.0,
                delay_max=0.0,
                max_consec_soldout=4,
            )
            self.assertEqual(rc, 9)
            self.assertEqual(len(phone.calls), 5)  # Stopped before item 6
            # Item 1 (real ok) MUST remain; items 2..5 (fake sold-out streak) MUST be auto-cleaned!
            self.assertTrue((wd / "pdd_inspect" / "R1_100.json").is_file())
            for r, g in [(2, "201"), (3, "202"), (4, "203"), (5, "204")]:
                self.assertFalse((wd / "pdd_inspect" / f"R{r}_{g}.json").exists())

    def test_inspect_sku_same_gid_multiple_skus_counts_as_one_distinct_gid(self):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            # 3 variants of the SAME genuinely sold-out gid (gid=301) followed by a valid gid=302 must NOT trip breaker
            sold = {"gid": "301", "blocked": False, "detail": ["商品已售罄，推荐以下相似商品"], "snaps": []}
            ok = {"gid": "302", "blocked": False, "detail": ["正常"], "snaps": [{"label": "initial", "lines": ["¥5"]}]}
            jobs = [
                {"row": 1, "tag": "R1", "gid": "301", "taps": ["S"]},
                {"row": 2, "tag": "R2", "gid": "301", "taps": ["M"]},
                {"row": 3, "tag": "R3", "gid": "301", "taps": ["L"]},
                {"row": 4, "tag": "R4", "gid": "301", "taps": ["XL"]},
                {"row": 5, "tag": "R5", "gid": "302", "taps": []},
            ]
            phone = FakeInspectPhone([dict(sold), dict(sold), dict(sold), dict(sold), ok])
            rc = step2_pdd_search.run_inspect_sku_batch(
                phone=phone,
                workdir=wd,
                subdir="pdd_inspect",
                jobs=jobs,
                overwrite=True,
                delay_min=0.0,
                delay_max=0.0,
                max_consec_soldout=4,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(phone.calls), 5)
            self.assertTrue((wd / "pdd_inspect" / "R5_302.json").is_file())

    def test_search_consecutive_empty_circuit_breaker(self):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            jobs_f = wd / "jobs.json"
            jobs_f.write_text(
                json.dumps([{"row": i, "kw": f"kw{i}", "max_cards": 2} for i in range(1, 8)]),
                encoding="utf-8",
            )
            fake_resps = [{"mode": "smart-kw", "blocked": False, "cands": [], "err": "search_timeout"} for _ in range(7)]
            fake_phone = FakeSearchPhone(fake_resps)

            argv = [
                "step2_pdd_search.py",
                "--workdir", str(wd),
                "--mode", "smart-kw",
                "--jobs-file", str(jobs_f),
                "--delay-min", "0",
                "--delay-max", "0",
                "--max-consec-empty", "5",
                "--device", "FAKE_SEARCH_DEV",
            ]
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(step2_pdd_search, "PddPhone", return_value=fake_phone):
                rc = step2_pdd_search.main()
            self.assertEqual(rc, 9)
            self.assertEqual(len(fake_phone.calls), 5)  # Halted at 5 instead of burning all 7


class TestPddFleetManager(unittest.TestCase):
    def test_classify_form_factor(self):
        self.assertEqual(pdd_fleet.classify_form_factor(1440, 2304), "tablet")   # iQOO Pad Pro 8.8"
        self.assertEqual(pdd_fleet.classify_form_factor(1216, 2640), "phone")    # OnePlus
        self.assertEqual(pdd_fleet.classify_form_factor(1440, 3200), "phone")    # Xiaomi 11
        self.assertEqual(pdd_fleet.classify_form_factor(0, 0), "unknown")

    def test_user_busy_privacy_guard(self):
        self.assertTrue(pdd_fleet.is_user_actively_using("Window{4a0a5b6 u0 com.tencent.mm/com.tencent.mm.plugin.voip.ui.VideoActivity}"))
        self.assertTrue(pdd_fleet.is_user_actively_using("Window{123 u0 com.ss.android.ugc.aweme/.main.MainActivity}"))
        self.assertFalse(pdd_fleet.is_user_actively_using("Window{abc u0 com.xunmeng.pinduoduo/.ui.activity.HomeActivity}"))
        self.assertFalse(pdd_fleet.is_user_actively_using("Window{def u0 NotificationShade}"))

    def test_parse_adb_devices(self):
        sample = (
            "List of devices attached\n"
            "192.0.2.10:5555        device product:DEMO1 model:DEMO1 transport_id:12\n"
            "MOCKUSB001             device usb:3-1 model:DEMO1 transport_id:7\n"
            "192.0.2.20:5555        unauthorized transport_id:10\n"
        )
        parsed = pdd_fleet.parse_adb_devices_output(sample)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["transport"], "wifi")
        self.assertEqual(parsed[1]["transport"], "usb")
        self.assertEqual(parsed[2]["state"], "unauthorized")

    def test_split_inspect_jobs_preserves_gid_and_enforces_cap(self):
        jobs = [
            {"row": 1, "tag": "R1", "gid": "G1", "taps": ["S"]},
            {"row": 2, "tag": "R2", "gid": "G1", "taps": ["M"]},
            {"row": 3, "tag": "R3", "gid": "G2", "taps": ["A"]},
            {"row": 4, "tag": "R4", "gid": "G3", "taps": ["B"]},
            {"row": 5, "tag": "R5", "gid": "G4", "taps": ["C"]},
            {"row": 6, "tag": "R6", "gid": "G5", "taps": ["D"]},
        ]
        res = pdd_fleet.split_inspect_jobs(jobs, ["devA", "devB"], done_tags={"R5"}, max_per_device=2)
        self.assertEqual(res["skipped_done"], 1)
        gids_a = {j["gid"] for j in res["shards"]["devA"]}
        gids_b = {j["gid"] for j in res["shards"]["devB"]}
        # Zero gid overlap across devices & cap <= 2 respected, with overflow cleanly separated
        self.assertEqual(len(gids_a & gids_b), 0)
        self.assertLessEqual(len(res["shards"]["devA"]), 2)
        self.assertLessEqual(len(res["shards"]["devB"]), 2)
        self.assertEqual(len(res["shards"]["devA"]) + len(res["shards"]["devB"]) + len(res["overflow"]), 5)

    def test_split_kw_jobs_preserves_dedup_groups(self):
        jobs = [
            {"row": 1, "kw": "纸巾 抽纸"},
            {"row": 2, "kw": "纸巾   抽纸"},
            {"row": 3, "kw": "垃圾袋 加厚"},
            {"row": 4, "kw": "毛巾 纯棉"},
        ]
        res = pdd_fleet.split_kw_jobs(jobs, ["dev1", "dev2"])
        r1 = {j["row"] for j in res["shards"]["dev1"]}
        r2 = {j["row"] for j in res["shards"]["dev2"]}
        self.assertEqual(len(r1 & r2), 0)
        # Rows 1 & 2 share normalized kw and MUST be on the same device
        self.assertTrue({1, 2}.issubset(r1) or {1, 2}.issubset(r2))

    def test_split_img_jobs_dedups_by_spuid(self):
        jobs = [{"row": 1}, {"row": 2}, {"row": 3}, {"row": 4}]
        manifest_rows = [
            {"row": 1, "spuid": "SPU_A"},
            {"row": 2, "spuid": "SPU_A"},
            {"row": 3, "spuid": "SPU_B"},
            {"row": 4, "spuid": "SPU_C"},
        ]
        res = pdd_fleet.split_img_jobs(jobs, ["dev1", "dev2"], manifest_rows=manifest_rows)
        total_reps = len(res["shards"]["dev1"]) + len(res["shards"]["dev2"])
        self.assertEqual(total_reps, 3)
        self.assertEqual(res["dedup_groups"]["1"], [1, 2])

    def test_pool_store_rolling_work_stealing_and_captcha_requeue(self):
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            pool_p = wd / "pool.json"
            inspect_jobs = [
                {"row": 1, "tag": "R1", "gid": "G1", "taps": []},
                {"row": 2, "tag": "R2", "gid": "G1", "taps": []},
                {"row": 3, "tag": "R3", "gid": "G2", "taps": []},
                {"row": 4, "tag": "R4", "gid": "G3", "taps": []},
            ]
            kw_jobs = [
                {"row": 10, "kw": "纸巾"},
                {"row": 11, "kw": "纸巾"},
            ]
            groups = pdd_fleet.build_pool_groups(
                [
                    {"mode": "inspect-sku", "workdir": str(wd), "jobs": inspect_jobs},
                    {"mode": "smart-kw", "workdir": str(wd), "jobs": kw_jobs},
                ]
            )
            # 3 unique gid groups + 1 normalized kw group = 4 atomic groups
            self.assertEqual(len(groups), 4)

            store = pdd_fleet.PoolStore(pool_p)
            store.init_groups(groups)

            # Fast device claims chunk of 2 -> gets G1 (2 items)
            c1 = store.claim_chunk("iqoo", chunk_size=2, allowed_modes=["inspect-sku", "smart-kw"])
            self.assertEqual(c1["mode"], "inspect-sku")
            self.assertEqual(len(c1["jobs"]), 2)

            # Second device claims chunk of 2 -> gets G2 + G3 (2 items)
            c2 = store.claim_chunk("xiaomi", chunk_size=2, allowed_modes=["inspect-sku", "smart-kw"])
            self.assertEqual(c2["mode"], "inspect-sku")
            self.assertEqual(len(c2["jobs"]), 2)

            # Simulate xiaomi finishing R3_G2 then hitting captcha before R4_G3 -> R4_G3 MUST return to pool!
            settled = store.settle_chunk("xiaomi", c2["group_ids"], done_keys={"R3_G2"}, requeue_unfinished=True)
            self.assertEqual(settled["done_groups"], 1)
            self.assertEqual(settled["requeued_groups"], 1)
            self.assertEqual(settled["remaining_items"], 1)

            # Fast device finishes G1 and IMMEDIATELY steals R4_G3 that xiaomi dropped!
            store.settle_chunk("iqoo", c1["group_ids"], done_keys={"R1_G1", "R2_G1"}, requeue_unfinished=False)
            c3 = store.claim_chunk("iqoo", chunk_size=2, allowed_modes=["inspect-sku", "smart-kw"])
            self.assertEqual(c3["mode"], "inspect-sku")
            self.assertEqual([j["gid"] for j in c3["jobs"]], ["G3"])

            # Simulate mode-cap rotation: iqoo hits inspect-sku cap (0 remaining), so next claim automatically pulls smart-kw!
            store.settle_chunk("iqoo", c3["group_ids"], done_keys={"R4_G3"}, requeue_unfinished=False)
            c4 = store.claim_chunk("iqoo", chunk_size=5, allowed_modes=["inspect-sku", "smart-kw"], max_items_for_mode={"inspect-sku": 0})
            self.assertEqual(c4["mode"], "smart-kw")
            self.assertEqual(len(c4["jobs"]), 2)


if __name__ == "__main__":
    unittest.main()
