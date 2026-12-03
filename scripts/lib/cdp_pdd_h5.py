#!/usr/bin/env python3
"""
Pinduoduo H5 100% Silent Background Chrome CDP Probe, Anti-Degrade SKU Hydrator & Checkout URL Resolver (pddauto v3.7)
- Uses an isolated temporary background tab (`Target.createTarget(..., background=True)`)
  and closes it in `finally`: NEVER steals focus/mouse and NEVER touches existing business tabs.
- Fast 1-second login probe (`probe_pdd_h5_login`): detects `login.html` redirect immediately so
  batch runs NEVER waste minutes probing dozens of URLs when H5 session is logged out.
- Defeats PDD's H5 `ambiguousPrice=1` ("¥2?.? 前往APP查看价格", stripped `specs`, `groupPrice=0`)
  AND `/oak/integration/render/sku` fake sold-out (`status=5`):
    1) Reads all `skuID`s + `isOnsale` + `quantity` from `goods.html` `window.rawData` (always present).
    2) Hydrates full verbatim `specifications`, real `unitPriceForCent`, stock & shop promotions in ONE
       `GET /transac_batch_checkout.html?goods_list=[...all on-sale skuIDs...]` call (chunked <=25 SKUs/req)
       with single-SKU `order_checkout.html` fallback for any SKU rejected from merge-pay (`cartInfo.useless`).
- Builds canonical, verified, NO-`group_id` PDD checkout URLs:
    `https://mobile.yangkeduo.com/order_checkout.html?goods_id={gid}&sku_id={sid}&goods_number=1`
- STRICT ANTI-CAPTCHA / NO-BYPASS:
  Immediately aborts and returns `blocked=True` on any verification/risk/captcha prompt.
"""

from __future__ import annotations

import json
import random
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from lib.cdp_1688 import CDPSession, _http_json, discover_cdp_base

H5_RISK_RE = re.compile(
    r"请完成验证|安全验证|滑动验证|访问频繁|访问过于频繁|操作频繁|异常访问|人机验证|anti_content|verify_auth"
)

H5_STATE_JS = r"""(() => {
  const url = location.href || '';
  const title = document.title || '';
  const body = (document.body && document.body.innerText ? document.body.innerText : '').slice(0, 1500);
  const loginRedirect = /\/login\.html|\/login\b|account_login/i.test(url)
    || /登录拼多多|验证码登录|微信一键登录|请先登录/.test(body);
  const risk = /请完成验证|安全验证|滑动验证|访问频繁|访问过于频繁|操作频繁|异常访问|人机验证/.test(body)
    || /verify|captcha|punish/i.test(url);

  let goods = null;
  let store = null;
  try {
    const rd = window.rawData || window.__INITIAL_STATE__ || null;
    if (rd && rd.store && rd.store.initDataObj) {
      store = rd.store.initDataObj;
      goods = store.goods || null;
    } else if (rd && rd.goods) {
      goods = rd.goods;
    }
  } catch (e) {}

  let personalLoggedIn = false;
  if (/personal\.html/i.test(url) && !loginRedirect && !risk) {
    personalLoggedIn = /我的订单|待付款|待发货|待收货|个人中心/.test(body) || !!window.rawData;
  }

  let payload = null;
  if (goods && typeof goods === 'object') {
    const ambiguousPrice = Number(store?.oakData?.control?.ambiguousPrice ?? goods?.ambiguousPrice ?? 0) === 1;
    const skus = Array.isArray(goods.skus) ? goods.skus.map(s => ({
      skuID: s.skuID ?? s.skuId ?? s.sku_id ?? '',
      groupPrice: s.groupPrice ?? s.group_price ?? '',
      normalPrice: s.normalPrice ?? s.normal_price ?? '',
      price: s.price ?? '',
      quantity: s.quantity ?? s.stock ?? null,
      isOnsale: s.isOnsale ?? s.is_onsale ?? 1,
      thumbUrl: s.thumbUrl ?? s.thumb_url ?? '',
      specs: Array.isArray(s.specs) ? s.specs.map(sp => ({
        spec_key: sp.spec_key ?? sp.specKey ?? '',
        spec_value: sp.spec_value ?? sp.specValue ?? '',
      })) : [],
    })) : [];
    const groups = Array.isArray(goods.groupTypes) ? goods.groupTypes : [];
    const groupId = (groups.find(g => Number(g.requireNum) > 1) || groups[0] || {}).groupID
      || goods.groupID || goods.group_id || '';
    const coupons = [];
    try {
      const ui = store?.ui || {};
      const promo = store?.promotion || goods?.coupons || [];
      if (Array.isArray(promo)) {
        for (const c of promo.slice(0, 8)) {
          const txt = c?.desc || c?.title || c?.discountDesc || '';
          if (txt) coupons.push(String(txt));
        }
      }
      if (ui?.priceSection?.priceTag) coupons.push(String(ui.priceSection.priceTag));
    } catch (e) {}
    payload = {
      goodsID: String(goods.goodsID ?? goods.goodsId ?? goods.goods_id ?? ''),
      goodsName: String(goods.goodsName ?? goods.goods_name ?? ''),
      minGroupPrice: goods.minGroupPrice ?? goods.min_group_price ?? '',
      minNormalPrice: goods.minNormalPrice ?? goods.min_normal_price ?? '',
      salesTip: String(goods.sideSalesTip ?? goods.salesTip ?? ''),
      groupID: String(groupId || ''),
      thumbUrl: String(goods.thumbUrl ?? goods.hdThumbUrl ?? goods.topGallery?.[0]?.url ?? ''),
      isOnSale: goods.isOnSale ?? goods.is_onsale ?? (goods.status === 1 ? 1 : 0),
      goodsStatus: goods.status ?? null,
      ambiguousPrice,
      coupons,
      skus,
    };
  }
  return {
    readyState: document.readyState,
    url,
    title,
    loginRedirect,
    risk,
    personalLoggedIn,
    hasGoods: !!payload && (payload.skus.length > 0 || !!payload.goodsName),
    goods: payload,
  };
})()"""

# Runs inside logged-in mobile.yangkeduo.com page context to hydrate real SKU specs & prices
# even when goods.html has ambiguousPrice=1 and /oak/integration/render/sku returns fake sold-out status=5.
H5_HYDRATE_JS_TMPL = r"""(async () => {
  const gid = __GID__;
  const candidateSkuIds = __SKU_IDS__;
  const result = { blocked: false, loginRedirect: false, source: 'none', skus: [], coupons: [], errors: [] };

  const checkTextBlock = (text) => /请完成验证|安全验证|滑动验证|访问频繁|访问过于频繁|人机验证|验证码/.test(String(text || ''));

  const parseRawData = (html) => {
    const m = String(html || '').match(/window\.rawData\s*=\s*(\{[\s\S]*?\});\s*<\/script>/);
    if (!m) return null;
    try { return JSON.parse(m[1]); } catch { return null; }
  };

  // Stage 1: Fast /oak/integration/render/sku attempt (only trust if sku array is non-empty & status != 5)
  try {
    const r = await fetch('/proxy/api/api/oak/integration/render/sku', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ goods_id: Number(gid), page_version: 7 }),
    });
    if (r.ok) {
      const j = await r.json();
      if (checkTextBlock(j?.error_msg)) {
        result.blocked = true;
        return result;
      }
      if (Array.isArray(j?.sku) && j.sku.length > 0 && Number(j?.goods?.status ?? 1) !== 5) {
        result.source = 'oak_sku';
        for (const s of j.sku) {
          const sid = String(s.sku_id ?? s.skuId ?? s.skuID ?? '').trim();
          if (!sid) continue;
          result.skus.push({
            skuID: sid,
            groupPrice: s.group_price != null ? (Number(s.group_price) / 100) : '',
            normalPrice: s.normal_price != null ? (Number(s.normal_price) / 100) : '',
            quantity: s.quantity ?? null,
            isOnsale: s.is_onsale ?? 1,
            thumbUrl: s.thumb_url || '',
            specs: Array.isArray(s.specs) ? s.specs.map(sp => ({
              spec_key: String(sp.spec_key || ''),
              spec_value: String(sp.spec_value || ''),
            })) : [],
          });
        }
        return result;
      }
    }
  } catch (e) {
    result.errors.push('oak_sku:' + String(e));
  }

  // Stage 2: Bulletproof transac_batch_checkout.html batch SKU hydration (chunked <= 25 SKUs/request)
  // Works even when goods.html has ambiguousPrice=1 AND oak_sku returns fake sold-out status=5!
  const uniqueIds = Array.from(new Set(candidateSkuIds.map(x => String(x || '').trim()).filter(x => /^\d+$/.test(x))));
  if (!uniqueIds.length) return result;

  // Read default address once to stabilize checkout render
  let addrQs = '';
  try {
    if (!window.__YD_PDDAUTO_ADDR_CACHE__) {
      const ar = await fetch('/proxy/api/addresses', { credentials: 'include' });
      if (ar.ok) {
        const aj = await ar.json();
        const list = Array.isArray(aj) ? aj : (aj.addresses || aj.list || []);
        const def = list.find(a => String(a.is_default) === '1' || a.is_top === 1) || list[0] || null;
        if (def && def.address_id && def.address_snapshot_id) {
          window.__YD_PDDAUTO_ADDR_CACHE__ = {
            id: String(def.address_id),
            snap: String(def.address_snapshot_id),
          };
        }
      }
    }
    const c = window.__YD_PDDAUTO_ADDR_CACHE__;
    if (c && c.id && c.snap) {
      addrQs = `&address_snapshot_id=${encodeURIComponent(c.snap)}&sel_address_id=${encodeURIComponent(c.id)}`;
    }
  } catch (_) {}

  const bySku = new Map();
  const singleFallbackIds = [];

  for (let offset = 0; offset < uniqueIds.length; offset += 25) {
    const chunk = uniqueIds.slice(offset, offset + 25);
    const goodsList = chunk.map(sid => ({
      goods_id: Number(gid),
      sku_id: Number(sid),
      goods_number: 1,
      like_from: 202,
      extend_map: {},
    }));
    const url = '/transac_batch_checkout.html?goods_list=' + encodeURIComponent(JSON.stringify(goodsList))
      + '&source_channel=4&refer_page_name=likes&refer_page_sn=10034&back_page=transac_batch_checkout' + addrQs;
    try {
      const resp = await fetch(url, { credentials: 'include' });
      if (/\/login\.html/i.test(resp.url)) {
        result.loginRedirect = true;
        return result;
      }
      const html = await resp.text();
      if (/verify|captcha|punish/i.test(resp.url) || (html.length < 30000 && checkTextBlock(html))) {
        result.blocked = true;
        return result;
      }
      const rd = parseRawData(html);
      const cart = rd?.store?.cartInfo || {};
      for (const mall of (cart.available || [])) {
        const disp = mall?.shopPromotion?.displayItems || [];
        if (Array.isArray(disp) && disp.length) {
          const promoText = disp.map(d => String(d.text || '')).join('').trim();
          if (promoText && !result.coupons.includes(promoText)) result.coupons.push(promoText);
        }
        for (const g of (mall.goodsInfo || [])) {
          const sid = String(g.skuId ?? g.sku_id ?? '').trim();
          if (!sid) continue;
          const specs = [];
          if (Array.isArray(g.specs) && g.specs.length) {
            for (const sp of g.specs) {
              specs.push({
                spec_key: String(sp.spec_key || sp.specKey || ''),
                spec_value: String(sp.spec_value || sp.specValue || ''),
              });
            }
          } else if (Array.isArray(g.specifications) && g.specifications.length) {
            for (const line of g.specifications) {
              const s = String(line || '').trim();
              if (!s) continue;
              const m = s.match(/^([^:：]+)[:：]\s*(.+)$/);
              if (m) specs.push({ spec_key: m[1].trim(), spec_value: m[2].trim() });
              else specs.push({ spec_key: '', spec_value: s });
            }
          }
          const cents = Number(g.unitPriceForCent ?? g.goodsAmount ?? 0);
          bySku.set(sid, {
            skuID: sid,
            groupPrice: cents > 0 ? (cents / 100) : (g.unitPrice || ''),
            normalPrice: '',
            quantity: g.limitQuantity ?? null,
            isOnsale: Number(g.saleStatus ?? 1) === 1 ? 1 : 0,
            thumbUrl: g.thumbUrl || '',
            specs,
          });
        }
      }
      for (const u of (cart.useless || [])) {
        const items = Array.isArray(u.goodsInfo) ? u.goodsInfo : [u];
        for (const g of items) {
          const sid = String(g?.skuId ?? g?.sku_id ?? '').trim();
          const reason = String(g?.reason || u?.reason || g?.unableReason || '');
          if (sid && !bySku.has(sid) && !/售罄|下架|缺货|不存在/.test(reason)) {
            singleFallbackIds.push(sid);
          }
        }
      }
    } catch (e) {
      result.errors.push('batch_checkout:' + String(e));
    }
  }

  // Stage 2b: When multi-SKU same-goods batch_checkout returns empty (store per-goods conflict),
  // probe individual on-sale SKUs one-by-one via single-item transac_batch_checkout.html (cap 10).
  const missingIds = uniqueIds.filter(sid => !bySku.has(sid));
  if (missingIds.length > 0 && (bySku.size === 0 || uniqueIds.length <= 8)) {
    for (const sid of missingIds.slice(0, 10)) {
      try {
        const singleList = [{ goods_id: Number(gid), sku_id: Number(sid), goods_number: 1, goods_type: 1 }];
        const url = '/transac_batch_checkout.html?goods_list=' + encodeURIComponent(JSON.stringify(singleList))
          + '&source_channel=4&refer_page_name=likes&refer_page_sn=10034&back_page=transac_batch_checkout' + addrQs;
        const resp = await fetch(url, { credentials: 'include' });
        if (/\/login\.html/i.test(resp.url)) { result.loginRedirect = true; return result; }
        const html = await resp.text();
        if (/verify|captcha|punish/i.test(resp.url) || (html.length < 30000 && checkTextBlock(html))) {
          result.blocked = true;
          return result;
        }
        const rd = parseRawData(html);
        const cart = rd?.store?.cartInfo || {};
        for (const mall of (cart.available || [])) {
          for (const g of (mall.goodsInfo || [])) {
            const gSid = String(g.skuId ?? g.sku_id ?? sid).trim();
            const specs = [];
            if (Array.isArray(g.specs) && g.specs.length) {
              for (const sp of g.specs) specs.push({ spec_key: String(sp.spec_key || sp.specKey || ''), spec_value: String(sp.spec_value || sp.specValue || '') });
            } else if (Array.isArray(g.specifications) && g.specifications.length) {
              for (const line of g.specifications) {
                const s = String(line || '').trim();
                if (!s) continue;
                const m = s.match(/^([^:：]+)[:：]\s*(.+)$/);
                if (m) specs.push({ spec_key: m[1].trim(), spec_value: m[2].trim() });
                else specs.push({ spec_key: '', spec_value: s });
              }
            }
            const cents = Number(g.unitPriceForCent ?? g.goodsAmount ?? 0);
            bySku.set(gSid, {
              skuID: gSid,
              groupPrice: cents > 0 ? (cents / 100) : (g.unitPrice || ''),
              normalPrice: '',
              quantity: g.limitQuantity ?? null,
              isOnsale: Number(g.saleStatus ?? 1) === 1 ? 1 : 0,
              thumbUrl: g.thumbUrl || '',
              specs,
            });
          }
        }
        await new Promise(r => setTimeout(r, 350));
      } catch (e) {
        result.errors.push('single_batch_checkout:' + String(e));
      }
    }
  }

  // Stage 3: Single-SKU order_checkout.html fallback for items excluded from merge-pay (cap 6 to stay polite)
  for (const sid of singleFallbackIds.slice(0, 6)) {
    try {
      const url = `/order_checkout.html?goods_id=${encodeURIComponent(gid)}&sku_id=${encodeURIComponent(sid)}&goods_number=1&page_from=102${addrQs}`;
      const resp = await fetch(url, { credentials: 'include' });
      const html = await resp.text();
      const rd = parseRawData(html);
      const st = rd?.store || {};
      const skuInfo = st.skuInfo || st.goodsInfo || {};
      const rawSpecs = Array.isArray(skuInfo.specs) ? skuInfo.specs : [];
      const specs = rawSpecs.map(sp => ({
        spec_key: String(sp.spec_key || sp.specKey || ''),
        spec_value: String(sp.spec_value || sp.specValue || ''),
      })).filter(sp => sp.spec_value);
      const cents = Number(st.orderAmount ?? st.payAmount ?? st.totalAmount ?? 0);
      if (specs.length || cents > 0) {
        bySku.set(sid, {
          skuID: sid,
          groupPrice: cents > 0 ? (cents / 100) : '',
          normalPrice: '',
          quantity: skuInfo.limitQuantity ?? null,
          isOnsale: 1,
          thumbUrl: skuInfo.thumbUrl || '',
          specs,
        });
      }
    } catch (e) {
      result.errors.push('single_checkout:' + String(e));
    }
  }

  if (bySku.size > 0) {
    result.source = 'batch_checkout';
    result.skus = Array.from(bySku.values());
  }
  return result;
})()"""


def build_pdd_checkout_url(goods_id: str, sku_id: str, goods_number: int = 1) -> str:
    """Build canonical, no-group_id PDD direct checkout URL."""
    gid = str(goods_id or "").strip()
    sid = str(sku_id or "").strip()
    qty = max(1, int(goods_number or 1))
    if not (gid.isdigit() and sid.isdigit()):
        return ""
    return f"https://mobile.yangkeduo.com/order_checkout.html?goods_id={gid}&sku_id={sid}&goods_number={qty}"


def _norm_price(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return round(float(val), 2)
    s = str(val).strip().lstrip("¥￥").strip()
    m = re.search(r"\d+(?:\.\d+)?", s)
    if not m:
        return None
    return round(float(m.group(0)), 2)


def _norm_spec_token(text: str) -> str:
    s = str(text or "").strip().lower()
    # Full-width to half-width ASCII
    out = []
    for ch in s:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    s = "".join(out)
    s = re.sub(r"[\s\-_/|｜;；,，、:：()（）\[\]【】*×]+", "", s)
    return s


def _split_spec_parts(text: str) -> List[str]:
    parts = [p.strip() for p in re.split(r"[;；|｜\n]+", str(text or "")) if p.strip()]
    return parts if parts else ([str(text or "").strip()] if str(text or "").strip() else [])


def match_spec_to_sku(target_spec: str, skus: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Match a verbatim or multi-part target spec string against hydrated PDD SKUs.
    Returns (matched_sku_or_None, match_kind)."""
    valid_skus = [s for s in (skus or []) if str(s.get("sku_id") or "").isdigit()]
    if not valid_skus:
        return None, "no_skus"
    target = str(target_spec or "").strip()
    if not target:
        if len(valid_skus) == 1:
            return valid_skus[0], "single_sku_default"
        return None, "empty_target_spec"

    # 1. Exact verbatim match
    for s in valid_skus:
        if str(s.get("spec") or "").strip() == target:
            return s, "exact"

    # 2. Exact order-independent part match
    target_parts = [_norm_spec_token(p) for p in _split_spec_parts(target) if _norm_spec_token(p)]
    target_norm = _norm_spec_token(target)
    target_set = set(target_parts)

    exact_norm_hits = []
    set_hits = []
    for s in valid_skus:
        spec_str = str(s.get("spec") or "").strip()
        s_parts = [_norm_spec_token(p) for p in _split_spec_parts(spec_str) if _norm_spec_token(p)]
        if _norm_spec_token(spec_str) == target_norm:
            exact_norm_hits.append(s)
        elif target_set and set(s_parts) == target_set:
            set_hits.append(s)
    if len(exact_norm_hits) == 1:
        return exact_norm_hits[0], "normalized_exact"
    if len(set_hits) == 1:
        return set_hits[0], "parts_exact"

    # 3. Subset / substring match across all target parts (handles single-layer vs multi-layer phrasing)
    scored: List[Tuple[int, int, Dict[str, Any]]] = []
    for s in valid_skus:
        spec_str = str(s.get("spec") or "").strip()
        s_norm = _norm_spec_token(spec_str)
        if not s_norm:
            continue
        if target_parts and all(tp in s_norm for tp in target_parts):
            # Prefer shortest extra length (tightest match)
            extra = abs(len(s_norm) - sum(len(tp) for tp in target_parts))
            scored.append((1000 - min(extra, 900), -len(s_norm), s))
        elif s_norm in target_norm and len(s_norm) >= 2:
            extra = abs(len(target_norm) - len(s_norm))
            scored.append((800 - min(extra, 700), -len(s_norm), s))
    if scored:
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        if len(scored) == 1 or scored[0][0] > scored[1][0]:
            return scored[0][2], "fuzzy_unique"
        return None, "ambiguous"

    return None, "no_match"


def parse_pdd_raw_data(raw_goods: Dict[str, Any], goods_id: str) -> Dict[str, Any]:
    """Normalize raw `window.rawData.store.initDataObj.goods` (or hydrated) payload into clean verbatim SKUs."""
    gid = str(raw_goods.get("goodsID") or goods_id).strip()
    group_id = str(raw_goods.get("groupID") or "").strip()
    parsed_skus: List[Dict[str, Any]] = []
    for s in raw_goods.get("skus") or []:
        sku_id = str(s.get("skuID") or s.get("sku_id") or "").strip()
        specs_raw = [
            {
                "key": str(sp.get("spec_key") or sp.get("key") or ""),
                "value": str(sp.get("spec_value") or sp.get("value") or ""),
            }
            for sp in (s.get("specs") or [])
        ]
        # Strict verbatim `; ` join across multi-layer specs (zero manual notes)
        spec_values = [sp["value"] for sp in specs_raw if sp["value"] != ""]
        spec_verbatim = "; ".join(spec_values)
        gp = _norm_price(s.get("groupPrice"))
        np_ = _norm_price(s.get("normalPrice"))
        if gp is None:
            gp = _norm_price(s.get("price"))
        qty = s.get("quantity")
        try:
            qty_int = int(qty) if qty is not None else None
        except (ValueError, TypeError):
            qty_int = None
        is_onsale = s.get("isOnsale", s.get("is_onsale", 1))
        checkout_url = build_pdd_checkout_url(gid, sku_id, 1) if (sku_id and gid) else ""
        parsed_skus.append({
            "sku_id": sku_id,
            "spec": spec_verbatim,
            "specs_raw": specs_raw,
            "group_price": gp,
            "normal_price": np_,
            "stock": qty_int,
            "is_onsale": int(is_onsale) if str(is_onsale).isdigit() else 1,
            "thumb": str(s.get("thumbUrl") or ""),
            "checkout_url": checkout_url,
        })

    sale_prices = [s["group_price"] for s in parsed_skus if s.get("group_price") and s["group_price"] > 0]
    min_gp = _norm_price(raw_goods.get("minGroupPrice"))
    if (min_gp is None or min_gp <= 0) and sale_prices:
        min_gp = min(sale_prices)

    return {
        "gid": gid,
        "url": f"https://mobile.yangkeduo.com/goods.html?goods_id={gid}",
        "goods_name": str(raw_goods.get("goodsName") or ""),
        "min_group_price": min_gp,
        "min_normal_price": _norm_price(raw_goods.get("minNormalPrice")),
        "sales_tip": str(raw_goods.get("salesTip") or ""),
        "group_id": group_id,
        "thumb": str(raw_goods.get("thumbUrl") or ""),
        "is_on_sale": raw_goods.get("isOnSale", 1),
        "ambiguous_price": bool(raw_goods.get("ambiguousPrice")),
        "hydrated_from": str(raw_goods.get("hydratedFrom") or "goods_raw_data"),
        "coupons": list(raw_goods.get("coupons") or []),
        "skus": parsed_skus,
    }


def _needs_sku_hydration(raw_goods: Dict[str, Any]) -> bool:
    if bool(raw_goods.get("ambiguousPrice")):
        return True
    skus = raw_goods.get("skus") or []
    if not skus:
        return False
    for s in skus:
        if not (s.get("specs") or []):
            return True
        gp = _norm_price(s.get("groupPrice"))
        if gp is None or gp <= 0:
            return True
    return False


def _hydrate_raw_goods_in_tab(tab_sess: CDPSession, raw_goods: Dict[str, Any], gid: str) -> Tuple[Dict[str, Any], bool, bool]:
    """Hydrate degraded goods.html rawData in-place via oak_sku -> transac_batch_checkout -> order_checkout.
    Returns (updated_raw_goods, blocked, login_redirect)."""
    skus = raw_goods.get("skus") or []
    onsale_ids = [
        str(s.get("skuID") or "").strip()
        for s in skus
        if str(s.get("skuID") or "").strip().isdigit() and int(s.get("isOnsale", 1) or 0) == 1
    ]
    all_ids = [str(s.get("skuID") or "").strip() for s in skus if str(s.get("skuID") or "").strip().isdigit()]
    candidate_ids = onsale_ids or all_ids
    if not candidate_ids:
        return raw_goods, False, False

    expr = (
        H5_HYDRATE_JS_TMPL
        .replace("__GID__", json.dumps(str(gid)))
        .replace("__SKU_IDS__", json.dumps(candidate_ids))
    )
    try:
        hyd = tab_sess.js(expr, timeout=18.0)
    except Exception:
        return raw_goods, False, False
    if not isinstance(hyd, dict):
        return raw_goods, False, False
    if hyd.get("blocked"):
        return raw_goods, True, False
    if hyd.get("loginRedirect"):
        return raw_goods, False, True

    hyd_skus = hyd.get("skus") or []
    if not hyd_skus:
        return raw_goods, False, False

    by_id = {str(s.get("skuID") or "").strip(): s for s in hyd_skus if str(s.get("skuID") or "").strip()}
    merged_skus: List[Dict[str, Any]] = []
    seen = set()
    for orig in skus:
        sid = str(orig.get("skuID") or "").strip()
        if sid in by_id:
            h = by_id[sid]
            merged = dict(orig)
            if h.get("specs"):
                merged["specs"] = h["specs"]
            if h.get("groupPrice") not in (None, "", 0, "0"):
                merged["groupPrice"] = h["groupPrice"]
            if h.get("normalPrice") not in (None, "", 0, "0"):
                merged["normalPrice"] = h["normalPrice"]
            if h.get("quantity") is not None:
                merged["quantity"] = h["quantity"]
            if h.get("thumbUrl"):
                merged["thumbUrl"] = h["thumbUrl"]
            merged["isOnsale"] = h.get("isOnsale", orig.get("isOnsale", 1))
            merged_skus.append(merged)
            seen.add(sid)
        else:
            merged_skus.append(orig)
    for sid, h in by_id.items():
        if sid not in seen:
            merged_skus.append(h)

    updated = dict(raw_goods)
    updated["skus"] = merged_skus
    updated["hydratedFrom"] = str(hyd.get("source") or "batch_checkout")
    coupons = list(updated.get("coupons") or [])
    for c in hyd.get("coupons") or []:
        if c and c not in coupons:
            coupons.append(c)
    updated["coupons"] = coupons
    return updated, False, False


def _open_temp_background_tab(port: Optional[int] = None) -> Tuple[CDPSession, CDPSession, str]:
    base = discover_cdp_base(port)
    ver = _http_json(base, "/json/version")
    browser_sess = CDPSession(ver["webSocketDebuggerUrl"])
    browser_sess.call("Browser.setDownloadBehavior", {"behavior": "default"})
    created = browser_sess.call("Target.createTarget", {"url": "about:blank", "background": True})
    tid = created["targetId"]
    target = None
    for _ in range(20):
        time.sleep(0.15)
        pages = _http_json(base, "/json/list")
        target = next((pg for pg in pages if pg.get("id") == tid and pg.get("webSocketDebuggerUrl")), None)
        if target is not None:
            break
    if target is None:
        try:
            browser_sess.call("Target.closeTarget", {"targetId": tid})
        except Exception:
            pass
        browser_sess.close()
        raise RuntimeError(f"Failed to create temporary background tab on {base}")
    return browser_sess, CDPSession(target["webSocketDebuggerUrl"]), tid


def _close_temp_background_tab(browser_sess: CDPSession, tab_sess: CDPSession, tid: str) -> None:
    try:
        tab_sess.close()
    except Exception:
        pass
    try:
        browser_sess.call("Target.closeTarget", {"targetId": tid})
    except Exception:
        pass
    try:
        browser_sess.close()
    except Exception:
        pass


def _navigate_and_poll(tab_sess: CDPSession, url: str, timeout_s: float = 5.0) -> Dict[str, Any]:
    tab_sess.call("Page.navigate", {"url": url})
    deadline = time.monotonic() + timeout_s
    last: Dict[str, Any] = {}
    time.sleep(0.45)
    while time.monotonic() < deadline:
        try:
            state = tab_sess.js(H5_STATE_JS, timeout=5.0)
        except Exception:
            time.sleep(0.25)
            continue
        if isinstance(state, dict):
            last = state
            if state.get("risk") or state.get("loginRedirect") or state.get("hasGoods") or state.get("personalLoggedIn"):
                return state
        time.sleep(0.25)
    return last


def probe_pdd_h5_login(port: Optional[int] = None, sample_gid: Optional[str] = None) -> Dict[str, Any]:
    """Fast (~1-2s) silent background probe to verify whether Chrome CDP has a logged-in PDD H5 session."""
    t0 = time.perf_counter()
    url = (
        f"https://mobile.yangkeduo.com/goods.html?goods_id={sample_gid}"
        if sample_gid
        else "https://mobile.yangkeduo.com/personal.html"
    )
    browser_sess, tab_sess, tid = _open_temp_background_tab(port)
    try:
        state = _navigate_and_poll(tab_sess, url, timeout_s=4.5)
        elapsed_ms = round((time.perf_counter() - t0) * 1000)
        if state.get("risk"):
            return {
                "logged_in": False,
                "blocked": True,
                "reason": "risk_or_captcha",
                "url": state.get("url", ""),
                "elapsed_ms": elapsed_ms,
            }
        if state.get("loginRedirect"):
            return {
                "logged_in": False,
                "blocked": False,
                "reason": "login_redirect",
                "url": state.get("url", ""),
                "elapsed_ms": elapsed_ms,
            }
        if state.get("hasGoods") or state.get("personalLoggedIn"):
            return {
                "logged_in": True,
                "blocked": False,
                "reason": "ok",
                "url": state.get("url", ""),
                "elapsed_ms": elapsed_ms,
            }
        return {
            "logged_in": False,
            "blocked": False,
            "reason": "no_session_or_timeout",
            "url": state.get("url", ""),
            "elapsed_ms": elapsed_ms,
        }
    finally:
        _close_temp_background_tab(browser_sess, tab_sess, tid)


def fetch_pdd_h5_goods(
    gids: Iterable[str],
    port: Optional[int] = None,
    delay_min: float = 1.5,
    delay_max: float = 2.6,
) -> Dict[str, Any]:
    """Fetch full verbatim SKUs & canonical checkout URLs for a batch of goods_ids via silent background H5 CDP.
    Automatically defeats ambiguousPrice=1 and oak_sku fake sold-out via single-request batch checkout hydration.
    Immediately aborts on any risk/captcha or logged-out redirect."""
    gid_list = [str(g).strip() for g in gids if str(g).strip()]
    if not gid_list:
        return {"logged_in": True, "blocked": False, "items": {}, "errors": {}}

    browser_sess, tab_sess, tid = _open_temp_background_tab(port)
    items: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    try:
        for idx, gid in enumerate(gid_list):
            url = f"https://mobile.yangkeduo.com/goods.html?goods_id={gid}"
            state = _navigate_and_poll(tab_sess, url, timeout_s=5.5)
            if state.get("risk"):
                return {
                    "logged_in": idx > 0,
                    "blocked": True,
                    "reason": "risk_or_captcha",
                    "items": items,
                    "errors": errors,
                }
            if state.get("loginRedirect"):
                return {
                    "logged_in": False,
                    "blocked": False,
                    "reason": "login_redirect",
                    "items": items,
                    "errors": errors,
                }
            if state.get("hasGoods") and isinstance(state.get("goods"), dict):
                raw_goods = state["goods"]
                if _needs_sku_hydration(raw_goods):
                    raw_goods, blocked, login_redir = _hydrate_raw_goods_in_tab(tab_sess, raw_goods, gid)
                    if blocked:
                        return {
                            "logged_in": True,
                            "blocked": True,
                            "reason": "risk_or_captcha_during_hydrate",
                            "items": items,
                            "errors": errors,
                        }
                    if login_redir:
                        return {
                            "logged_in": False,
                            "blocked": False,
                            "reason": "login_redirect",
                            "items": items,
                            "errors": errors,
                        }
                items[gid] = parse_pdd_raw_data(raw_goods, gid)
            else:
                errors[gid] = "no_raw_data"
            if idx + 1 < len(gid_list):
                time.sleep(random.uniform(delay_min, delay_max))
        return {"logged_in": True, "blocked": False, "reason": "ok", "items": items, "errors": errors}
    finally:
        _close_temp_background_tab(browser_sess, tab_sess, tid)


def resolve_pdd_checkout_links(
    jobs: List[Dict[str, Any]],
    port: Optional[int] = None,
    cached_goods: Optional[Dict[str, Dict[str, Any]]] = None,
    delay_min: float = 1.5,
    delay_max: float = 2.6,
) -> Dict[str, Any]:
    """Resolve verified `order_checkout.html?goods_id=...&sku_id=...&goods_number=1` URLs for a list of
    `{row, gid, spec}` jobs using cached or freshly hydrated H5 SKU tables."""
    goods_map: Dict[str, Dict[str, Any]] = dict(cached_goods or {})
    missing_gids: List[str] = []
    for job in jobs:
        gid = str(job.get("gid") or "").strip()
        if not gid:
            src = str(job.get("source") or "")
            m = re.search(r"[?&]goods_id=(\d{6,22})", src)
            gid = m.group(1) if m else ""
        if gid and gid not in goods_map and gid not in missing_gids:
            missing_gids.append(gid)

    fetch_meta = {"logged_in": True, "blocked": False, "reason": "cached", "errors": {}}
    if missing_gids:
        fetched = fetch_pdd_h5_goods(missing_gids, port=port, delay_min=delay_min, delay_max=delay_max)
        fetch_meta = {
            "logged_in": fetched.get("logged_in", False),
            "blocked": fetched.get("blocked", False),
            "reason": fetched.get("reason", ""),
            "errors": fetched.get("errors") or {},
        }
        goods_map.update(fetched.get("items") or {})
        if fetch_meta["blocked"] or not fetch_meta["logged_in"]:
            return {**fetch_meta, "resolved": [], "unresolved": jobs, "goods": goods_map}

    resolved: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    for job in jobs:
        gid = str(job.get("gid") or "").strip()
        if not gid:
            m = re.search(r"[?&]goods_id=(\d{6,22})", str(job.get("source") or ""))
            gid = m.group(1) if m else ""
        spec = str(job.get("spec") or "").strip()
        gdata = goods_map.get(gid)
        if not gdata:
            unresolved.append({**job, "gid": gid, "reason": fetch_meta["errors"].get(gid, "goods_not_fetched")})
            continue
        matched, match_kind = match_spec_to_sku(spec, gdata.get("skus") or [])
        if matched and matched.get("checkout_url"):
            resolved.append({
                "row": job.get("row"),
                "gid": gid,
                "requested_spec": spec,
                "matched_spec": matched.get("spec") or "",
                "sku_id": matched["sku_id"],
                "group_price": matched.get("group_price"),
                "stock": matched.get("stock"),
                "match_kind": match_kind,
                "checkout_url": matched["checkout_url"],
                "hydrated_from": gdata.get("hydrated_from"),
            })
        else:
            unresolved.append({
                "row": job.get("row"),
                "gid": gid,
                "requested_spec": spec,
                "reason": match_kind,
                "available_specs": [
                    {"sku_id": s.get("sku_id"), "spec": s.get("spec"), "price": s.get("group_price")}
                    for s in (gdata.get("skus") or [])[:12]
                ],
            })
    return {**fetch_meta, "resolved": resolved, "unresolved": unresolved, "goods": goods_map}
