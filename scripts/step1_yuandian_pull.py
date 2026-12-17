#!/usr/bin/env python3
"""
Step 1B (Yuandian SaaS Mode): Pull Active Sourcing Order from `saas.fuliops.cn/procurement-sourcing`
into a 100% pipeline-compatible `<workdir>/manifest.json` + `<workdir>/store/{row}.jpg` (pddauto v3.3).

Usage:
  # List orders currently in the Yuandian admin queue:
  python3 step1_yuandian_pull.py --list-tasks [--port 9222]

  # Pull currently open order (or explicit --task-no) into workdir:
  python3 step1_yuandian_pull.py \
    --workdir /abs/path/to/workdir \
    [--task-no YD-20261122-CG-000001] \
    [--only-pending] \
    [--port 9222]

Output:
  <workdir>/yuandian_rules.json   (live backend sourcing rules version & rules_text)
  <workdir>/yuandian_task.json    (raw task snapshot from Yuandian backend)
  <workdir>/store/{row}.jpg       (store hero photos, indexed by row_index)
  <workdir>/manifest.json         (100% compatible with step2_1688_search / step2_pdd_search / step3_render_judge_sheet)
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.cdp_yuandian import YuandianAdminClient
from step1_prepare import build_platform_policy, classify_route, download_store_img


def resolve_target_task_no(client: YuandianAdminClient, explicit_task_no: Optional[str]) -> str:
    if explicit_task_no:
        return explicit_task_no.strip()
    embedded = client.get_page_payload()
    if embedded and embedded.get("task", {}).get("task_no"):
        return str(embedded["task"]["task_no"])
    queue = client.list_tasks(status="all", page=1, page_size=80)
    items = queue.get("items") or []
    for preferred_status in ("sourcing", "pending", "ready_to_deliver"):
        hit = next((x for x in items if x.get("status") == preferred_status), None)
        if hit and hit.get("task_no"):
            return str(hit["task_no"])
    if items and items[0].get("task_no"):
        return str(items[0]["task_no"])
    raise RuntimeError("No sourcing task found in Yuandian admin queue.")


LOW_MARGIN_POOL_RECHECK_THRESHOLD = 0.30


def _pool_item_margin_below_threshold(it: Dict[str, Any], threshold: float = LOW_MARGIN_POOL_RECHECK_THRESHOLD) -> Optional[Tuple[float, float]]:
    """Return `(unit_purchase_price, margin_ratio)` if a pre-matched central-pool row has margin < threshold."""
    if str(it.get("match_status") or "").strip() != "matched":
        return None
    if not str(it.get("match_source") or "").strip().startswith("pool_"):
        return None
    try:
        retail = float(it.get("retail_price") or 0)
        if retail <= 0:
            return None
        uc = it.get("unit_purchase_price")
        if uc in (None, ""):
            paid = float(it.get("purchase_price") or 0)
            ratio = float(it.get("order_ratio") or 0)
            if paid <= 0 or ratio <= 0:
                return None
            uc_val = paid / ratio
        else:
            uc_val = float(uc)
        if uc_val <= 0:
            return None
        margin = 1.0 - (uc_val / retail)
        if margin < threshold:
            return (round(uc_val, 2), round(margin, 4))
    except Exception:
        return None
    return None


def build_manifest_from_task(
    task: Dict[str, Any],
    workdir: Path,
    only_pending: bool = False,
    rules: Optional[Dict[str, Any]] = None,
    workers: int = 6,
    download_images: bool = True,
    include_low_margin_pool: bool = True,
) -> Dict[str, Any]:
    store_dir = workdir / "store"
    store_dir.mkdir(parents=True, exist_ok=True)

    directed_service = str(task.get("directed_service") or "").strip().lower()
    directed_service_label = str(task.get("directed_service_label") or "").strip()

    rows_data: List[Dict[str, Any]] = []
    for idx, it in enumerate(task.get("items") or [], start=2):
        match_status = str(it.get("match_status") or "pending").strip()
        pool_low = _pool_item_margin_below_threshold(it) if include_low_margin_pool else None
        if only_pending and match_status != "pending" and pool_low is None:
            continue
        row_num = int(it.get("row_index") or idx)
        spuid = str(it.get("spuid") or "").strip()
        skuid = str(it.get("skuid") or "").strip()
        name = str(it.get("product_name") or "").strip()
        spec = str(it.get("spec_name") or "").strip()
        raw_retail = it.get("retail_price")
        try:
            retail = round(float(raw_retail), 2) if raw_retail not in (None, "") else 0.0
        except Exception:
            retail = 0.0
        img_url = str(it.get("main_image_url") or "").strip()

        category_txt = " ".join(
            str(it.get(k) or "").strip()
            for k in ("category", "category_name", "cat1", "cat2", "cat3", "first_category", "second_category")
            if it.get(k)
        )
        existing_channel = str(it.get("channel") or "").strip().lower()
        route = classify_route(name, spec, category=category_txt)
        if directed_service == "pdd_only" and existing_channel != "skip" and route not in ("combo", "fresh"):
            route = "pdd"
        elif directed_service == "1688_only" and existing_channel != "skip" and route not in ("combo", "fresh"):
            route = "1688"
        row_entry: Dict[str, Any] = {
            "row": row_num,
            "yuandian_item_id": int(it["id"]),
            "spuid": spuid,
            "skuid": skuid,
            "name": name,
            "spec": spec,
            "category": category_txt,
            "retail": retail,
            "store_img_url": img_url,
            "store_img_local": "",
            "status": match_status,
            "route": route,
            **build_platform_policy(route, directed_service=directed_service),
            "existing_channel": str(it.get("channel") or ""),
            "directed_service": directed_service,
        }
        if pool_low is not None:
            row_entry["recheck_reason"] = "pool_margin_below_30"
            row_entry["pool_unit_price"] = pool_low[0]
            row_entry["pool_margin_pct"] = round(pool_low[1] * 100.0, 1)
            row_entry["pool_supply_url"] = str(it.get("supply_url") or "")
        rows_data.append(row_entry)

    if download_images and rows_data:
        def _dl(item: Dict[str, Any]) -> None:
            item["store_img_local"] = download_store_img(item["row"], item["store_img_url"], store_dir)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_dl, rows_data))

    return {
        "policy_version": "v4.5",
        "source_mode": "yuandian_saas",
        "task_no": str(task.get("task_no") or ""),
        "platform": str(task.get("platform") or ""),
        "store_id": str(task.get("store_id") or ""),
        "store_name": str(task.get("store_name") or ""),
        "task_status": str(task.get("status") or ""),
        "directed_service": directed_service,
        "directed_service_label": directed_service_label,
        "rules_version": (rules or {}).get("version"),
        "workdir": str(workdir),
        "total": len(rows_data),
        "low_margin_recheck_count": sum(1 for x in rows_data if x.get("recheck_reason") == "pool_margin_below_30"),
        "routes": {
            k: sum(1 for x in rows_data if x["route"] == k)
            for k in ("1688", "pdd", "combo", "fresh")
        },
        "pdd_first_locked_count": sum(
            1 for x in rows_data if x.get("platform_policy") in ("pdd_first_lock", "pdd_only_lock")
        ),
        "pdd_only_locked_count": sum(1 for x in rows_data if x.get("platform_policy") == "pdd_only_lock"),
        "rows": rows_data,
    }


def build_manifest_from_tasks(
    tasks: List[Dict[str, Any]],
    workdir: Path,
    only_pending: bool = False,
    rules: Optional[Dict[str, Any]] = None,
    workers: int = 6,
    download_images: bool = True,
    include_low_margin_pool: bool = True,
) -> Dict[str, Any]:
    """Build a unified pipeline-compatible manifest across 1 or more Yuandian sourcing tasks.

    - Single task (`len(tasks) == 1`): preserves exact legacy single-order schema (`batch_mode: False`).
    - Multi-task batch (`len(tasks) > 1`): assigns unique sequential batch row numbers `1..N`
      so Step 2 (1688/PDD search) and Step 3 (visual judge sheet) run in one combined pass,
      while each row keeps its exact `task_no`, `task_row_index`, and `yuandian_item_id`
      for independent per-order Step 4 push & guarded settlement.
    """
    if not tasks:
        raise ValueError("build_manifest_from_tasks requires at least one task")
    if len(tasks) == 1:
        m = build_manifest_from_task(
            task=tasks[0],
            workdir=workdir,
            only_pending=only_pending,
            rules=rules,
            workers=workers,
            download_images=download_images,
            include_low_margin_pool=include_low_margin_pool,
        )
        tno = str(tasks[0].get("task_no") or "")
        for r in m.get("rows") or []:
            r.setdefault("task_no", tno)
            r.setdefault("task_row_index", int(r["row"]))
            r.setdefault("store_id", m.get("store_id") or "")
            r.setdefault("store_name", m.get("store_name") or "")
            r.setdefault("platform", m.get("platform") or "")
        m["batch_mode"] = False
        m["task_nos"] = [tno] if tno else []
        return m

    store_dir = workdir / "store"
    store_dir.mkdir(parents=True, exist_ok=True)

    rows_data: List[Dict[str, Any]] = []
    task_summaries: List[Dict[str, Any]] = []
    unique_stores: List[str] = []
    unique_platforms: List[str] = []
    seq_row = 1

    for task in tasks:
        tno = str(task.get("task_no") or "").strip()
        platform = str(task.get("platform") or "").strip()
        store_id = str(task.get("store_id") or "").strip()
        store_name = str(task.get("store_name") or "").strip()
        t_directed = str(task.get("directed_service") or "").strip().lower()
        t_directed_label = str(task.get("directed_service_label") or "").strip()
        if store_name and store_name not in unique_stores:
            unique_stores.append(store_name)
        if platform and platform not in unique_platforms:
            unique_platforms.append(platform)

        t_rows: List[int] = []
        for idx, it in enumerate(task.get("items") or [], start=2):
            match_status = str(it.get("match_status") or "pending").strip()
            pool_low = _pool_item_margin_below_threshold(it) if include_low_margin_pool else None
            if only_pending and match_status != "pending" and pool_low is None:
                continue
            orig_row = int(it.get("row_index") or idx)
            spuid = str(it.get("spuid") or "").strip()
            skuid = str(it.get("skuid") or "").strip()
            name = str(it.get("product_name") or "").strip()
            spec = str(it.get("spec_name") or "").strip()
            raw_retail = it.get("retail_price")
            try:
                retail = round(float(raw_retail), 2) if raw_retail not in (None, "") else 0.0
            except Exception:
                retail = 0.0
            img_url = str(it.get("main_image_url") or "").strip()

            category_txt = " ".join(
                str(it.get(k) or "").strip()
                for k in ("category", "category_name", "cat1", "cat2", "cat3", "first_category", "second_category")
                if it.get(k)
            )
            existing_ch = str(it.get("channel") or "").strip().lower()
            route = classify_route(name, spec, category=category_txt)
            if t_directed == "pdd_only" and existing_ch != "skip" and route not in ("combo", "fresh"):
                route = "pdd"
            elif t_directed == "1688_only" and existing_ch != "skip" and route not in ("combo", "fresh"):
                route = "1688"
            batch_row = seq_row
            seq_row += 1
            t_rows.append(batch_row)
            row_entry: Dict[str, Any] = {
                "row": batch_row,
                "task_no": tno,
                "task_row_index": orig_row,
                "yuandian_item_id": int(it["id"]),
                "store_id": store_id,
                "store_name": store_name,
                "platform": platform,
                "spuid": spuid,
                "skuid": skuid,
                "name": name,
                "spec": spec,
                "category": category_txt,
                "retail": retail,
                "store_img_url": img_url,
                "store_img_local": "",
                "status": match_status,
                "route": route,
                **build_platform_policy(route, directed_service=t_directed),
                "existing_channel": str(it.get("channel") or ""),
                "directed_service": t_directed,
            }
            if pool_low is not None:
                row_entry["recheck_reason"] = "pool_margin_below_30"
                row_entry["pool_unit_price"] = pool_low[0]
                row_entry["pool_margin_pct"] = round(pool_low[1] * 100.0, 1)
                row_entry["pool_supply_url"] = str(it.get("supply_url") or "")
            rows_data.append(row_entry)

        task_summaries.append({
            "task_no": tno,
            "platform": platform,
            "store_id": store_id,
            "store_name": store_name,
            "status": str(task.get("status") or ""),
            "directed_service": t_directed,
            "directed_service_label": t_directed_label,
            "pending_count": len(t_rows),
            "rows": t_rows,
        })

    if download_images and rows_data:
        def _dl(item: Dict[str, Any]) -> None:
            item["store_img_local"] = download_store_img(item["row"], item["store_img_url"], store_dir)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_dl, rows_data))

    task_nos = [str(t.get("task_no") or "").strip() for t in tasks if str(t.get("task_no") or "").strip()]
    return {
        "policy_version": "v4.5",
        "source_mode": "yuandian_saas_batch",
        "batch_mode": True,
        "batch_id": workdir.name,
        "task_no": "",
        "task_nos": task_nos,
        "tasks": task_summaries,
        "platform": unique_platforms[0] if len(unique_platforms) == 1 else ",".join(unique_platforms),
        "store_id": str(tasks[0].get("store_id") or "") if len(unique_stores) == 1 else "",
        "store_name": unique_stores[0] if len(unique_stores) == 1 else "、".join(unique_stores),
        "store_names": unique_stores,
        "task_status": "batch",
        "rules_version": (rules or {}).get("version"),
        "workdir": str(workdir),
        "total": len(rows_data),
        "low_margin_recheck_count": sum(1 for x in rows_data if x.get("recheck_reason") == "pool_margin_below_30"),
        "routes": {
            k: sum(1 for x in rows_data if x["route"] == k)
            for k in ("1688", "pdd", "combo", "fresh")
        },
        "pdd_first_locked_count": sum(
            1 for x in rows_data if x.get("platform_policy") in ("pdd_first_lock", "pdd_only_lock")
        ),
        "pdd_only_locked_count": sum(1 for x in rows_data if x.get("platform_policy") == "pdd_only_lock"),
        "rows": rows_data,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Step 1B: Pull Yuandian SaaS sourcing order(s) -> manifest.json & store images")
    ap.add_argument("--workdir", default=None, help="Working directory for manifest/cache/images (required unless --list-tasks)")
    ap.add_argument("--task-no", default=None, help="Explicit Yuandian task_no (auto-detects active page order if omitted)")
    ap.add_argument("--task-nos", default=None, help="Comma-separated Yuandian task_nos to coalesce into one batch manifest")
    ap.add_argument("--only-pending", action="store_true", help="Include only items with match_status == 'pending'")
    ap.add_argument("--list-tasks", action="store_true", help="List tasks in Yuandian admin queue and exit")
    ap.add_argument("--status", default="all", choices=["all", "pending", "sourcing", "ready_to_deliver", "completed"], help="[--list-tasks] Filter queue status")
    ap.add_argument("--port", type=int, default=None, help="Explicit Chrome remote debugging port (auto-discovers 9222..9229)")
    ap.add_argument("--workers", type=int, default=6, help="Concurrent store image download threads")
    args = ap.parse_args()

    with YuandianAdminClient(port=args.port) as client:
        if args.list_tasks:
            q = client.list_tasks(status=args.status)
            summary = [
                {
                    "task_no": x.get("task_no"),
                    "platform": x.get("platform"),
                    "store_name": x.get("store_name"),
                    "status": x.get("status"),
                    "valid_count": x.get("valid_count"),
                    "progress_pct": x.get("progress_pct"),
                    "prehold_amount": x.get("prehold_amount"),
                    "settled_amount": x.get("settled_amount"),
                }
                for x in (q.get("items") or [])
            ]
            print(json.dumps({"total": q.get("total", len(summary)), "items": summary}, ensure_ascii=False, indent=2))
            return 0

        if not args.workdir:
            raise SystemExit("--workdir is required unless --list-tasks is set")

        workdir = Path(args.workdir).resolve()
        workdir.mkdir(parents=True, exist_ok=True)

        rules = client.get_rules()
        explicit_nos: List[str] = []
        if args.task_nos:
            for part in str(args.task_nos).split(","):
                s = part.strip()
                if s and s not in explicit_nos:
                    explicit_nos.append(s)
        elif args.task_no:
            explicit_nos = [args.task_no.strip()]
        else:
            explicit_nos = [resolve_target_task_no(client, None)]

        tasks = [client.get_task_detail(tno) for tno in explicit_nos]

    (workdir / "yuandian_rules.json").write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    if len(tasks) == 1:
        (workdir / "yuandian_task.json").write_text(json.dumps(tasks[0], ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        (workdir / "yuandian_tasks.json").write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")

    manifest = build_manifest_from_tasks(
        tasks=tasks,
        workdir=workdir,
        only_pending=args.only_pending,
        rules=rules,
        workers=args.workers,
    )
    out_p = workdir / "manifest.json"
    out_p.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    missing_img = sum(1 for x in manifest["rows"] if not x["store_img_local"])
    if manifest.get("batch_mode"):
        print(
            f"OK: Pulled Yuandian BATCH ({len(tasks)} tasks: {', '.join(manifest['task_nos'])}; "
            f"{manifest['platform']} · {manifest['store_name']}) -> {out_p}"
        )
    else:
        print(
            f"OK: Pulled Yuandian task {manifest['task_no']} "
            f"({manifest['platform']} · {manifest['store_name']}, status={manifest['task_status']}) -> {out_p}"
        )
    print(f"    Rows: {manifest['total']} | Routes: {manifest['routes']} | Missing store imgs: {missing_img}")
    print(f"    Live Rules v{rules.get('version')}: saved -> {workdir / 'yuandian_rules.json'}")
    rules_text = str(rules.get("rules_text") or "").strip()
    if rules_text:
        print("--- LIVE YUANDIAN RULES ---")
        print(rules_text)
        print("---------------------------")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
