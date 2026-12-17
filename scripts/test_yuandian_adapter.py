#!/usr/bin/env python3
"""Deterministic unit tests for pddauto v3.5 Yuandian SaaS Adapter, Dual-Mode & 17-Col MOQ/Multiple Gates."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from step1_prepare import build_platform_policy, classify_route
from step1_yuandian_pull import build_manifest_from_task, build_manifest_from_tasks
from step2_1688_search import enforce_pdd_first_before_1688
from step4_apply_and_export import apply_decisions, run_redteam_audit
from step4_yuandian_push import (
    collect_stale_pdd_checkout_clear_ops,
    evaluate_auto_deliver_gate,
    infer_channel,
    prepare_patch_operations,
    run_yuandian_redteam_audit,
    split_batch_decisions_by_task,
)

SAMPLE_TASK = {
    "task_no": "YD-20261122-CG-TEST01",
    "platform": "qnh",
    "store_id": "1003911",
    "store_name": "龙猫购",
    "status": "sourcing",
    "current_staff": {"id": 1, "name": "admin"},
    "red_team_checks": {
        "zero_manual_notes": True,
        "unit_price_formula": True,
        "supply_url_valid": True,
        "checkout_url_valid": True,
    },
    "settlement_preview": {
        "matched_count": 2,
        "unit_price": 0.3,
        "prehold_amount": 0.9,
        "settled_amount": 0.6,
        "refunded_amount": 0.3,
    },
    "items": [
        {
            "id": 101,
            "row_index": 2,
            "skuid": "2112428689211617326",
            "spuid": "2112428689207058467",
            "product_name": "新款原创毛巾绣刺绣布贴 1个",
            "spec_name": "1个",
            "retail_price": 3.8,
            "main_image_url": "http://example.com/1.jpg",
            "channel": "1688",
            "match_status": "pending",
            "assignee_staff_id": None,
        },
        {
            "id": 102,
            "row_index": 3,
            "skuid": "1992965625605226587",
            "spuid": "1992965625597145128",
            "product_name": "草原红太阳 火锅蘸料香辣味 120g/袋",
            "spec_name": "120g*1袋",
            "retail_price": 5.5,
            "main_image_url": "http://example.com/2.png",
            "channel": "1688",
            "match_status": "pending",
            "assignee_staff_id": None,
        },
        {
            "id": 103,
            "row_index": 4,
            "skuid": "9999999999999999999",
            "spuid": "8888888888888888888",
            "product_name": "礼盒组合套装组合",
            "spec_name": "1套",
            "retail_price": 99.0,
            "main_image_url": "http://example.com/3.jpg",
            "channel": "1688",
            "match_status": "pending",
            "assignee_staff_id": None,
        },
    ],
}


def expect_raises(fn, substr: str) -> None:
    try:
        fn()
    except Exception as exc:
        assert substr in str(exc), f"Expected {substr!r} in error, got: {exc}"
        return
    raise AssertionError(f"Expected exception containing {substr!r}, but succeeded")


def main() -> int:
    # 1. Channel inference
    assert infer_channel("https://detail.1688.com/offer/892914632446.html") == "1688"
    assert infer_channel("https://mobile.yangkeduo.com/goods.html?goods_id=841581690828") == "pdd"
    assert infer_channel("https://mobile.pinduoduo.com/goods.html?goods_id=123456") == "pdd"

    # 2. Manifest generation compatibility with step2 / step3
    with tempfile.TemporaryDirectory() as td:
        m = build_manifest_from_task(
            SAMPLE_TASK,
            Path(td),
            only_pending=True,
            rules={"version": 1, "rules_text": "v3.2"},
            download_images=False,
        )
        assert m["source_mode"] == "yuandian_saas"
        assert m["task_no"] == "YD-20261122-CG-TEST01"
        assert m["total"] == 3
        assert m["routes"]["1688"] == 1
        assert m["routes"]["pdd"] == 1
        assert m["routes"]["combo"] == 1
        assert [r["row"] for r in m["rows"]] == [2, 3, 4]
        assert [r["yuandian_item_id"] for r in m["rows"]] == [101, 102, 103]

    # 3. Valid matched + unmatched decisions with strict 1688 card index
    card_index = {"892914632446": {"小熊头", "小兔头"}}
    valid_decisions = [
        {
            "row": 2,
            "skuid": "2112428689211617326",
            "visual_verified": True,
            "source": "https://detail.1688.com/offer/892914632446.html",
            "spec": "小熊头",
            "checkout": "https://detail.1688.com/offer/892914632446.html",
            "units": 1,
            "paid": 0.47,
        },
        {
            "row": 3,
            "skuid": "1992965625605226587",
            "visual_verified": True,
            "low_margin_compared": True,
            "source": "https://mobile.yangkeduo.com/goods.html?goods_id=841581690828",
            "spec": "香辣蘸料120克*60袋",
            "checkout": "https://mobile.yangkeduo.com/order_checkout.html?goods_id=841581690828&sku_id=1992324105964&goods_number=1",
            "units": 60,
            "paid": 168.0,
        },
        {
            "row": 4,
            "skuid": "9999999999999999999",
            "status_only": "组合商品",
        },
    ]
    ops = prepare_patch_operations(SAMPLE_TASK, valid_decisions, card_index)
    assert len(ops) == 3
    assert ops[0][1] == 101 and ops[0][3]["channel"] == "1688" and ops[0][3]["match_status"] == "matched"
    assert ops[1][1] == 102 and ops[1][3]["channel"] == "pdd" and ops[1][3]["order_ratio"] == 60
    assert ops[1][3]["checkout_url"] == ""
    assert ops[2][1] == 103 and ops[2][3]["match_status"] == "unmatched" and ops[2][3]["unmatched_reason"] == "组合商品"

    # 4. Reject manual notes in spec (zero_manual_notes hard gate)
    bad_note = [dict(valid_decisions[1], spec="香辣蘸料120克*60袋（包邮）")]
    expect_raises(lambda: prepare_patch_operations(SAMPLE_TASK, bad_note, card_index), "Zero-Annotation Spec Gate")

    # 5. Reject non-verbatim 1688 spec against card_index
    bad_1688 = [dict(valid_decisions[0], spec="小熊头1个")]
    expect_raises(lambda: prepare_patch_operations(SAMPLE_TASK, bad_1688, card_index), "Verbatim 1688 Spec Gate")

    # 6. PDD goods+spec without checkout_url is allowed (v4.2 default), while explicit bad checkout_url is still rejected
    pdd_goods_only = [
        {k: v for k, v in valid_decisions[1].items() if k != "checkout"}
    ]
    ops_goods_only = prepare_patch_operations(SAMPLE_TASK, pdd_goods_only, card_index)
    assert len(ops_goods_only) == 1
    assert ops_goods_only[0][3]["channel"] == "pdd"
    assert ops_goods_only[0][3]["supply_url"] == "https://mobile.yangkeduo.com/goods.html?goods_id=841581690828"
    assert ops_goods_only[0][3]["checkout_url"] == ""
    assert ops_goods_only[0][3]["supply_spec"] == "香辣蘸料120克*60袋"

    bad_pdd_checkout = [
        dict(
            valid_decisions[1],
            checkout="https://mobile.yangkeduo.com/order_checkout.html?goods_id=841581690828&sku_id=1992324105964&group_id=12345",
        )
    ]
    expect_raises(lambda: prepare_patch_operations(SAMPLE_TASK, bad_pdd_checkout, card_index), "group_id")
    bad_pdd_goods_checkout = [
        dict(
            valid_decisions[1],
            checkout="https://mobile.yangkeduo.com/goods.html?goods_id=841581690828",
        )
    ]
    expect_raises(lambda: prepare_patch_operations(SAMPLE_TASK, bad_pdd_goods_checkout, card_index), "order_checkout.html")

    # 7. Reject missing visual_verified
    blind = [dict(valid_decisions[0], visual_verified=False)]
    expect_raises(lambda: prepare_patch_operations(SAMPLE_TASK, blind, card_index), "visual_verified")

    # 8. Reject completed/cancelled task
    done_task = dict(SAMPLE_TASK, status="completed")
    expect_raises(lambda: prepare_patch_operations(done_task, valid_decisions, card_index), "already finalized")

    # 9. Audit summary check
    report = run_yuandian_redteam_audit(SAMPLE_TASK)
    assert report["server_all_passed"] is True

    # 10. v3.4 + v4.0 classify_route with category & expanded food/FMCG keywords (including paper facial tissue)
    assert classify_route("蓓秀 山茶油婴儿纸尿裤 XL码", "XL", category="母婴用品/尿裤/尿不湿") == "pdd"
    assert classify_route("植护 植护悦色压花纸面巾 360张*3包/袋", "360张*3包") == "pdd"
    assert classify_route("轻奢桌面抽纸盒纸巾盒 1个", "1个") == "1688"
    assert classify_route("叻滋滋 韩式牛肉味大豆素肉 16g/包", "16g/包") == "pdd"
    assert classify_route("金龙鱼 优质东北大米 5kg/袋", "5kg") == "pdd"
    assert classify_route("立顿 绿茶袋泡茶50g/盒", "25包") == "pdd"
    assert classify_route("新款原创毛巾绣刺绣布贴 1个", "1个") == "1688"
    # Anti-false-positive checks on decorative words (糖果色浴巾 / 奶茶玻璃杯 / 面膜收纳盒 / 防晒口罩 / 化妆刷)
    assert classify_route("【颜色可选】糖果条绒浴巾加厚大浴巾70*140cm", "1条") == "1688"
    assert classify_route("ins网红餐厅宽口果茶杯玻璃杯子奶茶饮品杯", "385ml") == "1688"
    assert classify_route("透明桌面收纳盒分类整理收纳篮面膜收纳盒", "1个") == "1688"
    assert classify_route("立体白色口罩一次性三层防护防晒显脸小", "1个") == "1688"
    assert classify_route("镰刀鼻影刷化妆刷修容刷", "1支", category="彩妆香水 美妆工具 化妆刷") == "1688"
    assert classify_route("轻奢高脚红酒杯 1个", "1个", category="食品饮料 酒水") == "1688"
    assert classify_route("不锈钢牛排叉甜品叉 1把", "1把", category="厨房餐具") == "1688"
    assert classify_route("家用厨房剪刀强力鸡骨剪", "1把") == "1688"
    assert classify_route("烧烤无烟速燃炭 1片", "1片") == "1688"
    assert build_platform_policy("pdd")["platform_policy"] == "pdd_first_lock"

    # 11. v3.4 Step 2A hard gate: block 1688 search on PDD-first row without PDD disk artifact
    with tempfile.TemporaryDirectory() as td:
        wd = Path(td)
        m = build_manifest_from_task(SAMPLE_TASK, wd, only_pending=True, download_images=False)
        (wd / "manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
        # Row 2 is 1688_first -> allowed immediately
        enforce_pdd_first_before_1688(wd, [2])
        # Row 3 (火锅蘸料) is pdd_first_lock -> BLOCKED without pdd_*/R3.json!
        expect_raises(lambda: enforce_pdd_first_before_1688(wd, [3]), "PDD_FIRST_GATE_BLOCKED")
        # Blocked PDD artifact (blocked=True) does NOT unlock 1688!
        (wd / "pdd_kw").mkdir()
        (wd / "pdd_kw" / "R3.json").write_text(json.dumps({"row": 3, "blocked": True, "cands": []}), encoding="utf-8")
        expect_raises(lambda: enforce_pdd_first_before_1688(wd, [3]), "PDD_FIRST_GATE_BLOCKED")
        # Real non-blocked PDD search artifact unlocks Round-2 1688 search!
        (wd / "pdd_kw" / "R3.json").write_text(json.dumps({"row": 3, "blocked": False, "cands": []}), encoding="utf-8")
        enforce_pdd_first_before_1688(wd, [2, 3])

        # 12. v3.4 Step 4B (Yuandian) PDD-first gate: block 1688 without PDD evidence, without reason, or if PDD margin >= 50%
        card_index_fb = {"892914632446": {"小熊头"}, "777000111222": {"香辣蘸料120g*10袋"}}
        fb_1688_base = {
            "row": 3,
            "skuid": "1992965625605226587",
            "visual_verified": True,
            "source": "https://detail.1688.com/offer/777000111222.html",
            "spec": "香辣蘸料120g*10袋",
            "checkout": "https://detail.1688.com/offer/777000111222.html",
            "units": 10,
            "paid": 20.0,
        }
        # 12a: No PDD evidence dir -> REJECTED
        expect_raises(
            lambda: prepare_patch_operations(SAMPLE_TASK, [fb_1688_base], card_index_fb, pdd_dirs=[]),
            "PDD-First Round-1 Gate",
        )
        # 12b: Has PDD evidence, but missing pdd_fallback_reason -> REJECTED
        expect_raises(
            lambda: prepare_patch_operations(SAMPLE_TASK, [fb_1688_base], card_index_fb, pdd_dirs=[wd / "pdd_kw"]),
            "pdd_fallback_reason",
        )
        # 12c: pdd_low_margin claimed, but pdd_best_unit_price=2.5 vs retail=5.5 (54.5% >= 50%) -> REJECTED!
        fb_cheat = dict(fb_1688_base, pdd_fallback_reason="pdd_low_margin", pdd_best_unit_price=2.5)
        expect_raises(
            lambda: prepare_patch_operations(SAMPLE_TASK, [fb_cheat], card_index_fb, pdd_dirs=[wd / "pdd_kw"]),
            "PDD-First Margin Gate",
        )
        # 12d: Valid PDD evidence + pdd_low_margin (pdd_best_unit_price=3.5 vs retail=5.5 -> 36.4% < 50%) -> PASS!
        fb_ok = dict(fb_1688_base, pdd_fallback_reason="pdd_low_margin", pdd_best_unit_price=3.5)
        ops_fb = prepare_patch_operations(SAMPLE_TASK, [fb_ok], card_index_fb, pdd_dirs=[wd / "pdd_kw"])
        assert len(ops_fb) == 1 and ops_fb[0][3]["channel"] == "1688"

        # 13. v3.4 + v3.5 Step 4A (Excel) PDD-first gate + 17-Col 1688 MOQ/Multiple Gate + Red-Team Audit
        import openpyxl

        xlsx_p = wd / "test.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "门店商品"
        ws.append(["SPUID", "SKUID", "分配人", "商品名称", "规格名称", "当前原价", "主图链接", "供货商品链接", "供货规格", "结算链接", "下单比例", "采购价", "单位采购价", "是否匹配", "供货商主图"])
        ws.append(["SPU1", "SKU_FOOD_1", "", "海天 味极鲜酱油 380ml/瓶", "380ml/瓶", 10.0, "", "", "", "", "", "", "", "未匹配", ""])
        ws.append(["SPU2", "SKU_PDD_1", "", "全棉时代 洗脸巾 100抽/包", "100抽", 15.0, "", "", "", "", "", "", "", "未匹配", ""])
        wb.save(xlsx_p)

        dec_no_ev = wd / "dec_bad.json"
        dec_no_ev.write_text(json.dumps([{
            "row": 2,
            "skuid": "SKU_FOOD_1",
            "visual_verified": True,
            "source": "https://detail.1688.com/offer/777000111222.html",
            "spec": "香辣蘸料120g*10袋",
            "units": 10,
            "paid": 40.0,
            "img_url": "https://cbu01.alicdn.com/img/ibank/test.jpg",
            "moq": 2,
            "order_multiple": 5,
            "pdd_fallback_reason": "pdd_no_match",
        }], ensure_ascii=False), encoding="utf-8")
        # Row 2 has NO pdd_kw/R2.json -> BLOCKED even without manifest.json!
        expect_raises(
            lambda: apply_decisions(xlsx_p, "门店商品", dec_no_ev, pdd_dirs=[wd / "pdd_kw"]),
            "PDD-First Round-1 Gate",
        )
        # Create genuine PDD search evidence R2.json
        (wd / "pdd_kw" / "R2.json").write_text(json.dumps({"row": 2, "blocked": False, "cands": []}), encoding="utf-8")

        # 14a. v3.5 1688 MOQ/Multiple Gate: reject 1688 row missing moq or order_multiple
        dec_no_moq = wd / "dec_no_moq.json"
        dec_no_moq.write_text(json.dumps([{
            "row": 2,
            "skuid": "SKU_FOOD_1",
            "visual_verified": True,
            "source": "https://detail.1688.com/offer/777000111222.html",
            "spec": "香辣蘸料120g*10袋",
            "units": 10,
            "paid": 40.0,
            "img_url": "https://cbu01.alicdn.com/img/ibank/test.jpg",
            "pdd_fallback_reason": "pdd_no_match",
        }], ensure_ascii=False), encoding="utf-8")
        expect_raises(
            lambda: apply_decisions(xlsx_p, "门店商品", dec_no_moq, pdd_dirs=[wd / "pdd_kw"]),
            "1688 MOQ/Multiple Gate",
        )

        # 14b. Reject moq < 1 or order_multiple < 1
        dec_bad_moq = wd / "dec_bad_moq.json"
        dec_bad_moq.write_text(json.dumps([{
            "row": 2,
            "skuid": "SKU_FOOD_1",
            "visual_verified": True,
            "source": "https://detail.1688.com/offer/777000111222.html",
            "spec": "香辣蘸料120g*10袋",
            "units": 10,
            "paid": 40.0,
            "img_url": "https://cbu01.alicdn.com/img/ibank/test.jpg",
            "moq": 0,
            "order_multiple": 1,
            "pdd_fallback_reason": "pdd_no_match",
        }], ensure_ascii=False), encoding="utf-8")
        expect_raises(
            lambda: apply_decisions(xlsx_p, "门店商品", dec_bad_moq, pdd_dirs=[wd / "pdd_kw"]),
            "invalid moq",
        )

        # 14c. Valid 1688 row (with moq=2, order_multiple=5) + PDD row (no moq/mult) -> auto-upgrades 15->17 cols!
        dec_both = wd / "dec_both.json"
        dec_both.write_text(json.dumps([
            {
                "row": 2,
                "skuid": "SKU_FOOD_1",
                "visual_verified": True,
                "source": "https://detail.1688.com/offer/777000111222.html",
                "spec": "香辣蘸料120g*10袋",
                "units": 10,
                "paid": 40.0,
                "img_url": "https://cbu01.alicdn.com/img/ibank/test.jpg",
                "moq": 2,
                "order_multiple": 5,
                "pdd_fallback_reason": "pdd_no_match",
            },
            {
                "row": 3,
                "skuid": "SKU_PDD_1",
                "visual_verified": True,
                "source": "https://mobile.yangkeduo.com/goods.html?goods_id=939364744313",
                "spec": "全棉柔巾100抽*6包",
                "checkout": "https://mobile.yangkeduo.com/order_checkout.html?goods_id=939364744313&sku_id=1888123456789&goods_number=1",
                "units": 6,
                "paid": 42.0,
                "img_url": "",
            },
        ], ensure_ascii=False), encoding="utf-8")
        n_upd = apply_decisions(xlsx_p, "门店商品", dec_both, pdd_dirs=[wd / "pdd_kw"])
        assert n_upd == 2
        wb_chk = openpyxl.load_workbook(xlsx_p, data_only=False)
        ws_chk = wb_chk["门店商品"]
        assert ws_chk.cell(1, 16).value == "起购数" and ws_chk.cell(1, 17).value == "下单倍数"
        assert ws_chk.cell(2, 16).value == 2 and ws_chk.cell(2, 17).value == 5
        assert ws_chk.cell(3, 16).value is None and ws_chk.cell(3, 17).value is None

        rep_ok = run_redteam_audit(xlsx_p, "门店商品", pdd_dirs=[wd / "pdd_kw"])
        assert rep_ok["pdd_first_1688_total"] == 1 and len(rep_ok["pdd_first_unverified_1688"]) == 0
        assert rep_ok["miss_moq_1688"] == 0 and rep_ok["stale_moq_pdd"] == 0

        # 14d. Tampering Col P on 1688 or leaving stale Col P on PDD is caught by Red-Team Audit
        ws_chk.cell(2, 16).value = None
        ws_chk.cell(3, 16).value = 2
        wb_chk.save(xlsx_p)
        rep_pq_bad = run_redteam_audit(xlsx_p, "门店商品", pdd_dirs=[wd / "pdd_kw"])
        assert rep_pq_bad["miss_moq_1688"] == 1 and rep_pq_bad["stale_moq_pdd"] == 1

        # Remove R2.json -> Red-Team Audit immediately flags unverified 1688 on food row!
        (wd / "pdd_kw" / "R2.json").unlink()
        rep_bad = run_redteam_audit(xlsx_p, "门店商品", pdd_dirs=[wd / "pdd_kw"])
        assert len(rep_bad["pdd_first_unverified_1688"]) == 1

    # 15. v4.0 Guarded Auto-Deliver Gate tests (pass only when all 9 gates are green; brake safely on any risk)
    base_rep = {
        "status": "ready_to_deliver",
        "counts": {"matched": 5, "unmatched": 0, "pending": 0},
        "server_all_passed": True,
        "channel_mismatches": [],
        "pdd_first_unverified_1688": [],
        "bad_spec_annotations": [],
        "tiny_cost_suspects": [],
        "price_inversions": [],
    }
    ok, reasons = evaluate_auto_deliver_gate(base_rep)
    assert ok is True and reasons == []

    # Partial match (e.g. 4 matched + 1 unmatched) with all checks green -> auto-deliver ALLOWED!
    ok_part, reasons_part = evaluate_auto_deliver_gate(dict(base_rep, counts={"matched": 4, "unmatched": 1, "pending": 0}))
    assert ok_part is True and reasons_part == []

    # Zero matched items -> BRAKE safely!
    ok0, r0 = evaluate_auto_deliver_gate(dict(base_rep, counts={"matched": 0, "unmatched": 5, "pending": 0}))
    assert ok0 is False and "zero_matched_items" in r0

    # Price inversion -> BRAKE by default, pass only with explicit allow_price_inversion=True
    inv_rep = dict(base_rep, price_inversions=[(1, 10.0, 12.5, "倒挂品")])
    ok_inv, r_inv = evaluate_auto_deliver_gate(inv_rep)
    assert ok_inv is False and any("price_inversions" in x for x in r_inv)
    ok_inv_ov, r_inv_ov = evaluate_auto_deliver_gate(inv_rep, allow_price_inversion=True)
    assert ok_inv_ov is True and r_inv_ov == []

    # Tiny cost suspect / pending items / server check failure -> BRAKE safely!
    ok_tc, r_tc = evaluate_auto_deliver_gate(dict(base_rep, tiny_cost_suspects=[(2, 10.0, 100, 5.0, 0.05, "错算品")]))
    assert ok_tc is False and any("tiny_cost_suspects" in x for x in r_tc)
    ok_pend, r_pend = evaluate_auto_deliver_gate(dict(base_rep, counts={"matched": 4, "unmatched": 0, "pending": 1}))
    assert ok_pend is False and any("pending_items_remaining" in x for x in r_pend)
    ok_srv, r_srv = evaluate_auto_deliver_gate(dict(base_rep, server_all_passed=False))
    assert ok_srv is False and "server_red_team_checks_failed" in r_srv

    # 16. Multi-order batch pull + split push + per-batch-row PDD evidence isolation
    t1 = {
        "task_no": "YD-20261207-CG-000013",
        "platform": "qnh",
        "store_id": "1010574",
        "store_name": "荟生活便利店（通辽店）",
        "status": "pending",
        "current_staff": {"id": 1, "name": "admin"},
        "red_team_checks": {"zero_manual_notes": True, "unit_price_formula": True, "supply_url_valid": True, "checkout_url_valid": True},
        "items": [
            {
                "id": 301,
                "row_index": 1,
                "skuid": "SKU_BATCH_1",
                "spuid": "SPU_B1",
                "product_name": "公牛 3米延长线插座1个",
                "spec_name": "1个",
                "retail_price": 39.0,
                "main_image_url": "",
                "channel": "1688",
                "match_status": "pending",
                "assignee_staff_id": None,
            }
        ],
    }
    t2 = {
        "task_no": "YD-20261207-CG-000014",
        "platform": "qnh",
        "store_id": "1010574",
        "store_name": "荟生活便利店（通辽店）",
        "status": "pending",
        "current_staff": {"id": 1, "name": "admin"},
        "red_team_checks": {"zero_manual_notes": True, "unit_price_formula": True, "supply_url_valid": True, "checkout_url_valid": True},
        "items": [
            {
                "id": 302,
                "row_index": 1,
                "skuid": "SKU_BATCH_2",
                "spuid": "SPU_B2",
                "product_name": "阿道夫 控油蓬松洗发乳500g/瓶",
                "spec_name": "500g*1瓶",
                "retail_price": 45.0,
                "main_image_url": "",
                "channel": "pdd",
                "match_status": "pending",
                "assignee_staff_id": None,
            }
        ],
    }
    with tempfile.TemporaryDirectory() as td:
        bwd = Path(td)
        bm = build_manifest_from_tasks([t1, t2], bwd, only_pending=True, rules={"version": 1}, download_images=False)
        assert bm["batch_mode"] is True
        assert bm["task_nos"] == ["YD-20261207-CG-000013", "YD-20261207-CG-000014"]
        assert bm["total"] == 2
        assert [r["row"] for r in bm["rows"]] == [1, 2]
        assert [r["task_row_index"] for r in bm["rows"]] == [1, 1]
        assert [r["task_no"] for r in bm["rows"]] == ["YD-20261207-CG-000013", "YD-20261207-CG-000014"]
        assert bm["routes"]["1688"] == 1 and bm["routes"]["pdd"] == 1

        batch_decs = [
            {
                "row": 1,
                "skuid": "SKU_BATCH_1",
                "visual_verified": True,
                "source": "https://detail.1688.com/offer/892914632446.html",
                "spec": "小熊头",
                "checkout": "https://detail.1688.com/offer/892914632446.html",
                "units": 1,
                "paid": 15.5,
            },
            {
                "row": 2,
                "skuid": "SKU_BATCH_2",
                "visual_verified": True,
                "source": "https://detail.1688.com/offer/892914632446.html",
                "spec": "小熊头",
                "checkout": "https://detail.1688.com/offer/892914632446.html",
                "units": 1,
                "paid": 18.0,
                "pdd_fallback_reason": "pdd_no_match",
            },
        ]
        grouped = split_batch_decisions_by_task(bm, batch_decs)
        assert list(grouped.keys()) == ["YD-20261207-CG-000013", "YD-20261207-CG-000014"]
        assert grouped["YD-20261207-CG-000014"][0]["yuandian_item_id"] == 302
        assert grouped["YD-20261207-CG-000014"][0]["task_row_index"] == 1
        assert grouped["YD-20261207-CG-000014"][0]["evidence_row"] == 2

        # Row 2 (PDD-first shampoo) falling back to 1688 MUST require R2.json (batch row 2), NOT R1.json!
        pdd_kw = bwd / "pdd_kw"
        pdd_kw.mkdir()
        (pdd_kw / "R1.json").write_text(json.dumps({"blocked": False, "cands": []}), encoding="utf-8")
        expect_raises(
            lambda: prepare_patch_operations(t2, grouped["YD-20261207-CG-000014"], card_index, pdd_dirs=[pdd_kw]),
            "PDD-First Round-1 Gate",
        )
        (pdd_kw / "R2.json").write_text(json.dumps({"blocked": False, "cands": []}), encoding="utf-8")
        ops_t1 = prepare_patch_operations(t1, grouped["YD-20261207-CG-000013"], card_index, pdd_dirs=[pdd_kw])
        ops_t2 = prepare_patch_operations(t2, grouped["YD-20261207-CG-000014"], card_index, pdd_dirs=[pdd_kw])
        assert ops_t1[0][1] == 301 and ops_t2[0][1] == 302

        # Duplicate & wrong-SKUID batch decisions must be rejected
        expect_raises(lambda: split_batch_decisions_by_task(bm, [batch_decs[0], batch_decs[0]]), "Duplicate batch decision")
        expect_raises(lambda: split_batch_decisions_by_task(bm, [dict(batch_decs[0], skuid="WRONG_SKU")]), "row/SKUID mismatch")

    # 17. Watcher short-window coalescing & persistent duty session reuse tests
    watcher_dir = Path.home() / ".gemini/config/sidecars/yuandian-procurement-watcher"
    if (watcher_dir / "watcher.py").is_file():
        import datetime as _dt
        sys.path.insert(0, str(watcher_dir))
        import watcher as _w

        base_ts = 1796650000.0
        def _iso(ts_val: float) -> str:
            return _dt.datetime.fromtimestamp(ts_val, tz=_dt.timezone.utc).isoformat()

        d_cfg = {
            "batch_small_order_threshold": 5,
            "batch_debounce_seconds": 150,
            "batch_max_wait_seconds": 360,
            "batch_max_items": 20,
            "batch_max_orders": 15,
            "batch_group_by_store": True,
            "session_reuse_enabled": True,
            "session_max_items": 40,
            "session_max_batches": 6,
            "session_max_age_hours": 24,
            "session_max_transcript_bytes": 650000,
            "session_max_steps": 140,
        }
        # 17a. Normal 5-item order dispatches immediately (0 wait)
        ok_big, b_big, r_big = _w.select_batch_for_dispatch(
            [{"task_no": "YD-1", "platform": "qnh", "store_id": "S1", "store_name": "A店", "valid_count": 5, "created_at": _iso(base_ts - 5)}],
            d_cfg, now_ts=base_ts,
        )
        assert ok_big is True and len(b_big) == 1 and r_big == "normal_or_large_order"

        # 17b. Rapid 1-item trickles (latest 20s ago, oldest 45s ago) hold & coalesce
        trickles = [
            {"task_no": f"YD-{i:02d}", "platform": "qnh", "store_id": "S1", "store_name": "A店", "valid_count": 1, "created_at": _iso(base_ts - 45 + i * 3)}
            for i in range(1, 9)
        ]
        # Add another store B order -> should NOT mix with store A
        trickles.append({"task_no": "YD-99", "platform": "qnh", "store_id": "S2", "store_name": "B店", "valid_count": 1, "created_at": _iso(base_ts - 30)})
        ok_hold, b_hold, r_hold = _w.select_batch_for_dispatch(trickles, d_cfg, now_ts=base_ts)
        assert ok_hold is False and len(b_hold) == 8 and all(x["store_id"] == "S1" for x in b_hold) and "coalescing" in r_hold

        # 17c. After quiet window (>=150s since latest), dispatches all 8 together!
        ok_go, b_go, r_go = _w.select_batch_for_dispatch(trickles, d_cfg, now_ts=base_ts + 160)
        assert ok_go is True and len(b_go) == 8 and "quiet_window_elapsed" in r_go

        # 17d. Continuous trickling hits max_wait_seconds (360s) -> anti-starvation dispatch
        trickles_cont = [
            {"task_no": "YD-01", "platform": "qnh", "store_id": "S1", "store_name": "A店", "valid_count": 1, "created_at": _iso(base_ts - 370)},
            {"task_no": "YD-02", "platform": "qnh", "store_id": "S1", "store_name": "A店", "valid_count": 1, "created_at": _iso(base_ts - 10)},
        ]
        ok_mw, b_mw, r_mw = _w.select_batch_for_dispatch(trickles_cont, d_cfg, now_ts=base_ts)
        assert ok_mw is True and len(b_mw) == 2 and "max_wait_elapsed" in r_mw

        # 17e. Duty session reuse & rotation boundaries
        w_cfg = {"dispatch": d_cfg}
        st_clean = {
            "duty_session": {
                "conversation_id": "00000000-0000-0000-0000-000000000001",
                "created_ts": base_ts - 1800,
                "items_processed": 10,
                "batches_processed": 2,
                "needs_rotate": False,
            }
        }
        assert _w.should_reuse_duty_session(w_cfg, st_clean, 9, now_ts=base_ts, run_state="RUN_STATE_IDLE")[0] is True
        assert _w.should_reuse_duty_session(w_cfg, st_clean, 9, now_ts=base_ts, run_state="RUN_STATE_RUNNING")[0] is False
        assert _w.should_reuse_duty_session(w_cfg, st_clean, 35, now_ts=base_ts, run_state="RUN_STATE_IDLE")[0] is False
        st_rot = {"duty_session": dict(st_clean["duty_session"], needs_rotate=True)}
        assert _w.should_reuse_duty_session(w_cfg, st_rot, 5, now_ts=base_ts, run_state="RUN_STATE_IDLE")[0] is False
        assert _w._active_task_nos({"task_no": "YD-12"}) == ["YD-12"]
        assert _w._active_task_nos({"task_no": "YD-13", "task_nos": ["YD-13", "YD-14"]}) == ["YD-13", "YD-14"]

        # 18. Auto-deliver zero-matched & verified tiny-cost upgrades
        ok0_allow, r0_allow = evaluate_auto_deliver_gate(
            dict(base_rep, counts={"matched": 0, "unmatched": 5, "pending": 0}),
            allow_zero_matched=True,
        )
        assert ok0_allow is True and r0_allow == []
        # Still blocks if pending > 0 or server checks failed even with allow_zero_matched=True
        ok0_pend, _ = evaluate_auto_deliver_gate(
            dict(base_rep, counts={"matched": 0, "unmatched": 4, "pending": 1}),
            allow_zero_matched=True,
        )
        assert ok0_pend is False
        ok0_srv, _ = evaluate_auto_deliver_gate(
            dict(base_rep, counts={"matched": 0, "unmatched": 5, "pending": 0}, server_all_passed=False),
            allow_zero_matched=True,
        )
        assert ok0_srv is False

        tc_task = {
            "task_no": "YD-TC-1",
            "status": "ready_to_deliver",
            "red_team_checks": {"zero_manual_notes": True, "unit_price_formula": True, "supply_url_valid": True, "checkout_url_valid": True},
            "items": [
                {
                    "id": 1, "row_index": 1, "skuid": "SKU_BULK_OK", "product_name": "小皮筋", "spec_name": "1根",
                    "retail_price": 10.0, "supply_url": "https://detail.1688.com/offer/1.html",
                    "supply_spec": "100根装", "channel": "1688", "order_ratio": 100, "purchase_price": 2.0, "match_status": "matched",
                },
                {
                    "id": 2, "row_index": 2, "skuid": "SKU_BAD_TC", "product_name": "湿巾", "spec_name": "80抽",
                    "retail_price": 12.0, "supply_url": "https://detail.1688.com/offer/2.html",
                    "supply_spec": "80抽", "channel": "1688", "order_ratio": 80, "purchase_price": 5.0, "match_status": "matched",
                },
            ],
        }
        rep_tc_raw = run_yuandian_redteam_audit(tc_task)
        assert len(rep_tc_raw["tiny_cost_suspects"]) == 2
        rep_tc_v = run_yuandian_redteam_audit(tc_task, verified_tiny_cost_skuids={"SKU_BULK_OK"})
        assert len(rep_tc_v["tiny_cost_suspects"]) == 1 and len(rep_tc_v["tiny_cost_verified"]) == 1
        rep_tc_all_v = run_yuandian_redteam_audit(tc_task, verified_tiny_cost_skuids={"SKU_BULK_OK", "SKU_BAD_TC"})
        assert len(rep_tc_all_v["tiny_cost_suspects"]) == 0 and evaluate_auto_deliver_gate(rep_tc_all_v)[0] is True

        # 19. OS-level channel mutex (real cross-process contention + auto-release) & risk halt markers
        import os as _os
        import subprocess as _sub
        from lib.channel_lock import (
            acquire_channel_lock,
            clear_risk_halt_marker,
            is_channel_locked,
            read_risk_halt_marker,
            write_risk_halt_marker,
        )

        with tempfile.TemporaryDirectory() as ltd:
            old_env = _os.environ.get("PDDAUTO_LOCK_DIR")
            _os.environ["PDDAUTO_LOCK_DIR"] = ltd
            try:
                assert is_channel_locked("1688")[0] is False
                holder_code = "\n".join([
                    "import sys, time",
                    f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})",
                    "from lib.channel_lock import acquire_channel_lock",
                    "with acquire_channel_lock('1688', owner='child_test', quiet=True):",
                    "    print('LOCKED', flush=True)",
                    "    time.sleep(0.55)",
                ])
                child = _sub.Popen(
                    [sys.executable, "-c", holder_code],
                    stdout=_sub.PIPE,
                    stderr=_sub.PIPE,
                    text=True,
                    env=dict(_os.environ, PDDAUTO_LOCK_DIR=ltd),
                )
                ready_line = child.stdout.readline().strip() if child.stdout else ""
                assert ready_line == "LOCKED", f"child failed to lock: {ready_line}"
                locked_now, meta_now = is_channel_locked("1688")
                assert locked_now is True and meta_now.get("owner") == "child_test"
                expect_raises(
                    lambda: acquire_channel_lock("1688", owner="parent_timeout", timeout_seconds=0.12, quiet=True).__enter__(),
                    "Timed out",
                )
                with acquire_channel_lock("1688", owner="parent_wait", timeout_seconds=3.0, quiet=True):
                    pass
                child.wait(timeout=3.0)
                assert is_channel_locked("1688")[0] is False

                # Risk halt markers
                wd_m = Path(ltd) / "run_wd"
                write_risk_halt_marker(wd_m, "1688", "1688_img_challenge", 9, "R1")
                mk = read_risk_halt_marker(wd_m)
                assert mk is not None and mk["channel"] == "1688" and mk["exit_code"] == 9
                clear_risk_halt_marker(wd_m, channel="pdd")  # wrong channel must NOT clear 1688 halt
                assert read_risk_halt_marker(wd_m) is not None
                clear_risk_halt_marker(wd_m, channel="1688")
                assert read_risk_halt_marker(wd_m) is None
            finally:
                if old_env is None:
                    _os.environ.pop("PDDAUTO_LOCK_DIR", None)
                else:
                    _os.environ["PDDAUTO_LOCK_DIR"] = old_env

        # 20. Watcher strict per-order completion lock, no-CAPTCHA-waitout halt, & safe auto-resume tests
        strict_cfg = {
            "strict_order_completion_lock": True,
            "release_lock_statuses": ["completed", "cancelled"],
            "max_active_minutes": 0,
            "idle_grace_minutes": 10,
            "auto_resume_enabled": True,
            "auto_resume_max_no_progress_retries": 2,
            "auto_resume_cooldown_minutes": 5,
        }
        act_big = {
            "batch_id": "YD-BIG",
            "task_no": "YD-BIG",
            "task_nos": ["YD-BIG"],
            "started_ts": base_ts - 10 * 3600,  # 10 hours elapsed!
        }
        # 20a. 10-hour marathon still running -> MUST keep waiting (never 2h forced unlock!)
        r20a = _w.evaluate_active_job_reconciliation(
            act_big, {"YD-BIG": {"status": "sourcing", "matched_count": 2000, "unmatched_count": 100}},
            strict_cfg, run_state="RUN_STATE_RUNNING", age_sec=5.0, channel_busy=True, hard_halt=(False, ""), now_ts=base_ts,
        )
        assert r20a["action"] == "wait_active"

        # 20b. Brief timer sleep (RUN_STATE_IDLE for 3 min < 10 min grace) -> STILL wait_active!
        r20b = _w.evaluate_active_job_reconciliation(
            act_big, {"YD-BIG": {"status": "sourcing", "matched_count": 2000, "unmatched_count": 100}},
            strict_cfg, run_state="RUN_STATE_IDLE", age_sec=180.0, channel_busy=False, hard_halt=(False, ""), now_ts=base_ts,
        )
        assert r20b["action"] == "wait_active"

        # 20c. Parked at ready_to_deliver -> strict lock HELD until completed/cancelled!
        r20c = _w.evaluate_active_job_reconciliation(
            act_big, {"YD-BIG": {"status": "ready_to_deliver", "matched_count": 2880, "unmatched_count": 0}},
            strict_cfg, run_state="RUN_STATE_IDLE", age_sec=900.0, channel_busy=False, hard_halt=(False, ""), now_ts=base_ts,
        )
        assert r20c["action"] == "hold_ready_to_deliver"

        # 20d. Completed or cancelled -> release_completed!
        r20d = _w.evaluate_active_job_reconciliation(
            act_big, {"YD-BIG": {"status": "completed", "matched_count": 2880, "unmatched_count": 0}},
            strict_cfg, run_state="RUN_STATE_IDLE", age_sec=900.0, channel_busy=False, hard_halt=(False, ""), now_ts=base_ts,
        )
        assert r20d["action"] == "release_completed"

        # 20e. Stopped on CAPTCHA/slider hard halt -> hold_hard_halt (NEVER auto-resume / NEVER wait out CAPTCHA!)
        r20e = _w.evaluate_active_job_reconciliation(
            act_big, {"YD-BIG": {"status": "sourcing", "matched_count": 2100, "unmatched_count": 0}},
            strict_cfg, run_state="RUN_STATE_IDLE", age_sec=900.0, channel_busy=False,
            hard_halt=(True, "risk_marker:1688:1688_img_challenge:rc=9"), now_ts=base_ts,
        )
        assert r20e["action"] == "hold_hard_halt"

        # 20f. Non-risk interruption after >10m idle -> auto_resume (with progress & max-retry cap)
        r20f = _w.evaluate_active_job_reconciliation(
            act_big, {"YD-BIG": {"status": "sourcing", "matched_count": 2100, "unmatched_count": 0}},
            strict_cfg, run_state="RUN_STATE_IDLE", age_sec=900.0, channel_busy=False, hard_halt=(False, ""), now_ts=base_ts,
        )
        assert r20f["action"] == "auto_resume" and r20f["next_no_progress"] == 0

        # 20g. Exceeding max consecutive no-progress retries -> hold_max_resumes_reached
        act_stuck = dict(act_big, last_resume_done_items=2100, no_progress_resumes=2, last_resume_ts=base_ts - 600)
        r20g = _w.evaluate_active_job_reconciliation(
            act_stuck, {"YD-BIG": {"status": "sourcing", "matched_count": 2100, "unmatched_count": 0}},
            strict_cfg, run_state="RUN_STATE_IDLE", age_sec=900.0, channel_busy=False, hard_halt=(False, ""), now_ts=base_ts,
        )
        assert r20g["action"] == "hold_max_resumes_reached"

        # 20h. Transient API failure (empty status) -> wait_status_unknown (never release or resume)
        r20h = _w.evaluate_active_job_reconciliation(
            act_big, {"YD-BIG": {"status": ""}},
            strict_cfg, run_state="RUN_STATE_IDLE", age_sec=900.0, channel_busy=False, hard_halt=(False, ""), now_ts=base_ts,
        )
        assert r20h["action"] == "wait_status_unknown"

    # 21. v4.4.2 Stale PDD checkout_url clear sweep & red-team hard block
    stale_task = {
        "task_no": "YD-20261217-CG-STALE1",
        "status": "ready_to_deliver",
        "current_staff": {"id": 1, "name": "admin"},
        "red_team_checks": {
            "zero_manual_notes": True,
            "unit_price_formula": True,
            "supply_url_valid": True,
            "checkout_url_valid": True,
        },
        "items": [
            {
                "id": 901,
                "row_index": 1,
                "skuid": "SKU_POOL_1",
                "product_name": "发箍",
                "spec_name": "黑色",
                "retail_price": 8.9,
                "channel": "pdd",
                "match_status": "matched",
                "supply_url": "https://mobile.yangkeduo.com/goods.html?goods_id=744856939159",
                "supply_spec": "细波点发箍（黑色）",
                "checkout_url": "https://mobile.yangkeduo.com/order_checkout.html?goods_id=744856939159&sku_id=1732690865065&goods_number=1",
                "order_ratio": 1,
                "purchase_price": 3.22,
                "assignee_staff_id": None,
            },
            {
                "id": 902,
                "row_index": 2,
                "skuid": "SKU_1688_1",
                "product_name": "螺丝刀",
                "spec_name": "1把",
                "retail_price": 9.9,
                "channel": "1688",
                "match_status": "matched",
                "supply_url": "https://detail.1688.com/offer/892914632446.html",
                "supply_spec": "十字螺丝刀",
                "checkout_url": "https://detail.1688.com/offer/892914632446.html",
                "order_ratio": 1,
                "purchase_price": 2.5,
                "assignee_staff_id": None,
            },
        ],
    }
    stale_ops = collect_stale_pdd_checkout_clear_ops(stale_task)
    assert len(stale_ops) == 1
    assert stale_ops[0][0] == 1 and stale_ops[0][1] == 901
    assert stale_ops[0][3]["checkout_url"] == ""
    assert stale_ops[0][3]["supply_url"] == "https://mobile.yangkeduo.com/goods.html?goods_id=744856939159"
    assert stale_ops[0][3]["supply_spec"] == "细波点发箍（黑色）"
    assert stale_ops[0][3]["order_ratio"] == 1 and stale_ops[0][3]["purchase_price"] == 3.22

    rep_stale = run_yuandian_redteam_audit(stale_task)
    assert len(rep_stale["pdd_stale_checkout_urls"]) == 1
    ok_stale, reasons_stale = evaluate_auto_deliver_gate(rep_stale)
    assert ok_stale is False and any("pdd_stale_checkout_urls" in x for x in reasons_stale)

    # Once cleared, red-team passes & auto-deliver unlocks
    stale_task["items"][0]["checkout_url"] = ""
    rep_clean = run_yuandian_redteam_audit(stale_task)
    assert len(rep_clean["pdd_stale_checkout_urls"]) == 0
    ok_clean, reasons_clean = evaluate_auto_deliver_gate(rep_clean)
    assert ok_clean is True and reasons_clean == []

    # 22. v4.5 Packaging/gift box with store-assembled fresh/fruit spec MUST NOT route to combo/fresh
    assert classify_route("颜色随机平安果包装盒手提创意圣诞礼品盒  1个", "礼盒+富士苹果") == "1688"
    assert classify_route("圣诞礼品盒平安果盒手提包装盒", "礼盒+新鲜水果+红富士苹果") == "1688"
    assert classify_route("生日手提礼品袋包装袋", "礼袋+糖果组合") == "1688"
    # True combos & true fresh produce still route properly
    assert classify_route("礼盒组合套装组合", "1套") == "combo"
    assert classify_route("新鲜水果 红富士苹果 5斤装", "5斤") == "fresh"

    # 23. v4.5.1 Low-margin (<50%) central-pool pre-matched rows are auto-pulled for re-search & multi-link compare
    pool_recheck_task = {
        "task_no": "YD-20261217-CG-POOL50",
        "platform": "qnh",
        "store_id": "1010574",
        "store_name": "测试门店",
        "status": "sourcing",
        "directed_service": "pdd_only",
        "items": [
            {
                "id": 1001, "row_index": 1, "skuid": "SKU_HIGH_POOL", "spuid": "SPU1",
                "product_name": "发箍", "spec_name": "黑色", "retail_price": 10.0,
                "channel": "pdd", "match_status": "matched", "match_source": "pool_exact",
                "supply_url": "https://mobile.yangkeduo.com/goods.html?goods_id=111111",
                "supply_spec": "黑色", "order_ratio": 1, "purchase_price": 4.0, "unit_purchase_price": 4.0,
            },
            {
                "id": 1002, "row_index": 2, "skuid": "SKU_LOW_POOL", "spuid": "SPU2",
                "product_name": "jk两件套", "spec_name": "XL", "retail_price": 59.9,
                "channel": "pdd", "match_status": "matched", "match_source": "pool_exact",
                "supply_url": "https://mobile.yangkeduo.com/goods.html?goods_id=222222",
                "supply_spec": "套装; XL", "order_ratio": 1, "purchase_price": 35.0, "unit_purchase_price": 35.0,
            },
            {
                "id": 1003, "row_index": 3, "skuid": "SKU_PENDING", "spuid": "SPU3",
                "product_name": "平安果包装盒", "spec_name": "礼盒+富士苹果", "retail_price": 12.9,
                "channel": "pdd", "match_status": "pending",
            },
        ],
    }
    with tempfile.TemporaryDirectory() as td:
        m_pool = build_manifest_from_task(pool_recheck_task, Path(td), only_pending=True, download_images=False)
        assert m_pool["total"] == 2
        assert m_pool["low_margin_recheck_count"] == 1
        assert [r["skuid"] for r in m_pool["rows"]] == ["SKU_LOW_POOL", "SKU_PENDING"]
        assert m_pool["rows"][0]["recheck_reason"] == "pool_margin_below_50"
        assert m_pool["rows"][1]["route"] == "pdd"  # NOT combo/fresh!

    # 24. v4.5.1 Margin Floor (<20% HARD REJECT) & <50% Multi-Link Comparison Gate (Yuandian + Excel)
    margin_task = {
        "task_no": "YD-20261217-CG-MARGIN",
        "platform": "qnh",
        "status": "ready_to_deliver",
        "current_staff": {"id": 1, "name": "admin"},
        "red_team_checks": {
            "zero_manual_notes": True,
            "unit_price_formula": True,
            "supply_url_valid": True,
            "checkout_url_valid": True,
        },
        "items": [
            {
                "id": 2001, "row_index": 1, "skuid": "SKU_M1", "spuid": "SPU_M1",
                "product_name": "JK两件套", "spec_name": "XL", "retail_price": 59.9,
                "channel": "pdd", "match_status": "pending", "assignee_staff_id": None,
            },
        ],
    }
    # 24a. 17.2% margin (<20%) -> HARD REJECTED!
    dec_below20 = [{
        "row": 1, "skuid": "SKU_M1", "visual_verified": True,
        "source": "https://mobile.yangkeduo.com/goods.html?goods_id=636220041398",
        "spec": "套装; XL", "checkout": "", "units": 1, "paid": 49.6,
    }]
    expect_raises(lambda: prepare_patch_operations(margin_task, dec_below20, {}), "Margin Floor Gate <20%")
    # Even with low_margin_compared=True, <20% is STILL hard rejected!
    expect_raises(
        lambda: prepare_patch_operations(margin_task, [dict(dec_below20[0], low_margin_compared=True)], {}),
        "Margin Floor Gate <20%",
    )
    # 24b. 38% margin (20%<=m<50%) without low_margin_compared=True -> REJECTED!
    dec_38 = [dict(dec_below20[0], paid=37.1)]
    expect_raises(lambda: prepare_patch_operations(margin_task, dec_38, {}), "Low-Margin Multi-Link Compare Gate <50%")
    # 24c. 38% margin WITH low_margin_compared=True -> ALLOWED!
    ops_38 = prepare_patch_operations(margin_task, [dict(dec_38[0], low_margin_compared=True)], {})
    assert len(ops_38) == 1 and ops_38[0][3]["purchase_price"] == 37.1
    # 24d. Dropping <20% SKU as unmatched -> ALLOWED!
    ops_drop = prepare_patch_operations(
        margin_task,
        [{"row": 1, "skuid": "SKU_M1", "status_only": "未匹配", "unmatched_reason": "最低价毛利低于20%，放弃匹配"}],
        {},
    )
    assert len(ops_drop) == 1 and ops_drop[0][3]["match_status"] == "unmatched"
    # 24e. Live red-team audit blocks auto-deliver whenever any matched row has margin < 20%
    bad_live_margin_task = dict(
        margin_task,
        items=[dict(
            margin_task["items"][0],
            match_status="matched",
            supply_url="https://mobile.yangkeduo.com/goods.html?goods_id=636220041398",
            supply_spec="套装; XL",
            checkout_url="",
            order_ratio=1,
            purchase_price=49.6,
        )],
    )
    rep_low20 = run_yuandian_redteam_audit(bad_live_margin_task)
    assert len(rep_low20["below_min_margin_20"]) == 1
    ok_low20, r_low20 = evaluate_auto_deliver_gate(rep_low20)
    assert ok_low20 is False and any("below_min_margin_20" in x for x in r_low20)

    print(json.dumps({"passed": True, "tests": 24}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
