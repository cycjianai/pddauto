#!/usr/bin/env python3
"""
Step 4: Atomic 17-Column Excel Commit (Cols A..O + 1688 Col P 起购数 & Col Q 下单倍数)
+ Mandatory Red-Team Integrity Audit + Automatic Synchronized HTML Dashboard Export (pddauto v3.5)

Usage:
  # Apply verified multimodal judge decisions + audit + auto-generate synchronized HTML dashboard:
  python3 step4_apply_and_export.py \
    --excel /path/to/workbook.xlsx \
    --decisions /path/to/decisions.json \
    --pdd-img-dirs "/path/work/pdd_kw,/path/work/pdd_img" \
    [--html-out /path/to/workbook_直检看板.html]

  # Audit + regenerate synchronized HTML without modifying Excel:
  python3 step4_apply_and_export.py --excel /path/to/workbook.xlsx --audit-only
"""

from __future__ import annotations

import argparse
import glob
import html as html_lib
import json
import os
import re
import subprocess
import sys
import zipfile
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parent))
from step1_prepare import classify_route

ALLOWED_STATUS_ONLY = {"组合商品", "生鲜蔬果本地采购", "不匹配", "未匹配"}
ALLOWED_PDD_FALLBACK_REASONS = {"pdd_no_match", "pdd_low_margin"}
TARGET_MARGIN_RATIO = Decimal("0.5")
LOW_MARGIN_COMPARE_RATIO = Decimal("0.30")
MIN_KEEP_MARGIN_RATIO = Decimal("0.20")

# Artificial human annotations strictly forbidden in Col I (供货规格) unless verbatim inside supplier skuMap
FORBIDDEN_SPEC_PATTERNS = [
    (re.compile(r"[\(（][^()（）]*(?:包邮|免邮|起批|起订|券后|百亿补贴|店铺优惠|店铺券|关注券|平台券|官补|多人团|万人团|大促价|大促直降|限量低价|惊喜特价|凑单团|晚8限时|剔除仅1次|不含首单券|不含限1次|颜色随机同价|花色随机|款式随机|单价¥|每[支个片包袋瓶卷]¥|官方旗舰店|顺丰包邮|整箱发货|拍\d+[件份支双包箱]=)[^()（）]*[\)）]"), "人工括号备注/券后/包邮/起批注释"),
    (re.compile(r"\(¥[\d.]+\)\s*[+＋]|=1套|不重样|单只价¥"), "禁止硬拼多SKU合成套装/价格算式"),
    (re.compile(r"\s/\s"), "多维规格禁止用 ' / ' 分隔（必须用 '; '）"),
]


def _extract_valid_1688_specs(card: Dict[str, Any]) -> Set[str]:
    """Extract all valid verbatim Qianniuhua 1688 spec strings from an acard or sku_live JSON."""
    valid: Set[str] = set()
    # 1. Preferred: qnh_specs or raw skuMap from window.context.skuModel
    for qs in (card.get("qnh_specs") or []):
        s = str(qs.get("spec") or "")
        if s:
            valid.add(s)
    smap = card.get("skuMap") or {}
    if isinstance(smap, dict) and smap:
        for k in smap.keys():
            if "&gt;" in k:
                valid.add("; ".join(html_lib.unescape(p) for p in k.split("&gt;")))
            else:
                valid.add(html_lib.unescape(k))
    if valid:
        return valid

    # 2. Zero-SKU single item: exact 1688 offerTitle
    opts = [
        (o.strip() if isinstance(o, str) else str(o.get("v") or "").strip())
        for o in (card.get("options") or [])
    ]
    opts = [o for o in opts if o]
    rows = [
        str(x.get("v") or "").strip()
        for x in (card.get("rows") or [])
        if isinstance(x, dict) and str(x.get("v") or "").strip()
    ]
    sku_txt = str(card.get("sku") or "")
    if not opts and not rows and "匹配到" not in sku_txt and "\n规格:" not in ("\n" + sku_txt):
        t = str(card.get("offerTitle") or "").strip() or re.sub(
            r"\s*-\s*阿里巴巴\s*$", "", str(card.get("title") or "")
        ).strip()
        if t:
            valid.add(t)
        return valid

    # 3. Legacy acard DOM fallback (industrial KV / 1-tier / 2-tier)
    if not opts and not rows and "\n规格:" in ("\n" + sku_txt):
        for m in re.findall(r"(?:^|\n)规格:([^\n]+)", sku_txt):
            valid.add(m.strip())
    elif not opts and rows:
        valid.update(rows)
    elif opts and not rows and opts[0] != "全部":
        valid.update(opts)
    elif opts and rows and opts[0] != "全部":
        for o in opts:
            for rv in rows:
                valid.add(f"{o}; {rv}")
    return valid


def _load_1688_card_index(acard_dirs: List[Path]) -> Dict[str, Set[str]]:
    """Build oid -> set of valid verbatim Qianniuhua spec strings."""
    idx: Dict[str, Set[str]] = {}
    for d in acard_dirs:
        if not d.is_dir():
            continue
        for fp in glob.glob(str(d / "*.json")):
            try:
                card = json.loads(Path(fp).read_text(encoding="utf-8"))
            except Exception:
                continue
            oid = str(card.get("oid") or "").strip()
            if not oid:
                m = re.match(r"^(?:\d+-)?(\d+)", Path(fp).name)
                oid = m.group(1) if m else ""
            if not oid:
                continue
            specs = _extract_valid_1688_specs(card)
            if specs:
                idx.setdefault(oid, set()).update(specs)
    return idx


def validate_verbatim_spec(
    row: int,
    source: str,
    spec: str,
    card_index: Dict[str, Set[str]],
    allow_unverified_spec: bool = False,
) -> None:
    """HARD GATE: Enforce zero artificial notes & byte-for-byte supplier SKU match (1688 & PDD)."""
    is_1688 = "1688.com" in source
    matched_in_card = False

    if is_1688:
        m = re.search(r"/offer/(\d+)\.html", source)
        oid = m.group(1) if m else ""
        if oid and oid in card_index:
            valid_specs = card_index[oid]
            if spec in valid_specs:
                matched_in_card = True
            elif not allow_unverified_spec:
                samples = sorted(valid_specs)[:6]
                raise RuntimeError(
                    f"Row {row} REJECTED (Verbatim 1688 Spec Gate): spec {spec!r} does NOT match any "
                    f"real SKU on 1688 offer {oid} byte-for-byte! Valid samples: {samples}"
                )

    # Even for PDD (or 1688 without cached card), block artificial annotations unless literally present in supplier skuMap
    if not matched_in_card and not allow_unverified_spec:
        for pat, desc in FORBIDDEN_SPEC_PATTERNS:
            if pat.search(spec):
                raise RuntimeError(
                    f"Row {row} REJECTED (Zero-Annotation Spec Gate): spec {spec!r} contains forbidden "
                    f"{desc}! Col I MUST be the exact selectable supplier SKU text with ZERO human notes."
                )


def collect_pdd_evidence_dirs(
    base_dirs: Optional[List[Path]] = None,
    explicit_pdd_dirs: Optional[List[Path]] = None,
) -> List[Path]:
    """Discover all directories that may hold PDD search JSON artifacts (R{row}.json)."""
    seen: Set[Path] = set()
    out: List[Path] = []

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        if rp.is_dir() and rp not in seen:
            seen.add(rp)
            out.append(rp)

    for d in (explicit_pdd_dirs or []):
        _add(d)
        if d.parent.is_dir():
            for sib in sorted(d.parent.glob("pdd*")):
                _add(sib)

    for b in (base_dirs or []):
        if not b or not b.is_dir():
            continue
        if b.name.startswith("pdd"):
            _add(b)
        for sub in sorted(b.glob("pdd*")):
            _add(sub)
    return out


def has_pdd_search_evidence(row: int, pdd_dirs: List[Path]) -> bool:
    """Verify at least one non-blocked PDD search JSON (R{row}.json) exists on disk."""
    fname = f"R{row}.json"
    for d in pdd_dirs:
        fp = d / fname
        if not fp.is_file():
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("blocked") is True:
            continue
        if "cands" not in data and "candidates" not in data:
            continue
        if data.get("row") is not None and int(data["row"]) != row:
            continue
        return True
    return False


def load_manifest_index(manifest_path: Optional[Path]) -> tuple[Dict[str, Dict[str, Any]], Dict[int, Dict[str, Any]]]:
    """Load manifest.json indexed by skuid and row number."""
    by_skuid: Dict[str, Dict[str, Any]] = {}
    by_row: Dict[int, Dict[str, Any]] = {}
    if not manifest_path or not manifest_path.is_file():
        return by_skuid, by_row
    try:
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return by_skuid, by_row
    for it in (m.get("rows") or []):
        sk = str(it.get("skuid") or "").strip()
        if sk:
            by_skuid[sk] = it
        if it.get("row") is not None:
            by_row[int(it["row"])] = it
    return by_skuid, by_row


def is_row_pdd_first_locked(
    row: int,
    skuid: str,
    name: str,
    spec: str,
    manifest_by_skuid: Dict[str, Dict[str, Any]],
    manifest_by_row: Dict[int, Dict[str, Any]],
    category: str = "",
) -> bool:
    """Return True if this SKU is locked to Round-1 PDD search (food/FMCG)."""
    m_item = manifest_by_skuid.get(skuid) or manifest_by_row.get(row)
    if m_item is not None:
        pol = str(m_item.get("platform_policy") or "").strip()
        if pol == "pdd_first_lock":
            return True
        if pol in ("1688_first", "no_sourcing"):
            # Double-check category if manifest was built before v3.4
            cat = category or " ".join(str(m_item.get(k) or "") for k in ("category", "cat1", "cat2", "cat3"))
            return classify_route(name, spec, category=cat) == "pdd"
        if m_item.get("route") == "pdd":
            return True
    return classify_route(name, spec, category=category) == "pdd"


def validate_platform_policy_gate(
    row: int,
    skuid: str,
    name: str,
    spec: str,
    source: str,
    retail: Decimal,
    decision_item: Dict[str, Any],
    manifest_by_skuid: Dict[str, Dict[str, Any]],
    manifest_by_row: Dict[int, Dict[str, Any]],
    pdd_dirs: List[Path],
    category: str = "",
) -> None:
    """HARD GATE (pddauto v3.4): Round-1 PDD Lock for food/FMCG items.
    Writing a 1688 URL to a PDD-first item is ONLY permitted when:
      1) Real non-blocked PDD search evidence (pdd_*/R{row}.json) exists on disk; AND
      2) decision explicitly states pdd_fallback_reason in {'pdd_no_match', 'pdd_low_margin'}; AND
      3) If pdd_fallback_reason == 'pdd_low_margin' and pdd_best_unit_price is given, margin < 50%.
    """
    if "1688.com" not in source:
        return
    if not is_row_pdd_first_locked(row, skuid, name, spec, manifest_by_skuid, manifest_by_row, category=category):
        return

    if not has_pdd_search_evidence(row, pdd_dirs):
        raise RuntimeError(
            f"Row {row} ({skuid}) REJECTED (PDD-First Round-1 Gate): food/FMCG item '{name[:28]}' is locked to "
            f"Round-1 PDD, but ZERO PDD search artifacts (pdd_*/R{row}.json) exist on disk! "
            f"You MUST run step2_pdd_search.py FIRST before falling back to 1688."
        )

    reason = str(decision_item.get("pdd_fallback_reason") or "").strip()
    if reason not in ALLOWED_PDD_FALLBACK_REASONS:
        raise RuntimeError(
            f"Row {row} ({skuid}) REJECTED (PDD-First Round-1 Gate): falling back to 1688 on a PDD-first "
            f"food/FMCG item requires explicit 'pdd_fallback_reason' in {sorted(ALLOWED_PDD_FALLBACK_REASONS)}, "
            f"got {reason!r}."
        )

    if reason == "pdd_low_margin" and decision_item.get("pdd_best_unit_price") not in (None, "") and retail > 0:
        pdd_uc = Decimal(str(decision_item["pdd_best_unit_price"]))
        if pdd_uc <= 0:
            raise RuntimeError(f"Row {row} invalid pdd_best_unit_price={pdd_uc}")
        pdd_margin = Decimal("1") - (pdd_uc / retail)
        if pdd_margin >= TARGET_MARGIN_RATIO:
            raise RuntimeError(
                f"Row {row} ({skuid}) REJECTED (PDD-First Margin Gate): PDD best unit price ¥{pdd_uc} already "
                f"achieves {float(pdd_margin) * 100:.1f}% margin (>=50%) vs retail ¥{retail}; "
                f"falling back to 1688 is FORBIDDEN!"
            )


def validate_margin_floor_and_comparison(
    row: int,
    skuid: str,
    retail: Decimal,
    units: Decimal,
    paid: Decimal,
    decision_item: Dict[str, Any],
    allow_below_min_margin: bool = False,
) -> Optional[Decimal]:
    """HARD GATE (pddauto v4.5):
    - When retail > 0, if margin < 20% (`MIN_KEEP_MARGIN_RATIO`): REJECT matched write!
      Agent MUST compare >=3 links first and if the true lowest link is still < 20%, drop as unmatched.
    - When 20% <= margin < 30% (`LOW_MARGIN_COMPARE_RATIO`): require explicit `"low_margin_compared": true`
      attesting >= 3 candidate links were clicked & compared and this is the lowest valid price.
    """
    if retail <= 0:
        return None
    uc = paid / units
    margin = Decimal("1") - (uc / retail)
    if allow_below_min_margin:
        return margin
    if margin < MIN_KEEP_MARGIN_RATIO:
        raise RuntimeError(
            f"Row {row} ({skuid}) REJECTED (Margin Floor Gate <20%): unit cost ¥{uc:.2f} vs retail ¥{retail} "
            f"yields {float(margin) * 100:.1f}% margin (< 20%). You MUST compare >=3 links to find a cheaper match; "
            f"if the true lowest link is still < 20%, drop this item as unmatched (未匹配/不匹配) instead of filling!"
        )
    if margin < LOW_MARGIN_COMPARE_RATIO and decision_item.get("low_margin_compared") is not True:
        raise RuntimeError(
            f"Row {row} ({skuid}) REJECTED (Low-Margin Multi-Link Compare Gate <30%): unit cost ¥{uc:.2f} vs retail "
            f"¥{retail} yields {float(margin) * 100:.1f}% margin (< 30%). You MUST inspect & compare at least 3 "
            f"candidate links (2nd, 3rd, and keyword fallback if needed) to verify this is the lowest valid price, "
            f"then explicitly mark '\"low_margin_compared\": true' in decisions.json!"
        )
    return margin


def apply_decisions(
    excel_path: Path,
    sheet_name: str,
    decisions_path: Path,
    acard_dirs: Optional[List[Path]] = None,
    allow_unverified_spec: bool = False,
    manifest_path: Optional[Path] = None,
    pdd_dirs: Optional[List[Path]] = None,
    allow_below_min_margin: bool = False,
) -> int:
    items: List[Dict[str, Any]] = json.loads(decisions_path.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        raise ValueError("decisions.json must be a JSON array")

    # Auto-discover sibling acard/ and sku_live/ directories for strict 1688 byte-for-byte spec validation
    dirs_to_load: List[Path] = []
    if acard_dirs:
        dirs_to_load.extend(acard_dirs)
    for cand_dir in (decisions_path.parent / "sku_live", decisions_path.parent / "acard"):
        if cand_dir.is_dir() and cand_dir not in dirs_to_load:
            dirs_to_load.append(cand_dir)
    card_index = _load_1688_card_index(dirs_to_load)

    # Auto-discover manifest.json & PDD search evidence directories for Round-1 PDD Lock Gate
    resolved_manifest = manifest_path if (manifest_path and manifest_path.is_file()) else (decisions_path.parent / "manifest.json")
    manifest_by_skuid, manifest_by_row = load_manifest_index(resolved_manifest if resolved_manifest.is_file() else None)
    evidence_pdd_dirs = collect_pdd_evidence_dirs(
        base_dirs=[decisions_path.parent, resolved_manifest.parent if resolved_manifest else decisions_path.parent],
        explicit_pdd_dirs=pdd_dirs,
    )

    wb = openpyxl.load_workbook(excel_path, data_only=False)
    ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.active
    p1_hdr = str(ws.cell(1, 16).value or "").strip()
    q1_hdr = str(ws.cell(1, 17).value or "").strip()
    # Standard v3.5 17-column mode: active whenever Col P/Q are blank (upgrade 15->17 cols) or labeled 起购数/下单倍数
    has_moq_cols = (p1_hdr in ("", "起购数") and q1_hdr in ("", "下单倍数"))
    updated = 0

    for it in items:
        r = int(it["row"])
        sku_expected = str(it.get("skuid") or "").strip()
        sku_actual = str(ws.cell(r, 2).value or "").strip()
        if not sku_expected:
            raise RuntimeError(f"Row {r} missing required 'skuid' lock field in decisions.json!")
        if sku_expected != sku_actual:
            raise RuntimeError(f"Row {r} SKUID mismatch: expected {sku_expected}, got {sku_actual}")

        # Status-only classification (e.g. 组合商品 / 生鲜蔬果本地采购 / 不匹配)
        if it.get("status_only"):
            st = str(it["status_only"]).strip()
            if st not in ALLOWED_STATUS_ONLY:
                raise RuntimeError(f"Row {r} invalid status_only '{st}', allowed: {sorted(ALLOWED_STATUS_ONLY)}")
            ws.cell(r, 14).value = st
            if st in ("组合商品", "生鲜蔬果本地采购"):
                ws.cell(r, 8).value = st
                cols_to_clear = (9, 10, 11, 12, 13, 15, 16, 17) if has_moq_cols else (9, 10, 11, 12, 13, 15)
                for col in cols_to_clear:
                    ws.cell(r, col).value = None
            updated += 1
            continue

        # Verified matched item: MUST have visual_verified=True
        if it.get("visual_verified") is not True:
            raise RuntimeError(f"Row {r} rejected: missing 'visual_verified': true (blind writes prohibited!)")

        source = str(it["source"]).strip()
        # Preserve internal consecutive spaces verbatim! Only strip CR/LF newlines.
        spec = str(it["spec"]).strip("\r\n")
        is_pdd_source = "yangkeduo.com" in source.lower() or "pinduoduo.com" in source.lower()
        checkout = str(it.get("checkout") or ("" if is_pdd_source else source)).strip()
        if not source.startswith("http"):
            raise RuntimeError(f"Row {r} invalid source URL: {source}")
        if is_pdd_source and checkout:
            low_co = checkout.lower()
            if "group_id=" in low_co:
                raise RuntimeError(f"Row {r} REJECTED (PDD Checkout Gate): checkout URL must NOT contain group_id: {checkout}")
            if (
                "order_checkout.html" not in low_co
                or not re.search(r"[?&]goods_id=(\d{6,22})(?:&|$)", checkout)
                or not re.search(r"[?&]sku_id=(\d{6,22})(?:&|$)", checkout)
            ):
                raise RuntimeError(
                    f"Row {r} REJECTED (PDD Checkout Gate): non-empty PDD checkout URL MUST be a real order_checkout.html?goods_id=...&sku_id=... "
                    f"(leave checkout empty when only supplying goods.html + spec), got: {checkout!r}"
                )
        if not spec.strip():
            raise RuntimeError(f"Row {r} empty spec")

        # HARD GATE: Zero artificial notes & exact verbatim supplier SKU match (1688 + PDD)
        validate_verbatim_spec(
            row=r,
            source=source,
            spec=spec,
            card_index=card_index,
            allow_unverified_spec=allow_unverified_spec,
        )

        units = Decimal(str(it["units"]))
        paid = Decimal(str(it["paid"]))
        if units <= 0 or paid <= 0:
            raise RuntimeError(f"Row {r} invalid units={units} or paid={paid}")

        retail = Decimal(str(ws.cell(r, 6).value or 0))

        # HARD GATE (v4.5): Margin Floor (<20% drop) & <30% Multi-Link Comparison Gate
        validate_margin_floor_and_comparison(
            row=r,
            skuid=sku_expected,
            retail=retail,
            units=units,
            paid=paid,
            decision_item=it,
            allow_below_min_margin=allow_below_min_margin,
        )

        # HARD GATE (v3.4): Round-1 PDD Lock for food/FMCG — block 1688 without real PDD disk evidence + fallback reason
        validate_platform_policy_gate(
            row=r,
            skuid=sku_expected,
            name=str(ws.cell(r, 4).value or "").strip(),
            spec=str(ws.cell(r, 5).value or "").strip(),
            source=source,
            retail=retail,
            decision_item=it,
            manifest_by_skuid=manifest_by_skuid,
            manifest_by_row=manifest_by_row,
            pdd_dirs=evidence_pdd_dirs,
        )
        if retail > 0:
            margin = Decimal("1") - (paid / units) / retail
            status = "已核可采购" if margin >= Decimal("0.5") else "已核同款(毛利<50%)"
        else:
            status = "已核同款(售价为0)"

        is_1688 = "1688.com" in source
        img_url = str(it.get("img_url") or "").strip()
        if is_1688 and not img_url.startswith("http"):
            raise RuntimeError(f"Row {r} 1688 row MUST include HD CDN 'img_url' for Col O!")
        if not is_1688 and "alicdn.com" in img_url:
            img_url = ""

        # Validate 1688 MOQ (Col P 起购数) & Order Multiple (Col Q 下单倍数) (MANDATORY in v3.5 for all 1688 rows)
        moq_val: Optional[int] = None
        mult_val: Optional[int] = None
        if is_1688 and (has_moq_cols or it.get("moq") is not None or it.get("order_multiple") is not None):
            if it.get("moq") in (None, "") or it.get("order_multiple") in (None, ""):
                raise RuntimeError(
                    f"Row {r} REJECTED (1688 MOQ/Multiple Gate): 1688 row MUST include positive integer "
                    f"'moq' (起购数, QNH minOrderQuantity) and 'order_multiple' (下单倍数, QNH batchNumber)!"
                )
            try:
                moq_val = int(it["moq"])
                mult_val = int(it["order_multiple"])
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f"Row {r} invalid non-integer moq/order_multiple: {exc}") from exc
            if moq_val < 1 or mult_val < 1:
                raise RuntimeError(f"Row {r} invalid moq={moq_val} or order_multiple={mult_val} (must be >= 1)")

        # Write strictly to H..Q (Cols 8..17); A..G are strictly read-only!
        ws.cell(r, 8).value = source
        ws.cell(r, 9).value = spec
        ws.cell(r, 10).value = checkout
        ws.cell(r, 11).value = float(units) if units != int(units) else int(units)
        ws.cell(r, 12).value = float(paid)
        ws.cell(r, 13).value = f"=ROUND(L{r}/K{r},2)"
        ws.cell(r, 14).value = status
        ws.cell(r, 15).value = img_url or None
        if has_moq_cols or moq_val is not None:
            ws.cell(r, 16).value = moq_val if is_1688 else None
            ws.cell(r, 17).value = mult_val if is_1688 else None

        # Clean any legacy 1688 CDN URL accidentally sitting in Col C (分配人)
        c3 = ws.cell(r, 3).value
        if isinstance(c3, str) and c3.strip().startswith("http"):
            ws.cell(r, 3).value = None

        updated += 1

    # Ensure Col O / P / Q headers are properly labeled in standard 17-column layout
    if not ws.cell(1, 15).value:
        ws.cell(1, 15).value = "供货商主图"
    if has_moq_cols:
        if not ws.cell(1, 16).value:
            ws.cell(1, 16).value = "起购数"
        if not ws.cell(1, 17).value:
            ws.cell(1, 17).value = "下单倍数"

    tmp = excel_path.with_suffix(".pddauto_tmp.xlsx")
    wb.save(tmp)
    try:
        with zipfile.ZipFile(tmp) as z:
            bad = z.testzip()
            if bad:
                raise RuntimeError(f"Corrupted xlsx zip member: {bad}")
        os.replace(tmp, excel_path)
    finally:
        if tmp.exists():
            tmp.unlink()

    print(f"COMMIT_OK: Updated {updated} rows in {excel_path} (ZIP integrity OK)")
    return updated


def run_redteam_audit(
    excel_path: Path,
    sheet_name: str,
    manifest_path: Optional[Path] = None,
    pdd_dirs: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    with zipfile.ZipFile(excel_path) as z:
        bad = z.testzip()
        if bad:
            raise RuntimeError(f"ZIP CORRUPTION DETECTED: {bad}")

    manifest_by_skuid, manifest_by_row = load_manifest_index(manifest_path)
    evidence_pdd_dirs = collect_pdd_evidence_dirs(
        base_dirs=[manifest_path.parent] if (manifest_path and manifest_path.is_file()) else [],
        explicit_pdd_dirs=pdd_dirs,
    )

    wb = openpyxl.load_workbook(excel_path, data_only=False)
    ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.active
    has_moq_cols = (
        str(ws.cell(1, 16).value or "").strip() == "起购数"
        and str(ws.cell(1, 17).value or "").strip() == "下单倍数"
    )

    cnt = Counter()
    plat = Counter()
    bad_formula = 0
    stale_c_matched = 0
    stale_o_pdd = 0
    miss_o_1688 = 0
    miss_moq_1688 = 0
    stale_moq_pdd = 0
    bad_spec_annotations = []
    tiny_cost = []
    single_pack_low = []
    below_min_margin_20 = []
    low_margin_under_30 = []
    inversions = []
    pdd_first_1688_total = 0
    pdd_first_unverified_1688 = []

    for r in range(2, ws.max_row + 1):
        name = str(ws.cell(r, 4).value or "").strip()
        if not name and not ws.cell(r, 1).value:
            continue
        skuid = str(ws.cell(r, 2).value or "").strip()
        store_spec = str(ws.cell(r, 5).value or "").strip()
        st = str(ws.cell(r, 14).value or "").strip()
        cnt[st or "(空)"] += 1
        src = str(ws.cell(r, 8).value or "").strip()
        o_val = str(ws.cell(r, 15).value or "").strip()
        c3 = ws.cell(r, 3).value

        if st in ("已核可采购", "已核同款(毛利<50%)", "已核同款(售价为0)", "匹配", "已翻新1"):
            spec_val = str(ws.cell(r, 9).value or "")
            for pat, desc in FORBIDDEN_SPEC_PATTERNS:
                if pat.search(spec_val):
                    bad_spec_annotations.append((r, desc, spec_val[:50]))
                    break
            if isinstance(c3, str) and c3.strip().startswith("http"):
                stale_c_matched += 1
            if "1688.com" in src:
                plat["1688"] += 1
                if not o_val.startswith("http"):
                    miss_o_1688 += 1
                if has_moq_cols:
                    p_val = ws.cell(r, 16).value
                    q_val = ws.cell(r, 17).value
                    try:
                        bad_pq = p_val in (None, "") or q_val in (None, "") or int(p_val) < 1 or int(q_val) < 1
                    except (TypeError, ValueError):
                        bad_pq = True
                    if bad_pq:
                        miss_moq_1688 += 1
                if is_row_pdd_first_locked(r, skuid, name, store_spec, manifest_by_skuid, manifest_by_row):
                    pdd_first_1688_total += 1
                    if evidence_pdd_dirs and not has_pdd_search_evidence(r, evidence_pdd_dirs):
                        pdd_first_unverified_1688.append((r, skuid, name[:28]))
            elif "yangkeduo.com" in src or "pinduoduo.com" in src:
                plat["拼多多"] += 1
                if "alicdn.com" in o_val:
                    stale_o_pdd += 1
                if has_moq_cols:
                    p_val = ws.cell(r, 16).value
                    q_val = ws.cell(r, 17).value
                    if p_val not in (None, "") or q_val not in (None, ""):
                        stale_moq_pdd += 1
            else:
                plat["其他"] += 1

            m_f = str(ws.cell(r, 13).value or "")
            if not m_f.startswith("=ROUND("):
                bad_formula += 1

            try:
                retail = float(ws.cell(r, 6).value or 0)
                u = float(ws.cell(r, 11).value or 1)
                p = float(ws.cell(r, 12).value or 0)
                uc = p / u
            except Exception:
                continue

            if retail > 0:
                margin = (1.0 - uc / retail) * 100.0
                if uc > retail:
                    inversions.append((r, retail, round(uc, 3), name[:24]))
                if margin < 20.0:
                    below_min_margin_20.append((r, round(margin, 1), retail, round(uc, 3), name[:24]))
                elif margin < 30.0:
                    low_margin_under_30.append((r, round(margin, 1), retail, round(uc, 3), name[:24]))
                if retail >= 3.0 and u >= 10 and uc < retail * 0.07:
                    tiny_cost.append((r, retail, u, p, round(uc, 3), name[:24]))
                if u == 1 and margin < 25.0:
                    single_pack_low.append((r, round(margin, 1), retail, p, name[:24], str(ws.cell(r, 9).value or "")[:24]))

    report = {
        "zip_ok": True,
        "status": dict(cnt),
        "platforms": dict(plat),
        "bad_formula": bad_formula,
        "stale_c_matched": stale_c_matched,
        "stale_o_pdd": stale_o_pdd,
        "miss_o_1688": miss_o_1688,
        "miss_moq_1688": miss_moq_1688,
        "stale_moq_pdd": stale_moq_pdd,
        "bad_spec_annotations": bad_spec_annotations,
        "pdd_first_1688_total": pdd_first_1688_total,
        "pdd_first_unverified_1688": pdd_first_unverified_1688,
        "tiny_cost_suspects": tiny_cost,
        "single_pack_low_margin": single_pack_low,
        "below_min_margin_20": below_min_margin_20,
        "low_margin_under_30": low_margin_under_30,
        "inversions": inversions,
    }
    print("=== RED-TEAM INTEGRITY AUDIT ===")
    print(f"  ZIP: OK | Status: {report['status']} | Platforms: {report['platforms']}")
    print(
        f"  bad_formula={bad_formula} | stale_c_matched={stale_c_matched} | "
        f"stale_o_pdd={stale_o_pdd} | miss_o_1688={miss_o_1688} | miss_moq_1688={miss_moq_1688} | "
        f"stale_moq_pdd={stale_moq_pdd} | bad_spec_annotations={len(bad_spec_annotations)} | "
        f"pdd_first_1688={pdd_first_1688_total} (unverified_no_pdd_evidence={len(pdd_first_unverified_1688)})"
    )
    for x in pdd_first_unverified_1688[:10]:
        print("   [PDD_FIRST_UNVERIFIED_1688]", x)
    for x in bad_spec_annotations[:10]:
        print("   [BAD_SPEC]", x)
    print(f"  tiny_cost_suspects (possible single-piece miscount): {len(tiny_cost)}")
    for x in tiny_cost[:10]:
        print("   ", x)
    print(f"  single_pack_low_margin (K=1 & margin<25%): {len(single_pack_low)}")
    for x in single_pack_low[:10]:
        print("   ", x)
    print(f"  below_min_margin_20 (margin<20%, MUST drop): {len(below_min_margin_20)}")
    for x in below_min_margin_20[:10]:
        print("   ", x)
    print(f"  low_margin_under_30 (20%<=margin<30%, verify >=3 links compared): {len(low_margin_under_30)}")
    for x in low_margin_under_30[:10]:
        print("   ", x)
    print(f"  price_inversions (unit_cost > retail): {len(inversions)}")
    for x in inversions[:10]:
        print("   ", x)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Step 4: Atomic Excel commit + Red-Team Audit + Synchronized HTML Export")
    ap.add_argument("--excel", required=True, help="Target 15/17-column Excel workbook path")
    ap.add_argument("--sheet", default="门店商品", help="Worksheet name (default 门店商品)")
    ap.add_argument("--decisions", default=None, help="Path to visually-verified decisions.json")
    ap.add_argument("--manifest", default=None, help="Optional path to manifest.json (auto-discovered next to decisions.json if omitted)")
    ap.add_argument("--acard-dirs", default="", help="Comma-separated dirs containing 1688 acard/sku_live JSONs for strict verbatim spec validation")
    ap.add_argument("--allow-unverified-spec", action="store_true", help="Emergency bypass for verbatim spec check (NOT recommended)")
    ap.add_argument("--audit-only", action="store_true", help="Skip Excel write; run audit + HTML export only")
    ap.add_argument("--html-out", default=None, help="Output HTML path (default: <excel_dir>/<excel_stem>_直检看板.html)")
    ap.add_argument("--pdd-img-dirs", default="", help="Comma-separated dirs/globs containing PDD R*_hero.jpg and R*.json evidence")
    ap.add_argument("--no-html", action="store_true", help="Skip HTML generation (NOT recommended for final delivery)")
    args = ap.parse_args()

    excel_p = Path(args.excel).resolve()
    pdd_dirs = [Path(s.strip()).resolve() for s in args.pdd_img_dirs.split(",") if s.strip()]
    manifest_p = Path(args.manifest).resolve() if args.manifest else None
    if not manifest_p and args.decisions:
        cand_m = Path(args.decisions).resolve().parent / "manifest.json"
        if cand_m.is_file():
            manifest_p = cand_m
    if not manifest_p and pdd_dirs:
        cand_m = pdd_dirs[0].parent / "manifest.json"
        if cand_m.is_file():
            manifest_p = cand_m

    if not args.audit_only:
        if not args.decisions:
            raise SystemExit("Provide --decisions <file.json> or pass --audit-only")
        ac_dirs = [Path(s.strip()).resolve() for s in args.acard_dirs.split(",") if s.strip()]
        apply_decisions(
            excel_p,
            args.sheet,
            Path(args.decisions).resolve(),
            acard_dirs=ac_dirs,
            allow_unverified_spec=args.allow_unverified_spec,
            manifest_path=manifest_p,
            pdd_dirs=pdd_dirs,
        )

    run_redteam_audit(excel_p, args.sheet, manifest_path=manifest_p, pdd_dirs=pdd_dirs)

    if not args.no_html:
        html_out = Path(args.html_out).resolve() if args.html_out else excel_p.with_name(f"{excel_p.stem}_直检看板.html")
        exporter = Path(__file__).resolve().parent / "export_visual_audit_html.py"
        cmd = [
            sys.executable,
            str(exporter),
            "--excel", str(excel_p),
            "--sheet", args.sheet,
            "--output", str(html_out),
        ]
        if args.pdd_img_dirs:
            cmd.extend(["--pdd-img-dirs", args.pdd_img_dirs])
        subprocess.run(cmd, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
