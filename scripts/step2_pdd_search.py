#!/usr/bin/env python3
"""
Step 2B: Pinduoduo Native App ADB Search, Batch SKU Inspector & Anti-Risk Likes-Primary Checkout Resolver (pddauto v4.1)
Modes:
  --mode smart-kw    : Brand-banner-bypass keyword search (with identical-kw dedup & reuse_from)
                       -> <workdir>/pdd_kw/R{row}.json + hero JPGs
  --mode img         : Atomic single-photo album search (0 album pollution)
                       -> <workdir>/pdd_img/R{row}.json + hero JPGs
  --mode inspect-sku : Direct deep-link goods_id + tap specific SKUs (single --gid OR batch --jobs-file)
                       -> <workdir>/pdd_inspect/{tag}_{gid}.json
  --mode h5-probe    : 1-second silent background Chrome CDP login check for mobile.yangkeduo.com
                       (exit 0=logged_in, 2=logged_out, 9=blocked)
  --mode h5-inspect  : Anti-risk Likes-Primary SKU extractor for FINAL selected goods only (NEVER bulk-scan
                       unscreened search candidates via web goods.html!). Defaults to phone 1-click 收藏 +
                       likes.html (0 goods.html hits); goods.html fallback is opt-in only (--allow-goods-fallback)
                       with a strict 2-consecutive-failure circuit breaker -> <workdir>/pdd_h5/{gid}.json
  --mode resolve-checkout : Resolve real verified `order_checkout.html?goods_id=...&sku_id=...&goods_number=1`
                       URLs for final visually-selected PDD items in decisions.json. Defaults to Likes-Primary
                       (phone 1-click 收藏 + Chrome likes.html + finally cleanup, 0 goods.html hits!).
Immediately aborts with exit code 9 on any risk/captcha/rate-limit ('网络繁忙') prompt (strict no-bypass), or 8 on phone lockscreen.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.adb_pdd import PddPhone
from lib.channel_lock import (
    acquire_channel_lock,
    clear_risk_halt_marker,
    write_risk_halt_marker,
)


def _norm_kw_key(kw: str, sort_sales: bool) -> Tuple[str, bool]:
    return (" ".join(kw.lower().split()), bool(sort_sales))


def _parse_taps(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [x.strip() for x in str(raw).split(",") if x.strip()]


def _reuse_result_payload(src_data: Dict[str, Any], row: int, src_row: int, kw: str) -> Dict[str, Any]:
    cloned = copy.deepcopy(src_data)
    cloned["row"] = row
    cloned["reused_from"] = src_row
    if kw:
        cloned["requested_keyword"] = kw
    return cloned


def run_h5_probe(port: Optional[int], sample_gid: Optional[str]) -> int:
    from lib.cdp_pdd_h5 import probe_pdd_h5_login

    res = probe_pdd_h5_login(port=port, sample_gid=sample_gid)
    print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
    if res.get("blocked"):
        return 9
    return 0 if res.get("logged_in") else 2


def run_h5_inspect(
    workdir: Path,
    subdir: Optional[str],
    gids_arg: Optional[str],
    jobs_file: Optional[str],
    port: Optional[int],
    overwrite: bool,
    delay_min: float,
    delay_max: float,
    device: Optional[str] = None,
    prefer_likes_primary: bool = True,
    allow_goods_fallback: bool = False,
    allow_likes_fallback: bool = True,
    likes_chunk_size: int = 6,
    max_consecutive_no_raw: int = 2,
) -> int:
    from lib.cdp_pdd_h5 import (
        _has_usable_hydrated_skus,
        fetch_pdd_h5_goods,
        fetch_pdd_h5_goods_via_likes,
    )

    out_dir = workdir / (subdir or "pdd_h5")
    out_dir.mkdir(parents=True, exist_ok=True)
    gids: List[str] = []
    if gids_arg:
        gids.extend([g.strip() for g in gids_arg.split(",") if g.strip()])
    if jobs_file:
        raw_jobs = json.loads(Path(jobs_file).read_text(encoding="utf-8"))
        for item in raw_jobs:
            gid = str(item.get("gid", "")).strip() if isinstance(item, dict) else str(item).strip()
            if gid:
                gids.append(gid)
    # Preserve order while deduplicating
    unique_gids = list(dict.fromkeys(gids))
    if not unique_gids:
        raise SystemExit("--mode h5-inspect requires --gids or --jobs-file with at least one goods_id")

    pending: List[str] = []
    cached = 0
    for gid in unique_gids:
        fp = out_dir / f"{gid}.json"
        if not overwrite and fp.is_file():
            old = json.loads(fp.read_text(encoding="utf-8"))
            if _has_usable_hydrated_skus(old):
                cached += 1
                continue
        pending.append(gid)

    if not pending:
        print(f"[PDD H5] All {cached} goods cached in {out_dir}", flush=True)
        return 0

    if len(pending) > 10:
        print(
            f"[ANTI-RISK REMINDER] h5-inspect called with {len(pending)} goods. "
            "Use phone App for search/screening and pass ONLY final visually-selected links here.",
            flush=True,
        )

    t0 = time.perf_counter()
    items: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    logged_in = True
    blocked = False
    reason = "ok"
    plan_a_fetched: List[str] = []
    plan_b_triggered = False
    plan_b_gids: List[str] = []
    plan_b_fetched: List[str] = []
    plan_b_reason = ""
    plan_b_cleanup: Dict[str, Any] = {"removed": [], "failed": [], "pre_existing_preserved": []}
    goods_fallback_triggered = False
    goods_fallback_gids: List[str] = []
    goods_fallback_fetched: List[str] = []

    if prefer_likes_primary:
        # v4.1 Default Primary: Phone 1-click 收藏 + Chrome likes.html (0 goods.html hits!)
        plan_b_triggered = True
        plan_b_gids = list(pending)
        res_likes = fetch_pdd_h5_goods_via_likes(
            pending,
            port=port,
            device=device,
            chunk_size=likes_chunk_size,
            delay_min=delay_min,
            delay_max=delay_max,
        )
        items = dict(res_likes.get("items") or {})
        errors = dict(res_likes.get("errors") or {})
        logged_in = bool(res_likes.get("logged_in", False))
        blocked = bool(res_likes.get("blocked", False))
        reason = str(res_likes.get("reason") or "")
        plan_b_fetched = [g for g in pending if _has_usable_hydrated_skus(items.get(g))]
        plan_b_reason = reason
        plan_b_cleanup = res_likes.get("cleanup") or plan_b_cleanup

        hard_stops = ("screen_locked", "account_mismatch_phone_vs_h5", "h5_network_busy_rate_limited")
        likes_failed = [g for g in pending if not _has_usable_hydrated_skus(items.get(g))]
        if likes_failed and allow_goods_fallback and logged_in and not blocked and reason not in hard_stops:
            goods_fallback_triggered = True
            goods_fallback_gids = list(likes_failed)
            res_g = fetch_pdd_h5_goods(
                likes_failed,
                port=port,
                delay_min=delay_min,
                delay_max=delay_max,
                max_consecutive_no_raw=max_consecutive_no_raw,
            )
            items_g = res_g.get("items") or {}
            for g, payload in items_g.items():
                if _has_usable_hydrated_skus(payload):
                    items[g] = payload
                    errors.pop(g, None)
            for g, g_err in (res_g.get("errors") or {}).items():
                if not _has_usable_hydrated_skus(items.get(g)):
                    l_err = errors.get(g)
                    errors[g] = f"likes:{l_err}|goods_h5:{g_err}" if l_err else f"goods_h5:{g_err}"
            goods_fallback_fetched = [g for g in likes_failed if _has_usable_hydrated_skus(items_g.get(g))]
            plan_a_fetched = list(goods_fallback_fetched)
            if res_g.get("blocked"):
                blocked = True
                reason = str(res_g.get("reason") or "risk_or_captcha")
            elif res_g.get("logged_in") is False:
                logged_in = False
                reason = str(res_g.get("reason") or "login_redirect")
            elif res_g.get("reason") == "goods_h5_circuit_breaker":
                reason = "goods_h5_circuit_breaker"
    else:
        # Explicit opt-in legacy mode: goods.html (guarded by circuit breaker) -> likes.html fallback
        res = fetch_pdd_h5_goods(
            pending,
            port=port,
            delay_min=delay_min,
            delay_max=delay_max,
            max_consecutive_no_raw=max_consecutive_no_raw,
        )
        items = dict(res.get("items") or {})
        errors = dict(res.get("errors") or {})
        logged_in = bool(res.get("logged_in", False))
        blocked = bool(res.get("blocked", False))
        reason = str(res.get("reason") or "")
        plan_a_fetched = [g for g in pending if _has_usable_hydrated_skus(items.get(g))]

        plan_a_failed = [g for g in pending if not _has_usable_hydrated_skus(items.get(g))]
        if plan_a_failed and allow_likes_fallback and logged_in and not blocked:
            plan_b_triggered = True
            plan_b_gids = list(plan_a_failed)
            res_b = fetch_pdd_h5_goods_via_likes(
                plan_a_failed,
                port=port,
                device=device,
                chunk_size=likes_chunk_size,
                delay_min=delay_min,
                delay_max=delay_max,
            )
            items_b = res_b.get("items") or {}
            for g, payload in items_b.items():
                if _has_usable_hydrated_skus(payload):
                    items[g] = payload
                    errors.pop(g, None)
            for g, b_err in (res_b.get("errors") or {}).items():
                if not _has_usable_hydrated_skus(items.get(g)):
                    a_err = errors.get(g)
                    errors[g] = f"plan_a:{a_err}|plan_b:{b_err}" if a_err else f"plan_b:{b_err}"
            plan_b_fetched = [g for g in plan_a_failed if _has_usable_hydrated_skus(items_b.get(g))]
            plan_b_reason = str(res_b.get("reason") or "")
            plan_b_cleanup = res_b.get("cleanup") or plan_b_cleanup
            if res_b.get("blocked"):
                blocked = True
                reason = str(res_b.get("reason") or "risk_or_captcha")
            elif res_b.get("logged_in") is False:
                logged_in = False
                reason = str(res_b.get("reason") or "login_redirect")
            elif plan_b_reason in ("screen_locked", "account_mismatch_phone_vs_h5", "h5_network_busy_rate_limited"):
                reason = plan_b_reason

    for gid, payload in items.items():
        if _has_usable_hydrated_skus(payload) or not (out_dir / f"{gid}.json").is_file():
            (out_dir / f"{gid}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "logged_in": logged_in,
        "blocked": blocked,
        "reason": reason,
        "primary_plan": "likes_primary" if prefer_likes_primary else "goods_h5_primary",
        "cached": cached,
        "fetched": len(items),
        "plan_a_fetched": plan_a_fetched,
        "plan_b_triggered": plan_b_triggered,
        "plan_b_gids": plan_b_gids,
        "plan_b_fetched": plan_b_fetched,
        "plan_b_reason": plan_b_reason,
        "plan_b_cleanup": plan_b_cleanup,
        "goods_fallback_triggered": goods_fallback_triggered,
        "goods_fallback_gids": goods_fallback_gids,
        "goods_fallback_fetched": goods_fallback_fetched,
        "errors": errors,
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }
    (out_dir / "h5_batch_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)

    if blocked or reason == "h5_network_busy_rate_limited":
        if reason == "h5_network_busy_rate_limited":
            print(
                "[H5_RATE_LIMITED] PDD H5 likes.html returned '网络繁忙/系统繁忙'. Stopping immediately — "
                "let this account cool down or switch to another PDD account (do NOT hammer goods.html).",
                flush=True,
            )
        else:
            print("[BLOCKED_HALT] PDD H5/App risk/captcha prompt detected. Stopping immediately (no bypass).", flush=True)
        return 9
    if reason == "screen_locked":
        print("[SCREEN_LOCKED] Android device is locked during phone favorite step. Unlock screen and re-run.", flush=True)
        return 8
    if not logged_in:
        print(
            "[PDD H5 LOGGED_OUT] Chrome CDP H5 session not logged in (fast-aborted). "
            "Use native App `--mode inspect-sku --jobs-file` or sign into mobile.yangkeduo.com in Chrome.",
            flush=True,
        )
        return 2
    return 0


def run_resolve_checkout(
    workdir: Path,
    subdir: Optional[str],
    decisions_file: Optional[str],
    in_place: bool,
    jobs_file: Optional[str],
    gid: Optional[str],
    spec: Optional[str],
    port: Optional[int],
    overwrite: bool,
    delay_min: float,
    delay_max: float,
    device: Optional[str] = None,
    prefer_likes_primary: bool = True,
    allow_goods_fallback: bool = False,
    allow_likes_fallback: bool = True,
    likes_chunk_size: int = 6,
    max_consecutive_no_raw: int = 2,
) -> int:
    import re
    from lib.cdp_pdd_h5 import _has_usable_hydrated_skus, resolve_pdd_checkout_links

    cache_dir = workdir / (subdir or "pdd_h5")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_goods: Dict[str, Dict[str, Any]] = {}
    if not overwrite:
        for fp in cache_dir.glob("*.json"):
            if fp.name in ("h5_batch_summary.json", "resolve_checkout_report.json"):
                continue
            try:
                old = json.loads(fp.read_text(encoding="utf-8"))
                skus = old.get("skus") or []
                if old.get("gid") and any(s.get("spec") and s.get("checkout_url") and "group_id=" not in s.get("checkout_url", "") for s in skus):
                    cached_goods[str(old["gid"])] = old
            except Exception:
                pass

    jobs: List[Dict[str, Any]] = []
    decisions_data: Optional[List[Dict[str, Any]]] = None
    decisions_path: Optional[Path] = None

    if decisions_file:
        decisions_path = Path(decisions_file).resolve()
        decisions_data = json.loads(decisions_path.read_text(encoding="utf-8"))
        for item in decisions_data:
            if item.get("status_only") or item.get("match_status") == "unmatched":
                continue
            src = str(item.get("source") or "").strip()
            if "yangkeduo.com" not in src.lower() and "pinduoduo.com" not in src.lower():
                continue
            m = re.search(r"[?&]goods_id=(\d{6,22})", src)
            if m:
                jobs.append({"row": item.get("row"), "gid": m.group(1), "spec": str(item.get("spec") or ""), "source": src})
    elif jobs_file:
        jobs = json.loads(Path(jobs_file).read_text(encoding="utf-8"))
    elif gid:
        jobs = [{"row": 1, "gid": str(gid).strip(), "spec": str(spec or "").strip()}]
    else:
        raise SystemExit("--mode resolve-checkout requires --decisions, --jobs-file, or --gid")

    res = resolve_pdd_checkout_links(
        jobs=jobs,
        port=port,
        cached_goods=cached_goods,
        delay_min=delay_min,
        delay_max=delay_max,
        prefer_likes_primary=prefer_likes_primary,
        allow_goods_fallback=allow_goods_fallback,
        allow_likes_fallback=allow_likes_fallback,
        device=device,
        likes_chunk_size=likes_chunk_size,
        max_consecutive_no_raw=max_consecutive_no_raw,
    )
    for g, payload in (res.get("goods") or {}).items():
        if _has_usable_hydrated_skus(payload) or not (cache_dir / f"{g}.json").is_file():
            (cache_dir / f"{g}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if decisions_data is not None and decisions_path is not None and in_place and res.get("resolved"):
        by_row = {r["row"]: r for r in res["resolved"] if r.get("row") is not None}
        by_gid_spec = {(r["gid"], r["requested_spec"]): r for r in res["resolved"]}
        patched = 0
        for item in decisions_data:
            src = str(item.get("source") or "")
            m = re.search(r"[?&]goods_id=(\d{6,22})", src)
            g = m.group(1) if m else ""
            hit = by_row.get(item.get("row")) or by_gid_spec.get((g, str(item.get("spec") or "").strip()))
            if hit and hit.get("checkout_url"):
                item["checkout"] = hit["checkout_url"]
                item["sku_id"] = hit["sku_id"]
                patched += 1
        decisions_path.write_text(json.dumps(decisions_data, ensure_ascii=False, indent=2), encoding="utf-8")
        res["decisions_patched"] = patched

    report = {
        "logged_in": res.get("logged_in"),
        "blocked": res.get("blocked"),
        "reason": res.get("reason"),
        "primary_plan": res.get("primary_plan") or "likes_primary",
        "plan_a_gids": res.get("plan_a_gids") or [],
        "plan_a_fetched": res.get("plan_a_fetched") or [],
        "plan_b_triggered": bool(res.get("plan_b_triggered")),
        "plan_b_gids": res.get("plan_b_gids") or [],
        "plan_b_fetched": res.get("plan_b_fetched") or [],
        "plan_b_reason": res.get("plan_b_reason") or "",
        "plan_b_cleanup": res.get("plan_b_cleanup") or {"removed": [], "failed": [], "pre_existing_preserved": []},
        "goods_fallback_triggered": bool(res.get("goods_fallback_triggered")),
        "goods_fallback_gids": res.get("goods_fallback_gids") or [],
        "goods_fallback_fetched": res.get("goods_fallback_fetched") or [],
        "resolved_count": len(res.get("resolved") or []),
        "unresolved_count": len(res.get("unresolved") or []),
        "decisions_patched": res.get("decisions_patched", 0),
        "resolved": res.get("resolved") or [],
        "unresolved": res.get("unresolved") or [],
    }
    (cache_dir / "resolve_checkout_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)

    if res.get("blocked") or res.get("reason") == "h5_network_busy_rate_limited":
        if res.get("reason") == "h5_network_busy_rate_limited":
            print(
                "[H5_RATE_LIMITED] PDD H5 likes.html returned '网络繁忙/系统繁忙'. Stopping immediately — "
                "let this account cool down or switch to another PDD account (do NOT hammer goods.html).",
                flush=True,
            )
        return 9
    if res.get("reason") == "screen_locked":
        print("[SCREEN_LOCKED] Android device is locked during phone favorite step. Unlock screen and re-run.", flush=True)
        return 8
    if not res.get("logged_in"):
        return 2
    if report["plan_b_reason"] == "account_mismatch_phone_vs_h5":
        print(
            "[ACCOUNT_MISMATCH] Android phone and Chrome 9222 H5 are logged into different PDD accounts. "
            "Switch Chrome 9222 to the same PDD account as the phone and re-run.",
            flush=True,
        )
    return 0 if not report["unresolved_count"] else 3


_DETAIL_SOLDOUT_RE = re.compile(r"商品已售罄|推荐以下相似商品|商品已下架|商品不存在")


def is_fake_soldout_or_empty_inspect(res: Dict[str, Any]) -> bool:
    """Detect zero-snap inspect result (including PDD fake '商品已售罄' detail rate-limit)."""
    if res.get("blocked") or res.get("err") == "screen_locked":
        return False
    if res.get("snaps"):
        return False
    detail_text = "\n".join(str(x) for x in (res.get("detail") or []))
    return bool(_DETAIL_SOLDOUT_RE.search(detail_text)) or not res.get("snaps")


def run_inspect_sku_batch(
    phone: PddPhone,
    workdir: Path,
    subdir: Optional[str],
    jobs: List[Dict[str, Any]],
    overwrite: bool,
    delay_min: float,
    delay_max: float,
    max_consec_soldout: int = 4,
) -> int:
    out_dir = workdir / (subdir or "pdd_inspect")
    out_dir.mkdir(parents=True, exist_ok=True)
    batch_t0 = time.perf_counter()
    executed = 0
    consec_zero_gids: List[str] = []
    consec_zero_files: List[Path] = []

    for i, item in enumerate(jobs, 1):
        gid = str(item["gid"]).strip()
        taps = _parse_taps(item.get("taps"))
        tag = str(item.get("tag") or f"R{item.get('row', i)}").strip()
        out_f = out_dir / f"{tag}_{gid}.json"
        if not overwrite and out_f.is_file():
            old = json.loads(out_f.read_text(encoding="utf-8"))
            if old.get("snaps") and not old.get("blocked"):
                print(f"[{i}/{len(jobs)}] [INSPECT] {tag}_{gid} CACHED", flush=True)
                continue

        t0 = time.perf_counter()
        print(f"[{i}/{len(jobs)}] [INSPECT] {tag} gid={gid} taps={taps}", flush=True)
        res = phone.inspect_goods_skus(gid, taps, out_dir, tag)
        res["tag"] = tag
        tmp_f = out_f.with_name(f".{out_f.name}.{os.getpid()}.tmp")
        tmp_f.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_f.replace(out_f)
        dt = time.perf_counter() - t0
        executed += 1
        print(
            f"    -> snaps={len(res.get('snaps', []))} blocked={res.get('blocked', False)} elapsed={dt:.1f}s",
            flush=True,
        )
        if res.get("blocked"):
            print(f"[BLOCKED_HALT] {tag}_{gid}: PDD risk/captcha prompt detected. Stopping immediately.", flush=True)
            return 9
        if res.get("err") == "screen_locked":
            print(f"[SCREEN_LOCKED] Android device is locked. Please unlock the phone screen and re-run.", flush=True)
            return 8
        if res.get("snaps"):
            consec_zero_gids.clear()
            consec_zero_files.clear()
        elif is_fake_soldout_or_empty_inspect(res):
            consec_zero_files.append(out_f)
            if gid not in consec_zero_gids:
                consec_zero_gids.append(gid)
            if max_consec_soldout > 0 and len(consec_zero_gids) >= max_consec_soldout:
                cleaned = 0
                for fp in consec_zero_files:
                    try:
                        if fp.exists():
                            fp.unlink()
                            cleaned += 1
                    except OSError:
                        pass
                print(
                    f"[DETAIL_RATE_LIMITED_HALT] {len(consec_zero_gids)} consecutive distinct goods_ids returned "
                    f"fake sold-out / empty snaps=0 ({consec_zero_gids}). Auto-cleaned {cleaned} bogus files. "
                    f"Rotate this device to --mode smart-kw or split inspect-sku <= 100 items/device.",
                    flush=True,
                )
                return 9
        if i < len(jobs):
            time.sleep(random.uniform(delay_min, delay_max))

    total_dt = time.perf_counter() - batch_t0
    avg = (total_dt / executed) if executed else 0.0
    print(f"PDD_INSPECT_DONE count={executed}/{len(jobs)} total={total_dt:.1f}s avg={avg:.1f}s/item", flush=True)
    return 0


def run_check_region(workdir: Path, region: str, port: Optional[int], non_blocking: bool = False) -> int:
    from lib.cdp_pdd_h5 import check_pdd_region_addresses

    if not str(region or "").strip():
        raise SystemExit("--mode check-region requires --region (e.g. --region 西藏)")
    workdir.mkdir(parents=True, exist_ok=True)
    res = check_pdd_region_addresses(region=region, port=port)
    res["non_blocking"] = bool(non_blocking)
    res["fallback_to_default"] = bool(non_blocking and res.get("logged_in") and not res.get("found"))
    (workdir / "pdd_region_check.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
    if res.get("blocked"):
        return 9
    if not res.get("logged_in"):
        return 2
    if not res.get("found"):
        if non_blocking:
            print(
                f"[REGION_ADDRESS_FALLBACK_DEFAULT] 未在地址簿找到「{region}」地址，全自动模式不阻塞停机，按账号默认地址继续寻源。",
                flush=True,
            )
            return 0
        print(f"[REGION_ADDRESS_MISSING] {res.get('prompt_for_user', '')}", flush=True)
        return 4
    return 0


def run_check_freight(
    workdir: Path,
    sel_address_id: str,
    address_snapshot_id: str,
    decisions_file: Optional[str],
    jobs_file: Optional[str],
    gid: Optional[str],
    sku_id: Optional[str],
    port: Optional[int],
) -> int:
    import re
    from lib.cdp_pdd_h5 import check_pdd_checkout_freight

    if not str(sel_address_id or "").strip():
        raise SystemExit("--mode check-freight requires --sel-address-id")
    items: List[Dict[str, Any]] = []
    if decisions_file:
        data = json.loads(Path(decisions_file).read_text(encoding="utf-8"))
        for it in data:
            if it.get("status_only") or it.get("match_status") == "unmatched":
                continue
            co = str(it.get("checkout") or "")
            mg = re.search(r"[?&]goods_id=(\d+)", co) or re.search(r"[?&]goods_id=(\d+)", str(it.get("source") or ""))
            ms = re.search(r"[?&]sku_id=(\d+)", co)
            g = mg.group(1) if mg else ""
            s = (ms.group(1) if ms else "") or str(it.get("sku_id") or "").strip()
            if g and s:
                items.append({"row": it.get("row"), "gid": g, "sku_id": s, "goods_number": 1})
    elif jobs_file:
        items = json.loads(Path(jobs_file).read_text(encoding="utf-8"))
    elif gid and sku_id:
        items = [{"row": 1, "gid": str(gid).strip(), "sku_id": str(sku_id).strip(), "goods_number": 1}]
    else:
        raise SystemExit("--mode check-freight requires --decisions, --jobs-file, or --gid + --sku-id")

    workdir.mkdir(parents=True, exist_ok=True)
    res = check_pdd_checkout_freight(
        items=items,
        sel_address_id=sel_address_id,
        address_snapshot_id=address_snapshot_id,
        port=port,
    )
    (workdir / "pdd_freight_check.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
    if res.get("blocked"):
        return 9
    if not res.get("logged_in"):
        return 2
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Step 2B: Pinduoduo native App ADB search, batch SKU inspector & H5 probe")
    ap.add_argument("--workdir", required=True, help="Working directory containing store/ and output subdirs")
    ap.add_argument(
        "--mode",
        required=True,
        choices=["smart-kw", "img", "inspect-sku", "h5-probe", "h5-inspect", "resolve-checkout", "check-region", "check-freight"],
    )
    ap.add_argument("--jobs-file", default=None, help="[smart-kw|img|inspect-sku|h5-inspect|resolve-checkout] Path to jobs JSON file")
    ap.add_argument("--decisions", default=None, help="[resolve-checkout] Path to decisions.json to resolve PDD checkout URLs")
    ap.add_argument("--in-place", action="store_true", help="[resolve-checkout] Write resolved checkout URLs back into --decisions")
    ap.add_argument("--subdir", default=None, help="Override output subdirectory under workdir")
    ap.add_argument("--gid", default=None, help="[inspect-sku|h5-probe|resolve-checkout] PDD goods_id")
    ap.add_argument("--spec", default="", help="[resolve-checkout] Target spec text to match when using --gid")
    ap.add_argument("--gids", default=None, help="[h5-inspect] Comma-separated PDD goods_ids")
    ap.add_argument("--taps", default="", help="[inspect-sku] Comma-separated SKU keywords to tap")
    ap.add_argument("--tag", default="inspect", help="[inspect-sku] Output file prefix tag")
    ap.add_argument("--device", default=None, help="Explicit ADB device serial (auto-detected if omitted)")
    ap.add_argument("--port", type=int, default=None, help="[h5-probe|h5-inspect|resolve-checkout] Chrome CDP port (default auto 9222..9229)")
    ap.add_argument("--delay-min", type=float, default=None, help="Minimum polite inter-item sleep seconds")
    ap.add_argument("--delay-max", type=float, default=None, help="Maximum polite inter-item sleep seconds")
    ap.add_argument("--max-consec-soldout", type=int, default=4, help="[inspect-sku] Circuit breaker: halt (rc=9) and clean bogus files after N consecutive distinct goods_ids return fake sold-out / snaps=0 (default 4; 0 disables)")
    ap.add_argument("--max-consec-empty", type=int, default=5, help="[img|smart-kw] Circuit breaker: halt (rc=9) after N consecutive empty/timeout results (default 5; 0 disables)")
    ap.add_argument("--no-dedup", action="store_true", help="[smart-kw] Disable automatic identical-keyword deduplication")
    ap.add_argument("--allow-goods-fallback", action="store_true", help="[h5-inspect|resolve-checkout] Opt-in secondary fallback to web goods.html (guarded by 2-failure circuit breaker) if phone likes.html fails")
    ap.add_argument("--prefer-goods-h5", action="store_true", help="[h5-inspect|resolve-checkout] Legacy opt-in: try web goods.html before likes.html (NOT recommended; guarded by circuit breaker)")
    ap.add_argument("--max-consecutive-no-raw", type=int, default=2, help="[h5-inspect|resolve-checkout] Circuit breaker threshold for consecutive goods.html no_raw_data failures (default 2)")
    ap.add_argument("--no-likes-fallback", action="store_true", help="[h5-inspect|resolve-checkout] Legacy compatibility flag (disables likes fallback when --prefer-goods-h5 is used)")
    ap.add_argument("--likes-chunk-size", type=int, default=6, help="[h5-inspect|resolve-checkout] Items per likes.html chunk (1..8, default 6)")
    ap.add_argument("--region", default="", help="[check-region] Target delivery province/city (e.g. 西藏, 新疆, 拉萨)")
    ap.add_argument("--non-blocking", action="store_true", help="[check-region] Unattended auto mode: if region address is missing, return 0 and fall back to default address instead of halting with exit code 4")
    ap.add_argument("--sel-address-id", default="", help="[check-freight] Saved PDD address_id for regional freight check")
    ap.add_argument("--address-snapshot-id", default="", help="[check-freight] Optional saved PDD address_snapshot_id")
    ap.add_argument("--sku-id", default="", help="[check-freight] Single SKU id when using --gid")
    ap.add_argument("--overwrite", action="store_true", help="Re-run even if cached JSON exists")
    args = ap.parse_args()

    workdir = Path(args.workdir).resolve()
    safe_dev = ""
    if args.device:
        safe_dev = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(args.device).strip()).strip("_")
    lock_channel = f"pdd_{safe_dev}" if (safe_dev and args.mode in ("img", "smart-kw", "inspect-sku")) else "pdd"

    with acquire_channel_lock(lock_channel, owner=f"step2_pdd:{args.mode}:{workdir.name}:{safe_dev or 'default'}"):
        rc = _dispatch_pdd_mode(args, workdir, safe_dev=safe_dev)
    halt_detail = f"mode={args.mode}" + (f" device={args.device}" if args.device else "")
    if rc == 9:
        write_risk_halt_marker(workdir, lock_channel, "pdd_captcha_or_rate_limit", 9, halt_detail)
    elif rc == 8:
        write_risk_halt_marker(workdir, lock_channel, "phone_screen_locked", 8, halt_detail)
    elif rc == 2:
        write_risk_halt_marker(workdir, lock_channel, "pdd_h5_not_logged_in", 2, halt_detail)
    elif rc == 0:
        clear_risk_halt_marker(workdir, channel=lock_channel)
    return rc


def _dispatch_pdd_mode(args: argparse.Namespace, workdir: Path, safe_dev: str = "") -> int:
    if args.mode == "check-region":
        return run_check_region(workdir=workdir, region=args.region, port=args.port, non_blocking=bool(args.non_blocking))

    if args.mode == "check-freight":
        return run_check_freight(
            workdir=workdir,
            sel_address_id=args.sel_address_id,
            address_snapshot_id=args.address_snapshot_id,
            decisions_file=args.decisions,
            jobs_file=args.jobs_file,
            gid=args.gid,
            sku_id=args.sku_id,
            port=args.port,
        )

    if args.mode == "h5-probe":
        return run_h5_probe(port=args.port, sample_gid=args.gid)

    if args.mode == "h5-inspect":
        d_min = 1.5 if args.delay_min is None else args.delay_min
        d_max = max(d_min, 2.6 if args.delay_max is None else args.delay_max)
        return run_h5_inspect(
            workdir=workdir,
            subdir=args.subdir,
            gids_arg=args.gids,
            jobs_file=args.jobs_file,
            port=args.port,
            overwrite=args.overwrite,
            delay_min=d_min,
            delay_max=d_max,
            device=args.device,
            prefer_likes_primary=not args.prefer_goods_h5,
            allow_goods_fallback=bool(args.allow_goods_fallback),
            allow_likes_fallback=not args.no_likes_fallback,
            likes_chunk_size=args.likes_chunk_size,
            max_consecutive_no_raw=args.max_consecutive_no_raw,
        )

    if args.mode == "resolve-checkout":
        d_min = 1.5 if args.delay_min is None else args.delay_min
        d_max = max(d_min, 2.6 if args.delay_max is None else args.delay_max)
        return run_resolve_checkout(
            workdir=workdir,
            subdir=args.subdir,
            decisions_file=args.decisions,
            in_place=args.in_place,
            jobs_file=args.jobs_file,
            gid=args.gid,
            spec=args.spec,
            port=args.port,
            overwrite=args.overwrite,
            delay_min=d_min,
            delay_max=d_max,
            device=args.device,
            prefer_likes_primary=not args.prefer_goods_h5,
            allow_goods_fallback=bool(args.allow_goods_fallback),
            allow_likes_fallback=not args.no_likes_fallback,
            likes_chunk_size=args.likes_chunk_size,
            max_consecutive_no_raw=args.max_consecutive_no_raw,
        )

    obs_dir = workdir / (f"observe_{safe_dev}" if safe_dev else "observe")
    with PddPhone(device=args.device, work_tmp=obs_dir) as phone:
        print(f"[PDD ADB] Device={phone.device} res={phone.screen_w}x{phone.screen_h}", flush=True)

        if args.mode == "inspect-sku":
            if args.jobs_file:
                jobs = json.loads(Path(args.jobs_file).read_text(encoding="utf-8"))
                d_min = 0.6 if args.delay_min is None else args.delay_min
                d_max = max(d_min, 1.1 if args.delay_max is None else args.delay_max)
                return run_inspect_sku_batch(
                    phone=phone,
                    workdir=workdir,
                    subdir=args.subdir,
                    jobs=jobs,
                    overwrite=args.overwrite,
                    delay_min=d_min,
                    delay_max=d_max,
                    max_consec_soldout=max(0, int(getattr(args, "max_consec_soldout", 4))),
                )
            if not args.gid:
                raise SystemExit("--mode inspect-sku requires --gid or --jobs-file")
            out_dir = workdir / (args.subdir or "pdd_inspect")
            taps = _parse_taps(args.taps)
            res = phone.inspect_goods_skus(str(args.gid), taps, out_dir, args.tag)
            (out_dir / f"{args.tag}_{args.gid}.json").write_text(
                json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            if res.get("blocked"):
                return 9
            if res.get("err") == "screen_locked":
                return 8
            return 0

        if not args.jobs_file:
            raise SystemExit(f"--mode {args.mode} requires --jobs-file")
        jobs = json.loads(Path(args.jobs_file).read_text(encoding="utf-8"))
        out_dir = workdir / (args.subdir or ("pdd_kw" if args.mode == "smart-kw" else "pdd_img"))
        out_dir.mkdir(parents=True, exist_ok=True)

        d_min = 1.2 if args.delay_min is None else args.delay_min
        d_max = max(d_min, 2.0 if args.delay_max is None else args.delay_max)

        kw_cache: Dict[Tuple[str, bool], Tuple[int, Dict[str, Any]]] = {}
        row_cache: Dict[int, Dict[str, Any]] = {}
        batch_t0 = time.perf_counter()
        executed = 0
        reused = 0
        cached_cnt = 0
        consec_empty = 0
        max_consec_empty = max(0, int(getattr(args, "max_consec_empty", 5)))

        for i, item in enumerate(jobs, 1):
            # Accept either dict {"row":..., "kw":..., "max_cards":..., "sort_sales":..., "reuse_from":...} or list
            reuse_from: Optional[int] = None
            if isinstance(item, dict):
                r = int(item["row"])
                kw = str(item.get("kw", ""))
                mc = int(item.get("max_cards", 2))
                sort_sales = bool(item.get("sort_sales", args.mode == "smart-kw"))
                if item.get("reuse_from") is not None:
                    reuse_from = int(item["reuse_from"])
            else:
                r = int(item[0])
                if args.mode == "smart-kw":
                    kw = str(item[1])
                    mc = int(item[2]) if len(item) > 2 else 2
                    sort_sales = bool(item[3]) if len(item) > 3 else True
                else:
                    kw = ""
                    mc = int(item[1]) if len(item) > 1 else 2
                    sort_sales = bool(item[2]) if len(item) > 2 else False

            out_f = out_dir / f"R{r}.json"
            if not args.overwrite and out_f.is_file():
                old = json.loads(out_f.read_text(encoding="utf-8"))
                if old.get("cands"):
                    print(f"[{i}/{len(jobs)}] R{r} CACHED ({len(old['cands'])} cands)", flush=True)
                    row_cache[r] = old
                    if args.mode == "smart-kw" and kw:
                        kw_cache.setdefault(_norm_kw_key(kw, sort_sales), (r, old))
                    cached_cnt += 1
                    continue

            # Explicit multi-spec same-series reuse (e.g. 4 flavors/sizes of one brand)
            if args.mode == "smart-kw" and reuse_from is not None:
                src_data = row_cache.get(reuse_from)
                if src_data is None:
                    src_f = out_dir / f"R{reuse_from}.json"
                    if src_f.is_file():
                        cand_src = json.loads(src_f.read_text(encoding="utf-8"))
                        if cand_src.get("cands") and not cand_src.get("blocked"):
                            src_data = cand_src
                if src_data and src_data.get("cands") and not src_data.get("blocked"):
                    cloned = _reuse_result_payload(src_data, r, reuse_from, kw)
                    out_f.write_text(json.dumps(cloned, ensure_ascii=False, indent=2), encoding="utf-8")
                    row_cache[r] = cloned
                    reused += 1
                    print(
                        f"[{i}/{len(jobs)}] [REUSE] R{r} <- R{reuse_from} ({len(cloned['cands'])} cands, 0.0s)",
                        flush=True,
                    )
                    continue

            # Automatic identical-keyword deduplication within the batch
            if args.mode == "smart-kw" and not args.no_dedup and kw:
                kkey = _norm_kw_key(kw, sort_sales)
                if kkey in kw_cache:
                    src_row, src_data = kw_cache[kkey]
                    cloned = _reuse_result_payload(src_data, r, src_row, kw)
                    out_f.write_text(json.dumps(cloned, ensure_ascii=False, indent=2), encoding="utf-8")
                    row_cache[r] = cloned
                    reused += 1
                    print(
                        f"[{i}/{len(jobs)}] [DEDUP] R{r} <- R{src_row} kw='{kw}' ({len(cloned['cands'])} cands, 0.0s)",
                        flush=True,
                    )
                    continue

            t0 = time.perf_counter()
            if args.mode == "smart-kw":
                print(
                    f"[{i}/{len(jobs)}] [SMART KW] R{r}: {kw} (max_cards={mc}, sort_sales={sort_sales})",
                    flush=True,
                )
                res = phone.smart_kw_search(kw, out_dir, f"R{r}", max_cards=mc, sort_sales=sort_sales)
            else:
                print(
                    f"[{i}/{len(jobs)}] [ATOMIC IMG] R{r} (max_cards={mc}, sort_sales={sort_sales})",
                    flush=True,
                )
                res = phone.atomic_image_search(
                    workdir / "store" / f"{r}.jpg", out_dir, f"R{r}", max_cards=mc, sort_sales=sort_sales
                )

            dt = time.perf_counter() - t0
            res["row"] = r
            res["elapsed_s"] = round(dt, 2)
            res["device"] = phone.device
            tmp_f = out_f.with_name(f".{out_f.name}.{os.getpid()}.tmp")
            tmp_f.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_f.replace(out_f)
            executed += 1
            print(
                f"    -> cands={len(res.get('cands', []))} err={res.get('err', '')} "
                f"blocked={res.get('blocked', False)} elapsed={dt:.1f}s",
                flush=True,
            )
            if res.get("blocked"):
                print(
                    f"[BLOCKED_HALT] R{r}: PDD risk/captcha prompt detected. Stopping immediately (no bypass).",
                    flush=True,
                )
                return 9
            if res.get("err") == "screen_locked":
                print(
                    "[SCREEN_LOCKED] Android device is locked. Please unlock the phone screen and re-run.",
                    flush=True,
                )
                return 8
            if res.get("cands"):
                consec_empty = 0
                row_cache[r] = res
                if args.mode == "smart-kw" and kw:
                    kw_cache.setdefault(_norm_kw_key(kw, sort_sales), (r, res))
            else:
                consec_empty += 1
                if max_consec_empty > 0 and consec_empty >= max_consec_empty:
                    print(
                        f"[SEARCH_COOLDOWN_HALT] {consec_empty} consecutive empty/timeout results (last R{r} err={res.get('err', '')}). "
                        f"Likely PDD soft cooldown (~20-25 min); halting early instead of burning queue. "
                        f"Rest this device or switch to another device with --delay-min 6.0 --delay-max 10.0.",
                        flush=True,
                    )
                    return 9
            if i < len(jobs):
                time.sleep(random.uniform(d_min, d_max))

        total_dt = time.perf_counter() - batch_t0
        avg = (total_dt / executed) if executed else 0.0
        print(
            f"PDD_DONE executed={executed} reused={reused} cached={cached_cnt} "
            f"total={total_dt:.1f}s avg={avg:.1f}s/live-item",
            flush=True,
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
