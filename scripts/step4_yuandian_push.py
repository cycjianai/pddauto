#!/usr/bin/env python3
"""
Step 4B (Yuandian SaaS Mode): Push Visually-Verified Decisions to `saas.fuliops.cn/procurement-sourcing`
+ Mandatory Zero-Annotation Spec Gate + Channel Sync + Server & Local Red-Team Verification
+ Guarded Auto-Deliver ("回传客户并结算") (pddauto v4.0).

SAFETY CONTRACT:
  - NEVER calls `/cancel` ("取消订单").
  - With `--auto-deliver` (standard unattended automation mode), calls `/deliver` ONLY when ALL 9
    server & local red-team gates are green (status=ready_to_deliver, pending=0, matched>0,
    server 4/4 red_team_checks passed, 0 channel mismatches, 0 unverified PDD-first 1688,
    0 bad spec annotations, 0 tiny-cost suspects, 0 price inversions). Otherwise brakes safely at
    `ready_to_deliver` ("待回传") for human review.

Usage:
  python3 step4_yuandian_push.py \
    --workdir /abs/path/to/workdir \
    --decisions <workdir>/decisions.json \
    [--task-no YD-20261122-CG-000001] \
    [--acard-dirs "<workdir>/sku_live,<workdir>/acard"] \
    [--port 9222] \
    [--auto-deliver] \
    [--allow-price-inversion-deliver] \
    [--dry-run] \
    [--no-reload]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.cdp_yuandian import YuandianAdminClient
from step4_apply_and_export import (
    ALLOWED_STATUS_ONLY,
    FORBIDDEN_SPEC_PATTERNS,
    _load_1688_card_index,
    collect_pdd_evidence_dirs,
    has_pdd_search_evidence,
    load_manifest_index,
    validate_margin_floor_and_comparison,
    validate_platform_policy_gate,
    validate_verbatim_spec,
)
from step1_prepare import classify_route


def infer_channel(source_url: str, explicit_channel: Optional[str] = None) -> str:
    if explicit_channel:
        c = explicit_channel.strip().lower()
        if c in ("1688", "pdd", "taobao", "jd", "other"):
            return c
    u = (source_url or "").lower()
    if "1688.com" in u:
        return "1688"
    if "yangkeduo.com" in u or "pinduoduo.com" in u:
        return "pdd"
    if "taobao.com" in u or "tmall.com" in u:
        return "taobao"
    if "jd.com" in u:
        return "jd"
    return "other"


def validate_pdd_checkout_url(row: int, checkout: str, source: str = "") -> None:
    """Enforce v4.2 PDD Checkout Gate:
    - PDD rows ONLY require clean `supply_url` (`goods.html?goods_id=...`) + verbatim `supply_spec`;
      leaving `checkout_url` empty (`""`) is the default and is fully allowed.
    - If `checkout` IS explicitly provided (non-empty) for a PDD row, it MUST be a real
      `order_checkout.html?goods_id=<digits>&sku_id=<digits>&goods_number=1` URL without `group_id=`
      (NEVER mirror `goods.html` into `checkout_url`).
    """
    co = str(checkout or "").strip()
    if not co:
        return
    low = co.lower()
    src_low = str(source or "").lower()
    is_pdd = (
        "yangkeduo.com" in low
        or "pinduoduo.com" in low
        or "yangkeduo.com" in src_low
        or "pinduoduo.com" in src_low
    )
    if not is_pdd:
        return
    if "group_id=" in low:
        raise RuntimeError(
            f"Row {row} REJECTED (PDD Checkout Gate): checkout URL must NOT contain group_id: {co}"
        )
    if "order_checkout.html" not in low:
        raise RuntimeError(
            f"Row {row} REJECTED (PDD Checkout Gate): non-empty PDD checkout_url MUST be a real order_checkout.html URL "
            f"(leave checkout empty when only supplying goods.html + spec), NOT goods.html: {co}"
        )
    mg = re.search(r"[?&]goods_id=(\d{6,22})(?:&|$)", co)
    ms = re.search(r"[?&]sku_id=(\d{6,22})(?:&|$)", co)
    if not mg or not ms:
        raise RuntimeError(
            f"Row {row} REJECTED (PDD Checkout Gate): order_checkout.html requires numeric goods_id & sku_id: {co}"
        )


def prepare_patch_operations(
    task: Dict[str, Any],
    decisions: List[Dict[str, Any]],
    card_index: Dict[str, set],
    allow_unverified_spec: bool = False,
    manifest_by_skuid: Optional[Dict[str, Dict[str, Any]]] = None,
    manifest_by_row: Optional[Dict[int, Dict[str, Any]]] = None,
    pdd_dirs: Optional[List[Path]] = None,
) -> List[Tuple[int, int, str, Dict[str, Any]]]:
    """Validate every decision against live task state and build `(row, item_id, skuid, patch_payload)` list."""
    m_by_sk = manifest_by_skuid or {}
    m_by_r = manifest_by_row or {}
    ev_pdd_dirs = pdd_dirs or []
    task_status = str(task.get("status") or "")
    if task_status in ("completed", "cancelled"):
        raise RuntimeError(f"Task {task.get('task_no')} is already finalized (status={task_status}); refusing to edit.")

    current_staff_id = (task.get("current_staff") or {}).get("id")
    by_skuid: Dict[str, Dict[str, Any]] = {}
    by_item_id: Dict[int, Dict[str, Any]] = {}
    by_row: Dict[int, Dict[str, Any]] = {}
    for idx, it in enumerate(task.get("items") or [], start=2):
        r = int(it.get("row_index") or idx)
        by_row[r] = it
        if it.get("id") is not None:
            by_item_id[int(it["id"])] = it
        sk = str(it.get("skuid") or "").strip()
        if sk:
            by_skuid[sk] = it

    ops: List[Tuple[int, int, str, Dict[str, Any]]] = []
    for it in decisions:
        sk_exp = str(it.get("skuid") or "").strip()
        if not sk_exp:
            raise RuntimeError(f"Decision entry missing required 'skuid' lock field: {it}")
        live_item = None
        if it.get("yuandian_item_id") is not None:
            cand = by_item_id.get(int(it["yuandian_item_id"]))
            if cand is None:
                raise RuntimeError(
                    f"Item id {it['yuandian_item_id']} ({sk_exp}) not found in live task {task.get('task_no')}"
                )
            if str(cand.get("skuid") or "").strip() != sk_exp:
                raise RuntimeError(
                    f"Item id/SKUID mismatch in task {task.get('task_no')}: item_id={it['yuandian_item_id']} "
                    f"has live skuid={cand.get('skuid')!r}, decisions has {sk_exp!r}"
                )
            live_item = cand
        else:
            live_item = by_skuid.get(sk_exp)
        if live_item is None:
            raise RuntimeError(f"SKUID {sk_exp} not found in live task {task.get('task_no')}")

        live_row = int(live_item.get("row_index") or 0)
        expected_live_row = it.get("task_row_index") if it.get("task_row_index") is not None else it.get("row")
        if expected_live_row is not None and live_row and int(expected_live_row) != live_row:
            raise RuntimeError(
                f"Row/SKUID mismatch for {sk_exp}: decisions has row={expected_live_row}, live task has row_index={live_row}"
            )
        row_num = int(it.get("evidence_row") or it.get("row") or live_row or 0)

        assignee_id = live_item.get("assignee_staff_id")
        if assignee_id and current_staff_id and assignee_id != current_staff_id:
            raise RuntimeError(
                f"Row {row_num} ({sk_exp}) is claimed by another staff_id={assignee_id} (current={current_staff_id})"
            )

        item_id = int(live_item["id"])

        # Unmatched / combo / fresh status-only decision
        if it.get("status_only") or it.get("match_status") == "unmatched":
            st = str(it.get("status_only") or "未匹配").strip()
            if it.get("status_only") and st not in ALLOWED_STATUS_ONLY:
                raise RuntimeError(f"Row {row_num} invalid status_only '{st}', allowed: {sorted(ALLOWED_STATUS_ONLY)}")
            reason = str(it.get("unmatched_reason") or ("" if st in ("未匹配", "不匹配") else st)).strip()
            payload = {
                "supply_url": "",
                "supply_spec": "",
                "checkout_url": "",
                "order_ratio": None,
                "purchase_price": None,
                "match_status": "unmatched",
                "unmatched_reason": reason,
            }
            ops.append((row_num, item_id, sk_exp, payload))
            continue

        # Matched decision: MUST pass visual_verified + verbatim spec + valid URLs + positive numbers
        if it.get("visual_verified") is not True:
            raise RuntimeError(f"Row {row_num} ({sk_exp}) rejected: missing 'visual_verified': true (blind writes prohibited!)")

        source = str(it.get("source") or "").strip()
        spec = str(it.get("spec") or "").strip("\r\n")
        is_pdd_source = "yangkeduo.com" in source.lower() or "pinduoduo.com" in source.lower()
        checkout = str(it.get("checkout") or ("" if is_pdd_source else source)).strip()
        if not re.match(r"^https?://\S+$", source, re.I):
            raise RuntimeError(f"Row {row_num} invalid supply_url: {source!r}")
        if is_pdd_source:
            validate_pdd_checkout_url(row_num, checkout, source=source)
            # Latest PDD sourcing policy: always overwrite all 6 supply fields and force PDD checkout_url empty ("")
            # so historical pre-maintenance checkout links never override freshly maintained supply_url + supply_spec.
            checkout = ""
        elif not re.match(r"^https?://\S+$", checkout, re.I):
            raise RuntimeError(f"Row {row_num} invalid checkout_url: {checkout!r}")
        if not spec.strip():
            raise RuntimeError(f"Row {row_num} empty supply_spec")

        validate_verbatim_spec(
            row=row_num,
            source=source,
            spec=spec,
            card_index=card_index,
            allow_unverified_spec=allow_unverified_spec,
        )
        validate_pdd_checkout_url(row_num, checkout, source=source)

        # HARD GATE (v3.4): Round-1 PDD Lock for food/FMCG — block 1688 without real PDD disk evidence + fallback reason
        live_cat = " ".join(
            str(live_item.get(k) or "").strip()
            for k in ("category", "category_name", "cat1", "cat2", "cat3", "first_category", "second_category")
            if live_item.get(k)
        )
        validate_platform_policy_gate(
            row=row_num,
            skuid=sk_exp,
            name=str(live_item.get("product_name") or "").strip(),
            spec=str(live_item.get("spec_name") or "").strip(),
            source=source,
            retail=Decimal(str(live_item.get("retail_price") or 0)),
            decision_item=it,
            manifest_by_skuid=m_by_sk,
            manifest_by_row=m_by_r,
            pdd_dirs=ev_pdd_dirs,
            category=live_cat,
        )

        units = Decimal(str(it["units"]))
        paid = Decimal(str(it["paid"]))
        if units <= 0 or paid <= 0:
            raise RuntimeError(f"Row {row_num} invalid units={units} or paid={paid}")

        # HARD GATE (v4.5): Margin Floor (<20% drop) & <30% Multi-Link Comparison Gate
        validate_margin_floor_and_comparison(
            row=row_num,
            skuid=sk_exp,
            retail=Decimal(str(live_item.get("retail_price") or 0)),
            units=units,
            paid=paid,
            decision_item=it,
        )

        channel = infer_channel(source, it.get("channel"))
        directed_service = str(task.get("directed_service") or "").strip().lower()
        if directed_service == "pdd_only" and channel != "pdd":
            raise RuntimeError(
                f"Row {row_num} ({sk_exp}) rejected: task {task.get('task_no')} is directed_service='pdd_only' "
                f"(定向·全部找拼多多), non-PDD link ({channel}: {source!r}) is strictly prohibited!"
            )
        if directed_service == "1688_only" and channel != "1688":
            raise RuntimeError(
                f"Row {row_num} ({sk_exp}) rejected: task {task.get('task_no')} is directed_service='1688_only', "
                f"non-1688 link ({channel}: {source!r}) is strictly prohibited!"
            )
        ratio_val: Any = int(units) if units == int(units) else float(units)
        price_val = float(paid.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

        payload = {
            "supply_url": source,
            "supply_spec": spec,
            "checkout_url": checkout,
            "order_ratio": ratio_val,
            "purchase_price": price_val,
            "channel": channel,
            "match_status": "matched",
            "unmatched_reason": "",
        }
        ops.append((row_num, item_id, sk_exp, payload))

    return ops


def collect_stale_pdd_checkout_clear_ops(
    task: Dict[str, Any],
    exclude_item_ids: Optional[set] = None,
) -> List[Tuple[int, int, str, Dict[str, Any]]]:
    """Find matched PDD rows on the live task that still carry a non-empty checkout_url
    (e.g. legacy pool pre-matches or pre-maintenance values) and build full-field PATCH
    payloads that overwrite supply fields cleanly with `checkout_url=""`.
    """
    task_status = str(task.get("status") or "")
    if task_status in ("completed", "cancelled"):
        return []
    excluded = set(int(x) for x in (exclude_item_ids or set()))
    current_staff_id = (task.get("current_staff") or {}).get("id")
    ops: List[Tuple[int, int, str, Dict[str, Any]]] = []
    for idx, it in enumerate(task.get("items") or [], start=1):
        if str(it.get("match_status") or "") != "matched":
            continue
        item_id = int(it.get("id") or 0)
        if not item_id or item_id in excluded:
            continue
        src = str(it.get("supply_url") or "").strip()
        co = str(it.get("checkout_url") or "").strip()
        ch = infer_channel(src, it.get("channel"))
        if ch != "pdd" or not co:
            continue
        assignee_id = it.get("assignee_staff_id")
        if assignee_id and current_staff_id and assignee_id != current_staff_id:
            continue
        spec = str(it.get("supply_spec") or "").strip("\r\n")
        if not src or not spec.strip():
            continue
        try:
            units = Decimal(str(it.get("order_ratio")))
            paid = Decimal(str(it.get("purchase_price")))
        except Exception:
            continue
        if units <= 0 or paid <= 0:
            continue
        ratio_val: Any = int(units) if units == int(units) else float(units)
        price_val = float(paid.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        row_num = int(it.get("row_index") or idx)
        skuid = str(it.get("skuid") or "").strip()
        payload = {
            "supply_url": src,
            "supply_spec": spec,
            "checkout_url": "",
            "order_ratio": ratio_val,
            "purchase_price": price_val,
            "channel": "pdd",
            "match_status": "matched",
            "unmatched_reason": "",
        }
        ops.append((row_num, item_id, skuid, payload))
    return ops


def split_batch_decisions_by_task(
    manifest: Dict[str, Any],
    decisions: List[Dict[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Partition a unified batch decisions.json into per-task decision lists with strict row+skuid+item_id locking."""
    rows = manifest.get("rows") or []
    by_row: Dict[int, Dict[str, Any]] = {}
    by_skuid_rows: Dict[str, List[Dict[str, Any]]] = {}
    for m_row in rows:
        r = int(m_row["row"])
        by_row[r] = m_row
        sk = str(m_row.get("skuid") or "").strip()
        if sk:
            by_skuid_rows.setdefault(sk, []).append(m_row)

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    seen_item_keys: set[Tuple[str, int]] = set()
    for d in decisions:
        sk = str(d.get("skuid") or "").strip()
        if not sk:
            raise RuntimeError(f"Batch decision missing required 'skuid' lock field: {d}")
        m_row: Optional[Dict[str, Any]] = None
        if d.get("row") is not None:
            cand = by_row.get(int(d["row"]))
            if cand is None:
                raise RuntimeError(f"Batch decision row={d['row']} (skuid={sk}) not found in batch manifest.json")
            if str(cand.get("skuid") or "").strip() != sk:
                raise RuntimeError(
                    f"Batch row/SKUID mismatch at row={d['row']}: manifest has skuid={cand.get('skuid')!r}, "
                    f"decisions has {sk!r}"
                )
            m_row = cand
        else:
            cands = by_skuid_rows.get(sk) or []
            if len(cands) == 1:
                m_row = cands[0]
            elif len(cands) > 1:
                raise RuntimeError(
                    f"Batch decision skuid={sk} matches multiple tasks; provide explicit batch 'row' to disambiguate."
                )
            else:
                raise RuntimeError(f"Batch decision skuid={sk} not found in batch manifest.json")

        tno = str(m_row.get("task_no") or "").strip()
        if not tno:
            raise RuntimeError(f"Batch manifest row={m_row.get('row')} missing 'task_no'")
        if d.get("task_no") and str(d["task_no"]).strip() != tno:
            raise RuntimeError(
                f"Batch task_no mismatch at row={m_row.get('row')} ({sk}): "
                f"decisions has {d['task_no']!r}, manifest has {tno!r}"
            )
        item_id = int(m_row["yuandian_item_id"])
        key = (tno, item_id)
        if key in seen_item_keys:
            raise RuntimeError(f"Duplicate batch decision for task={tno} item_id={item_id} skuid={sk}")
        seen_item_keys.add(key)

        item_dec = dict(d)
        item_dec["task_no"] = tno
        item_dec["yuandian_item_id"] = item_id
        item_dec["task_row_index"] = int(m_row.get("task_row_index") or 1)
        item_dec["evidence_row"] = int(m_row["row"])
        item_dec["row"] = int(m_row["row"])
        grouped.setdefault(tno, []).append(item_dec)

    # Keep deterministic manifest task_nos order
    ordered: Dict[str, List[Dict[str, Any]]] = {}
    for tno in (manifest.get("task_nos") or []):
        if tno in grouped:
            ordered[tno] = grouped[tno]
    for tno, items in grouped.items():
        if tno not in ordered:
            ordered[tno] = items
    return ordered


def run_yuandian_redteam_audit(
    task: Dict[str, Any],
    manifest_by_skuid: Optional[Dict[str, Dict[str, Any]]] = None,
    manifest_by_row: Optional[Dict[int, Dict[str, Any]]] = None,
    pdd_dirs: Optional[List[Path]] = None,
    evidence_row_by_item_id: Optional[Dict[int, int]] = None,
    verified_tiny_cost_skuids: Optional[set] = None,
) -> Dict[str, Any]:
    """Run local + server red-team integrity checks on the live Yuandian task snapshot."""
    server_checks = dict(task.get("red_team_checks") or {})
    bad_spec_annotations = []
    tiny_cost = []
    tiny_cost_verified_rows = []
    single_pack_low = []
    below_min_margin_20 = []
    low_margin_under_30 = []
    inversions = []
    channel_mismatches = []
    directed_channel_violations = []
    pdd_first_unverified_1688 = []
    pdd_stale_checkout_urls = []
    directed_service = str(task.get("directed_service") or "").strip().lower()
    counts = {"matched": 0, "unmatched": 0, "pending": 0}
    m_by_sk = manifest_by_skuid or {}
    m_by_r = manifest_by_row or {}
    ev_pdd_dirs = pdd_dirs or []
    verified_tc_set = set(str(s).strip() for s in (verified_tiny_cost_skuids or set()) if str(s).strip())

    for it in (task.get("items") or []):
        st = str(it.get("match_status") or "pending")
        counts[st] = counts.get(st, 0) + 1
        if st != "matched":
            continue
        r = int(it.get("row_index") or it.get("id") or 0)
        spec_val = str(it.get("supply_spec") or "")
        src = str(it.get("supply_url") or "")
        ch = str(it.get("channel") or "")
        expected_ch = infer_channel(src)
        if expected_ch in ("1688", "pdd") and ch != expected_ch:
            channel_mismatches.append((r, ch, expected_ch))
        if expected_ch == "pdd":
            co_val = str(it.get("checkout_url") or "").strip()
            if co_val:
                pdd_stale_checkout_urls.append((r, str(it.get("skuid") or "").strip(), co_val[:80]))
        if directed_service == "pdd_only" and expected_ch != "pdd":
            directed_channel_violations.append((r, expected_ch, "pdd_only"))
        elif directed_service == "1688_only" and expected_ch != "1688":
            directed_channel_violations.append((r, expected_ch, "1688_only"))
        if expected_ch == "1688" and ev_pdd_dirs:
            sk = str(it.get("skuid") or "").strip()
            pname = str(it.get("product_name") or "").strip()
            pspec = str(it.get("spec_name") or "").strip()
            ev_r = (evidence_row_by_item_id or {}).get(int(it.get("id") or 0), r)
            m_it = m_by_r.get(ev_r) or m_by_sk.get(sk)
            is_pdd_first = (
                (m_it is not None and (m_it.get("platform_policy") == "pdd_first_lock" or m_it.get("route") == "pdd"))
                or classify_route(pname, pspec) == "pdd"
            )
            if is_pdd_first and not has_pdd_search_evidence(ev_r, ev_pdd_dirs):
                pdd_first_unverified_1688.append((r, sk, pname[:28]))
        for pat, desc in FORBIDDEN_SPEC_PATTERNS:
            if pat.search(spec_val):
                bad_spec_annotations.append((r, desc, spec_val[:50]))
                break
        try:
            retail = float(it.get("retail_price") or 0)
            u = float(it.get("order_ratio") or 1)
            p = float(it.get("purchase_price") or 0)
            uc = p / u
        except Exception:
            continue
        name = str(it.get("product_name") or "")
        if retail > 0:
            margin = (1.0 - uc / retail) * 100.0
            if uc > retail:
                inversions.append((r, retail, round(uc, 3), name[:24]))
            if margin < 20.0:
                below_min_margin_20.append((r, round(margin, 1), retail, round(uc, 3), name[:24]))
            elif margin < 30.0:
                low_margin_under_30.append((r, round(margin, 1), retail, round(uc, 3), name[:24]))
            if retail >= 3.0 and u >= 10 and uc < retail * 0.07:
                sk_tc = str(it.get("skuid") or "").strip()
                entry_tc = (r, retail, u, p, round(uc, 3), name[:24])
                if sk_tc and sk_tc in verified_tc_set:
                    tiny_cost_verified_rows.append(entry_tc)
                else:
                    tiny_cost.append(entry_tc)
            if u == 1 and margin < 25.0:
                single_pack_low.append((r, round(margin, 1), retail, p, name[:24], spec_val[:24]))

    report = {
        "task_no": task.get("task_no"),
        "status": task.get("status"),
        "counts": counts,
        "server_red_team_checks": server_checks,
        "server_all_passed": bool(server_checks) and all(bool(v) for v in server_checks.values()),
        "settlement_preview": task.get("settlement_preview"),
        "directed_service": directed_service,
        "directed_channel_violations": directed_channel_violations,
        "channel_mismatches": channel_mismatches,
        "pdd_first_unverified_1688": pdd_first_unverified_1688,
        "pdd_stale_checkout_urls": pdd_stale_checkout_urls,
        "bad_spec_annotations": bad_spec_annotations,
        "tiny_cost_suspects": tiny_cost,
        "tiny_cost_verified": tiny_cost_verified_rows,
        "single_pack_low_margin": single_pack_low,
        "below_min_margin_20": below_min_margin_20,
        "low_margin_under_30": low_margin_under_30,
        "price_inversions": inversions,
    }
    print("=== YUANDIAN RED-TEAM AUDIT ===")
    print(f"  Task: {report['task_no']} | Status: {report['status']} | Counts: {counts}")
    print(f"  Server Checks: {server_checks} (all_passed={report['server_all_passed']})")
    print(f"  Settlement Preview (NOT auto-settled): {report['settlement_preview']}")
    print(
        f"  channel_mismatches={len(channel_mismatches)} | pdd_first_unverified_1688={len(pdd_first_unverified_1688)} | "
        f"pdd_stale_checkout_urls={len(pdd_stale_checkout_urls)} | "
        f"bad_spec_annotations={len(bad_spec_annotations)} | "
        f"tiny_cost_suspects={len(tiny_cost)} | below_min_margin_20={len(below_min_margin_20)} | "
        f"low_margin_under_30={len(low_margin_under_30)} | single_pack_low_margin={len(single_pack_low)} | "
        f"price_inversions={len(inversions)}"
    )
    for tag, items_list in (
        ("CHANNEL_MISMATCH", channel_mismatches),
        ("PDD_FIRST_UNVERIFIED_1688", pdd_first_unverified_1688),
        ("PDD_STALE_CHECKOUT", pdd_stale_checkout_urls),
        ("BAD_SPEC", bad_spec_annotations),
        ("TINY_COST", tiny_cost),
        ("BELOW_MIN_MARGIN_20", below_min_margin_20),
        ("LOW_MARGIN_UNDER_30", low_margin_under_30),
        ("SINGLE_PACK_LOW", single_pack_low),
        ("INVERSION", inversions),
    ):
        for x in items_list[:10]:
            print(f"   [{tag}] {x}")
    return report


def evaluate_auto_deliver_gate(
    report: Dict[str, Any],
    allow_price_inversion: bool = False,
    allow_zero_matched: bool = False,
) -> Tuple[bool, List[str]]:
    """Evaluate all safety gates before invoking `/deliver` ("回传客户并结算").

    Returns `(can_deliver, blocking_reasons)`. Any non-empty `blocking_reasons` brakes safely at
    `ready_to_deliver` ("待回传") without touching customer billing.
    """
    reasons: List[str] = []
    status = str(report.get("status") or "")
    counts = report.get("counts") or {}
    pending = int(counts.get("pending") or 0)
    matched = int(counts.get("matched") or 0)
    unmatched = int(counts.get("unmatched") or 0)

    if status != "ready_to_deliver":
        reasons.append(f"status_not_ready_to_deliver:{status or 'unknown'}")
    if pending > 0:
        reasons.append(f"pending_items_remaining:{pending}")
    if not report.get("server_all_passed"):
        reasons.append("server_red_team_checks_failed")
    if matched <= 0 and not (allow_zero_matched and unmatched > 0):
        reasons.append("zero_matched_items")
    if report.get("channel_mismatches"):
        reasons.append(f"channel_mismatches:{len(report['channel_mismatches'])}")
    if report.get("directed_channel_violations"):
        reasons.append(f"directed_channel_violations:{len(report['directed_channel_violations'])}")
    if report.get("pdd_first_unverified_1688"):
        reasons.append(f"pdd_first_unverified_1688:{len(report['pdd_first_unverified_1688'])}")
    if report.get("pdd_stale_checkout_urls"):
        reasons.append(f"pdd_stale_checkout_urls:{len(report['pdd_stale_checkout_urls'])}")
    if report.get("bad_spec_annotations"):
        reasons.append(f"bad_spec_annotations:{len(report['bad_spec_annotations'])}")
    if report.get("tiny_cost_suspects"):
        reasons.append(f"tiny_cost_suspects:{len(report['tiny_cost_suspects'])}")
    if report.get("below_min_margin_20"):
        reasons.append(f"below_min_margin_20:{len(report['below_min_margin_20'])}")
    if not allow_price_inversion and report.get("price_inversions"):
        reasons.append(f"price_inversions:{len(report['price_inversions'])}")
    return (len(reasons) == 0), reasons


def _finalize_single_task_audit_and_deliver(
    client: YuandianAdminClient,
    task_no: str,
    live_task: Dict[str, Any],
    args: argparse.Namespace,
    am_sk: Dict[str, Dict[str, Any]],
    am_r: Dict[int, Dict[str, Any]],
    am_pdd: List[Path],
    evidence_row_by_item_id: Optional[Dict[int, int]] = None,
    reload_after_deliver: bool = True,
    verified_tiny_cost_skuids: Optional[set] = None,
) -> Tuple[int, Dict[str, Any]]:
    report = run_yuandian_redteam_audit(
        live_task,
        manifest_by_skuid=am_sk,
        manifest_by_row=am_r,
        pdd_dirs=am_pdd,
        evidence_row_by_item_id=evidence_row_by_item_id,
        verified_tiny_cost_skuids=verified_tiny_cost_skuids,
    )
    report["auto_deliver_requested"] = bool(args.auto_deliver)
    report["auto_delivered"] = False
    report["auto_deliver_blocked_reasons"] = []

    if not report["server_all_passed"]:
        report["final_status"] = str(report.get("status") or "")
        print(
            f"ERROR: Task {task_no} failed one or more Yuandian server red_team_checks! Review and fix before delivery.",
            file=sys.stderr,
        )
        return 2, report

    if args.auto_deliver:
        if report.get("status") == "completed":
            report["auto_delivered"] = True
            report["final_status"] = "completed"
            print(f"YUANDIAN_AUTO_DELIVER_ALREADY_COMPLETED: Task {task_no} is already completed.")
            return 0, report

        can_deliver, block_reasons = evaluate_auto_deliver_gate(
            report,
            allow_price_inversion=bool(args.allow_price_inversion_deliver),
            allow_zero_matched=bool(getattr(args, "allow_zero_matched_deliver", False)),
        )
        if not can_deliver:
            report["auto_deliver_blocked_reasons"] = block_reasons
            report["final_status"] = str(report.get("status") or "")
            print(
                f"YUANDIAN_AUTO_DELIVER_BRAKED: Task {task_no} kept at '{report['final_status']}' for human review; "
                f"reasons={block_reasons}"
            )
            return 0, report

        expected_ver = str(live_task.get("state_version") or "").strip()
        deliver_resp = client.deliver_task(task_no, expected_ver)
        final_task = client.get_task_detail(task_no)
        if reload_after_deliver and not args.no_reload:
            client.reload_tab_silently()
        report["auto_delivered"] = str(final_task.get("status") or "") == "completed"
        report["final_status"] = str(final_task.get("status") or "")
        report["settled_amount"] = final_task.get("settled_amount")
        report["refunded_amount"] = final_task.get("refunded_amount")
        report["settled_at"] = final_task.get("settled_at")
        report["deliver_replay"] = bool(isinstance(deliver_resp, dict) and deliver_resp.get("replay"))
        if not report["auto_delivered"]:
            print(
                f"ERROR: Task {task_no} /deliver returned but live status is '{report['final_status']}' (expected 'completed').",
                file=sys.stderr,
            )
            return 2, report
        print(
            f"YUANDIAN_AUTO_DELIVER_DONE: Task {task_no} delivered & settled "
            f"(status=completed, matched={report['counts'].get('matched')}, "
            f"settled_amount={report['settled_amount']}, refunded_amount={report['refunded_amount']})."
        )
        return 0, report

    report["final_status"] = str(report.get("status") or "")
    return 0, report


def main() -> int:
    ap = argparse.ArgumentParser(description="Step 4B: Push verified decisions to Yuandian SaaS admin (+ optional guarded --auto-deliver, single & batch)")
    ap.add_argument("--workdir", default=None, help="Working directory containing manifest.json / acard / sku_live")
    ap.add_argument("--task-no", default=None, help="Explicit Yuandian task_no (reads from manifest.json or open tab if omitted)")
    ap.add_argument("--decisions", default=None, help="Path to visually-verified decisions.json (required unless --audit-only)")
    ap.add_argument("--acard-dirs", default="", help="Comma-separated dirs with 1688 acard/sku_live JSONs for strict verbatim spec check")
    ap.add_argument("--allow-unverified-spec", action="store_true", help="Emergency bypass for verbatim spec check (NOT recommended)")
    ap.add_argument("--audit-only", action="store_true", help="Skip PATCH writes; audit live Yuandian task state only")
    ap.add_argument("--clear-stale-pdd-checkout", action="store_true", help="Sweep and clear any non-empty checkout_url on matched PDD rows without requiring --decisions")
    ap.add_argument("--auto-deliver", action="store_true", help="Automatically call /deliver (回传客户并结算) if all safety gates pass")
    ap.add_argument("--allow-price-inversion-deliver", action="store_true", help="With --auto-deliver, allow delivery even if verified price_inversions exist")
    ap.add_argument("--allow-zero-matched-deliver", action="store_true", help="With --auto-deliver, allow delivery when all items are verified unmatched (0 pending, server checks green) for automatic full refund")
    ap.add_argument("--dry-run", action="store_true", help="Validate everything & print PATCH payloads without writing to server")
    ap.add_argument("--no-reload", action="store_true", help="Do not silently reload the Yuandian admin tab after push")
    ap.add_argument("--port", type=int, default=None, help="Explicit Chrome remote debugging port (auto-discovers 9222..9229)")
    args = ap.parse_args()

    workdir = Path(args.workdir).resolve() if args.workdir else None
    manifest_data: Optional[Dict[str, Any]] = None
    manifest_p: Optional[Path] = None
    if workdir and (workdir / "manifest.json").is_file():
        manifest_p = workdir / "manifest.json"
        manifest_data = json.loads(manifest_p.read_text(encoding="utf-8"))
    elif args.decisions:
        cand_m = Path(args.decisions).resolve().parent / "manifest.json"
        if cand_m.is_file():
            manifest_p = cand_m
            manifest_data = json.loads(cand_m.read_text(encoding="utf-8"))

    is_batch_mode = bool(
        not args.task_no
        and manifest_data
        and (manifest_data.get("batch_mode") or len(manifest_data.get("task_nos") or []) > 1)
    )

    if is_batch_mode and manifest_data is not None:
        batch_task_nos = [str(x).strip() for x in (manifest_data.get("task_nos") or []) if str(x).strip()]
        if not batch_task_nos:
            raise SystemExit("Batch manifest.json has empty task_nos.")
        ev_row_by_item_id: Dict[int, int] = {
            int(r["yuandian_item_id"]): int(r["row"])
            for r in (manifest_data.get("rows") or [])
            if r.get("yuandian_item_id") is not None and r.get("row") is not None
        }
        am_sk, am_r = load_manifest_index(manifest_p)
        base_dirs = [d for d in (workdir, Path(args.decisions).resolve().parent if args.decisions else None) if d]
        ev_pdd_dirs = collect_pdd_evidence_dirs(base_dirs=base_dirs)

        with YuandianAdminClient(port=args.port) as client:
            target_task_nos = list(batch_task_nos)
            ops_by_task: Dict[str, List[Tuple[int, int, str, Dict[str, Any]]]] = {}
            live_by_task: Dict[str, Dict[str, Any]] = {}
            verified_tc_skuids: set = set()

            if not args.audit_only:
                if not args.decisions:
                    raise SystemExit("Provide --decisions <file.json> or pass --audit-only")
                decisions_p = Path(args.decisions).resolve()
                decisions = json.loads(decisions_p.read_text(encoding="utf-8"))
                if not isinstance(decisions, list):
                    raise ValueError("decisions.json must be a JSON array")
                verified_tc_skuids = {
                    str(d.get("skuid") or "").strip()
                    for d in decisions
                    if isinstance(d, dict) and d.get("tiny_cost_verified") is True and str(d.get("skuid") or "").strip()
                }

                dirs_to_load: List[Path] = [Path(s.strip()).resolve() for s in args.acard_dirs.split(",") if s.strip()]
                for base_dir in base_dirs:
                    for sub in ("sku_live", "acard"):
                        cand = base_dir / sub
                        if cand.is_dir() and cand not in dirs_to_load:
                            dirs_to_load.append(cand)
                card_index = _load_1688_card_index(dirs_to_load)

                grouped = split_batch_decisions_by_task(manifest_data, decisions)
                target_task_nos = list(grouped.keys())
                # Fail-fast validate ALL tasks in the batch before mutating any task
                for tno in target_task_nos:
                    live_t = client.get_task_detail(tno)
                    live_by_task[tno] = live_t
                    dec_ops = prepare_patch_operations(
                        task=live_t,
                        decisions=grouped[tno],
                        card_index=card_index,
                        allow_unverified_spec=args.allow_unverified_spec,
                        manifest_by_skuid=am_sk,
                        manifest_by_row=am_r,
                        pdd_dirs=ev_pdd_dirs,
                    )
                    stale_pdd_ops = collect_stale_pdd_checkout_clear_ops(
                        live_t, exclude_item_ids={item_id for _, item_id, _, _ in dec_ops}
                    )
                    ops_by_task[tno] = dec_ops + stale_pdd_ops

                if args.dry_run:
                    total_ops = sum(len(v) for v in ops_by_task.values())
                    print(
                        f"DRY_RUN_OK: Validated {total_ops} items across {len(target_task_nos)} Yuandian tasks "
                        f"({', '.join(target_task_nos)}) (0 writes performed)."
                    )
                    for tno in target_task_nos:
                        for row_num, item_id, skuid, payload in ops_by_task[tno]:
                            print(
                                f"  [DRY-RUN] {tno} BatchRow {row_num} item_id={item_id} skuid={skuid} -> "
                                f"{json.dumps(payload, ensure_ascii=False)}"
                            )
                    return 0

                for tno in target_task_nos:
                    for row_num, item_id, skuid, payload in ops_by_task[tno]:
                        client.patch_item(tno, item_id, payload)
                        print(
                            f"  [PATCHED] {tno} BatchRow {row_num} item_id={item_id} skuid={skuid} "
                            f"status={payload['match_status']} channel={payload.get('channel', '-')} "
                            f"price={payload.get('purchase_price')} ratio={payload.get('order_ratio')}",
                            flush=True,
                        )
                        time.sleep(0.15)

            # Audit & independently evaluate guarded auto-deliver for each task
            existing_per_task: Dict[str, Any] = {}
            report_path = (workdir / "yuandian_push_report.json") if workdir else None
            if report_path and report_path.is_file():
                try:
                    prev = json.loads(report_path.read_text(encoding="utf-8"))
                    if isinstance(prev, dict) and isinstance(prev.get("per_task"), dict):
                        existing_per_task = dict(prev["per_task"])
                except Exception:
                    existing_per_task = {}

            overall_rc = 0
            for tno in target_task_nos:
                live_t = client.get_task_detail(tno)
                rc, rep = _finalize_single_task_audit_and_deliver(
                    client=client,
                    task_no=tno,
                    live_task=live_t,
                    args=args,
                    am_sk=am_sk,
                    am_r=am_r,
                    am_pdd=ev_pdd_dirs,
                    evidence_row_by_item_id=ev_row_by_item_id,
                    reload_after_deliver=False,
                    verified_tiny_cost_skuids=verified_tc_skuids,
                )
                if rc != 0:
                    overall_rc = rc
                existing_per_task[tno] = rep
                if workdir:
                    (workdir / f"yuandian_push_report_{tno}.json").write_text(
                        json.dumps(rep, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )

            if not args.no_reload:
                client.reload_tab_silently()

        delivered_nos = [k for k, v in existing_per_task.items() if v.get("final_status") == "completed"]
        braked_nos = [k for k, v in existing_per_task.items() if v.get("final_status") == "ready_to_deliver"]
        failed_nos = [k for k, v in existing_per_task.items() if not v.get("server_all_passed") or (args.auto_deliver and v.get("final_status") not in ("completed", "ready_to_deliver"))]
        batch_report = {
            "batch_mode": True,
            "batch_id": manifest_data.get("batch_id") or (workdir.name if workdir else ""),
            "task_nos": batch_task_nos,
            "processed_task_nos": list(existing_per_task.keys()),
            "all_tasks_processed": all(t in existing_per_task for t in batch_task_nos),
            "all_server_passed": all(bool(v.get("server_all_passed")) for v in existing_per_task.values()),
            "auto_deliver_requested": bool(args.auto_deliver),
            "summary": {
                "total_tasks": len(batch_task_nos),
                "processed_tasks": len(existing_per_task),
                "delivered_tasks": len(delivered_nos),
                "braked_tasks": len(braked_nos),
                "failed_tasks": len(failed_nos),
                "delivered_task_nos": delivered_nos,
                "braked_task_nos": braked_nos,
                "failed_task_nos": failed_nos,
                "total_matched": sum(int((v.get("counts") or {}).get("matched") or 0) for v in existing_per_task.values()),
                "total_unmatched": sum(int((v.get("counts") or {}).get("unmatched") or 0) for v in existing_per_task.values()),
                "total_pending": sum(int((v.get("counts") or {}).get("pending") or 0) for v in existing_per_task.values()),
            },
            "per_task": existing_per_task,
        }
        if report_path:
            report_path.write_text(json.dumps(batch_report, ensure_ascii=False, indent=2), encoding="utf-8")

        s = batch_report["summary"]
        print(
            f"=== YUANDIAN BATCH PUSH SUMMARY === tasks={s['processed_tasks']}/{s['total_tasks']} | "
            f"delivered={s['delivered_tasks']} | braked={s['braked_tasks']} | failed={s['failed_tasks']} | "
            f"matched={s['total_matched']} unmatched={s['total_unmatched']} pending={s['total_pending']}"
        )
        return overall_rc

    # ---- Legacy single-task mode (100% unchanged contract) ----
    task_no = args.task_no
    if not task_no and manifest_data:
        task_no = manifest_data.get("task_no")

    with YuandianAdminClient(port=args.port) as client:
        if not task_no:
            embedded = client.get_page_payload()
            if embedded and embedded.get("task", {}).get("task_no"):
                task_no = str(embedded["task"]["task_no"])
        if not task_no:
            raise SystemExit("Could not infer --task-no from manifest.json or active admin page; pass --task-no explicitly.")

        live_task = client.get_task_detail(task_no)
        verified_tc_skuids_single: set = set()

        ev_pdd_dirs: List[Path] = []
        if not args.audit_only:
            ops: List[Tuple[int, int, str, Dict[str, Any]]] = []
            if args.decisions:
                decisions_p = Path(args.decisions).resolve()
                decisions = json.loads(decisions_p.read_text(encoding="utf-8"))
                if not isinstance(decisions, list):
                    raise ValueError("decisions.json must be a JSON array")
                verified_tc_skuids_single = {
                    str(d.get("skuid") or "").strip()
                    for d in decisions
                    if isinstance(d, dict) and d.get("tiny_cost_verified") is True and str(d.get("skuid") or "").strip()
                }

                dirs_to_load: List[Path] = [Path(s.strip()).resolve() for s in args.acard_dirs.split(",") if s.strip()]
                for base_dir in filter(None, (workdir, decisions_p.parent)):
                    for sub in ("sku_live", "acard"):
                        cand = base_dir / sub
                        if cand.is_dir() and cand not in dirs_to_load:
                            dirs_to_load.append(cand)
                card_index = _load_1688_card_index(dirs_to_load)

                m_by_sk, m_by_r = load_manifest_index(manifest_p)
                ev_pdd_dirs = collect_pdd_evidence_dirs(base_dirs=[d for d in (workdir, decisions_p.parent) if d])

                ops = prepare_patch_operations(
                    task=live_task,
                    decisions=decisions,
                    card_index=card_index,
                    allow_unverified_spec=args.allow_unverified_spec,
                    manifest_by_skuid=m_by_sk,
                    manifest_by_row=m_by_r,
                    pdd_dirs=ev_pdd_dirs,
                )
            elif not args.clear_stale_pdd_checkout:
                raise SystemExit("Provide --decisions <file.json>, --clear-stale-pdd-checkout, or pass --audit-only")

            stale_pdd_ops = collect_stale_pdd_checkout_clear_ops(
                live_task, exclude_item_ids={item_id for _, item_id, _, _ in ops}
            )
            all_ops = ops + stale_pdd_ops

            if args.dry_run:
                print(
                    f"DRY_RUN_OK: Validated {len(ops)} decision(s) + {len(stale_pdd_ops)} stale-PDD-checkout clear(s) "
                    f"for Yuandian task {task_no} (0 writes performed)."
                )
                for row_num, item_id, skuid, payload in all_ops:
                    print(f"  [DRY-RUN] Row {row_num} item_id={item_id} skuid={skuid} -> {json.dumps(payload, ensure_ascii=False)}")
                return 0

            for row_num, item_id, skuid, payload in all_ops:
                client.patch_item(task_no, item_id, payload)
                print(
                    f"  [PATCHED] Row {row_num} item_id={item_id} skuid={skuid} "
                    f"status={payload['match_status']} channel={payload.get('channel', '-')} "
                    f"price={payload.get('purchase_price')} ratio={payload.get('order_ratio')} "
                    f"checkout={payload.get('checkout_url', '')!r}",
                    flush=True,
                )
                time.sleep(0.15)

            live_task = client.get_task_detail(task_no)
            if not args.no_reload:
                client.reload_tab_silently()

        am_sk, am_r = load_manifest_index(manifest_p)
        am_pdd = collect_pdd_evidence_dirs(base_dirs=[workdir] if workdir else [])
        rc, report = _finalize_single_task_audit_and_deliver(
            client=client,
            task_no=task_no,
            live_task=live_task,
            args=args,
            am_sk=am_sk,
            am_r=am_r,
            am_pdd=(ev_pdd_dirs or am_pdd) if not args.audit_only else am_pdd,
            reload_after_deliver=True,
            verified_tiny_cost_skuids=verified_tc_skuids_single,
        )
        if workdir:
            (workdir / "yuandian_push_report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        if rc != 0 or args.auto_deliver:
            return rc

    print("YUANDIAN_PUSH_DONE (Safe stop before delivery/settlement — pass --auto-deliver to auto-settle when all gates pass).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
