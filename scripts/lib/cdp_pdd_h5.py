#!/usr/bin/env python3
"""
Pinduoduo H5 100% Silent Background Chrome CDP Probe, Anti-Degrade SKU Hydrator & Checkout URL Resolver (pddauto v4.1)
- Uses an isolated temporary background tab (`Target.createTarget(..., background=True)`)
  and closes it in `finally`: NEVER steals focus/mouse and NEVER touches existing business tabs.
- Fast 1-second login probe (`probe_pdd_h5_login`): detects `login.html` redirect immediately so
  batch runs NEVER waste minutes probing dozens of URLs when H5 session is logged out.
- Anti-Risk Phone-First & Likes-Primary Checkout Resolution Order (v4.1):
    * Product discovery, visual screening & SKU price inspection MUST happen on the native Android phone App.
      NEVER batch-probe raw search candidates via web `goods.html` (which triggers PDD H5 rate limits).
    * Primary Path (Default — ZERO `goods.html` hits!): Android phone 1-click bottom-left `收藏`
      (NEVER touches Buy/Pay) -> Chrome 9222 `https://mobile.yangkeduo.com/likes.html` reads full
      `window.rawData.baseStore.goodsSet[gid].skuIdList` -> hydrates all verbatim specs & real prices right
      inside the `likes.html` tab via `transac_batch_checkout.html` -> `finally` removes ONLY temporary
      favorites added by this run (pre-existing user favorites are 100% preserved).
    * Explicit Opt-In Fallback ONLY (`allow_goods_fallback=True` or `prefer_likes_primary=False`):
      `goods.html` `window.rawData` -> `transac_batch_checkout.html`, strictly guarded by a
      2-consecutive-`no_raw_data` circuit breaker (`max_consecutive_no_raw=2`) so it NEVER hammers
      `goods.html` when H5 soft-masking is active.
- Detects `likes.html` H5 rate-limiting ('网络繁忙，请稍后再试' / '系统繁忙，请稍后重试') directly as
  `blocked=True, reason='h5_network_busy_rate_limited'` instead of misreporting account mismatch.
- Builds canonical, verified, NO-`group_id` PDD checkout URLs:
    `https://mobile.yangkeduo.com/order_checkout.html?goods_id={gid}&sku_id={sid}&goods_number=1`
- STRICT ANTI-CAPTCHA / NO-BYPASS:
  Immediately aborts and returns `blocked=True` on any verification/risk/captcha/rate-limit prompt.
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

# Primary checkout-synthesis reader (v4.1): reads `https://mobile.yangkeduo.com/likes.html`
# `window.rawData.baseStore.goodsSet` with ZERO `goods.html` hits, and distinguishes real H5
# rate-limiting ('网络繁忙，请稍后再试' / '系统繁忙') from phone-vs-H5 account mismatch.
H5_LIKES_STATE_JS = r"""(() => {
  const url = location.href || '';
  const body = (document.body && document.body.innerText ? document.body.innerText : '').slice(0, 1500);
  const loginRedirect = /\/login\.html|\/login\b|account_login/i.test(url)
    || /登录拼多多|验证码登录|微信一键登录|请先登录/.test(body);
  const risk = /请完成验证|安全验证|滑动验证|访问频繁|访问过于频繁|操作频繁|异常访问|人机验证/.test(body)
    || /verify|captcha|punish/i.test(url);
  const networkBusy = /网络繁忙|系统繁忙|请稍后再试|请稍后重试|当前访问人数过多|服务繁忙/.test(body);

  let loaded = false;
  let hasMore = false;
  let goodsListLen = null;
  let showErrorPage = false;
  let hasError = false;
  const goodsSet = {};
  try {
    const rd = window.rawData || window.__INITIAL_STATE__ || null;
    const bs = (rd && (rd.baseStore || (rd.store && rd.store.baseStore))) || null;
    if (bs && typeof bs === 'object') {
      loaded = true;
      hasMore = !!bs.hasMore;
      goodsListLen = Array.isArray(bs.goodsList) ? bs.goodsList.length : null;
      showErrorPage = !!bs.showErrorPage;
      hasError = !!bs.hasError;
      if (bs.goodsSet && typeof bs.goodsSet === 'object') {
        for (const [k, v] of Object.entries(bs.goodsSet)) {
          if (!v || typeof v !== 'object') continue;
          const gid = String(v.goodsId ?? v.goodsID ?? v.goods_id ?? k).trim();
          if (!gid) continue;
          const skuIdList = Array.isArray(v.skuIdList)
            ? v.skuIdList.map(x => String(x || '').trim()).filter(x => /^\d+$/.test(x))
            : [];
          const mergePayList = Array.isArray(v.mergePayList) ? v.mergePayList.map(m => ({
            skuId: String(m.skuId ?? m.sku_id ?? m.skuID ?? '').trim(),
            skuPrice: m.skuPrice ?? m.sku_price ?? null,
            skuQuantity: m.skuQuantity ?? m.sku_quantity ?? null,
            skuOnSale: m.skuOnSale ?? m.sku_on_sale ?? 1,
            skuThumbUrl: String(m.skuThumbUrl ?? m.sku_thumb_url ?? ''),
            spec: Array.isArray(m.spec) ? m.spec.map(sp => ({
              key: String(sp.key ?? sp.spec_key ?? ''),
              value: String(sp.value ?? sp.spec_value ?? ''),
            })) : [],
          })) : [];
          goodsSet[gid] = {
            goodsId: gid,
            goodsName: String(v.goodsName ?? v.shortName ?? ''),
            price: v.price ?? null,
            isOnSale: v.isOnSale ?? true,
            hdUrl: String(v.hdUrl ?? v.thumbUrl ?? ''),
            groupId: String(v.groupId ?? v.groupID ?? ''),
            isSingleSku: !!v.isSingleSku,
            skuIdList,
            mergePayList,
          };
        }
      }
    }
  } catch (e) {}

  // When PDD H5 rate-limits likes.html, DOM shows '网络繁忙，请稍后再试' + '暂无收藏的商品' with
  // goodsListLen === 0 (while localStorage may still hold a stale entry in goodsSet).
  const rateLimited = Boolean(
    networkBusy && (goodsListLen === 0 || showErrorPage || hasError || /暂无收藏的商品/.test(body) || !loaded)
  );

  return {
    readyState: document.readyState,
    url,
    loginRedirect,
    risk,
    networkBusy,
    rateLimited,
    loaded,
    hasMore,
    goodsListLen,
    goodsSet: rateLimited ? {} : goodsSet,
  };
})()"""

# Runs inside logged-in mobile.yangkeduo.com page context to hydrate real SKU specs & prices
# even when goods.html has ambiguousPrice=1 and /oak/integration/render/sku returns fake sold-out status=5.
H5_HYDRATE_JS_TMPL = r"""(async () => {
  const gid = __GID__;
  const candidateSkuIds = __SKU_IDS__;
  const result = { blocked: false, loginRedirect: false, source: 'none', skus: [], coupons: [], errors: [] };

  const checkTextBlock = (text) => /请完成验证|安全验证|滑动验证|访问频繁|访问过于频繁|人机验证|验证码|当前访问人数较多|排队中|网络繁忙|系统繁忙|请稍后再试/.test(String(text || ''));
  const visibleTextOf = (html) => String(html || '')
    .replace(/<script[\s\S]*?<\/script>/gi, ' ')
    .replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 1200);
  const isBlockedCheckout = (respUrl, html, rd) => {
    if (/verify|captcha|punish/i.test(String(respUrl || ''))) return true;
    if (rd && rd.store && rd.store.renderError === true) return true;
    const vis = visibleTextOf(html);
    if (checkTextBlock(vis)) return true;
    return false;
  };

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
      const rd = parseRawData(html);
      if (isBlockedCheckout(resp.url, html, rd)) {
        result.blocked = true;
        result.errors.push('batch_checkout:rate_limited_or_blocked');
        return result;
      }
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
        const rd = parseRawData(html);
        if (isBlockedCheckout(resp.url, html, rd)) {
          result.blocked = true;
          result.errors.push('single_batch_checkout:rate_limited_or_blocked');
          return result;
        }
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
      if (/\/login\.html/i.test(resp.url)) { result.loginRedirect = true; return result; }
      const html = await resp.text();
      const rd = parseRawData(html);
      if (isBlockedCheckout(resp.url, html, rd)) {
        result.blocked = true;
        result.errors.push('single_checkout:rate_limited_or_blocked');
        return result;
      }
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
    hyd_timeout = min(45.0, max(18.0, 12.0 + 6.0 * ((len(candidate_ids) + 24) // 25)))
    try:
        hyd = tab_sess.js(expr, timeout=hyd_timeout)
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
    # NOTE: Do NOT call Browser.setDownloadBehavior here (Chromium Issue 324282051 breaks clicking downloads).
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


def _navigate_likes_and_poll(
    tab_sess: CDPSession,
    timeout_s: float = 6.5,
    reset_first: bool = False,
) -> Dict[str, Any]:
    """Navigate to `mobile.yangkeduo.com/likes.html` and wait for `window.rawData.baseStore`.
    When `reset_first=True`, clears the page first so a repeat load NEVER reads stale `window.rawData`."""
    if reset_first:
        try:
            tab_sess.call("Page.navigate", {"url": "about:blank"})
            time.sleep(0.2)
        except Exception:
            pass
    tab_sess.call("Page.navigate", {"url": "https://mobile.yangkeduo.com/likes.html"})
    deadline = time.monotonic() + timeout_s
    last: Dict[str, Any] = {}
    time.sleep(0.55)
    while time.monotonic() < deadline:
        try:
            state = tab_sess.js(H5_LIKES_STATE_JS, timeout=5.0)
        except Exception:
            time.sleep(0.25)
            continue
        if isinstance(state, dict):
            last = state
            if state.get("risk") or state.get("rateLimited") or state.get("loginRedirect") or state.get("loaded"):
                return state
        time.sleep(0.25)
    return last


def _has_usable_hydrated_skus(gdata: Optional[Dict[str, Any]]) -> bool:
    """Return True iff `gdata` contains at least one valid canonical checkout URL with usable spec/price."""
    if not isinstance(gdata, dict):
        return False
    skus = [
        s
        for s in (gdata.get("skus") or [])
        if str(s.get("sku_id") or "").isdigit() and str(s.get("checkout_url") or "").startswith("https://")
    ]
    if not skus:
        return False
    if len(skus) == 1:
        s0 = skus[0]
        return bool(
            str(s0.get("spec") or "").strip()
            or (s0.get("group_price") is not None and float(s0["group_price"]) > 0)
            or not gdata.get("ambiguous_price")
        )
    return any(str(s.get("spec") or "").strip() for s in skus)


def _build_raw_goods_from_likes_entry(gid: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    """Build a standard `raw_goods` payload from a `likes.html` `goodsSet[gid]` entry so it can be
    fed directly into `_hydrate_raw_goods_in_tab()` inside the `likes.html` tab without touching `goods.html`."""
    gid_s = str(entry.get("goodsId") or gid).strip()
    merge_by_sid: Dict[str, Dict[str, Any]] = {}
    ordered_sids: List[str] = []

    for sid_raw in entry.get("skuIdList") or []:
        sid = str(sid_raw or "").strip()
        if sid.isdigit() and sid not in ordered_sids:
            ordered_sids.append(sid)

    for m in entry.get("mergePayList") or []:
        if not isinstance(m, dict):
            continue
        sid = str(m.get("skuId") or m.get("sku_id") or "").strip()
        if sid.isdigit():
            merge_by_sid[sid] = m
            if sid not in ordered_sids:
                ordered_sids.append(sid)

    skus: List[Dict[str, Any]] = []
    needs_hyd = False
    for sid in ordered_sids:
        m = merge_by_sid.get(sid)
        specs: List[Dict[str, str]] = []
        gp: Any = ""
        qty: Any = None
        is_onsale = 1
        thumb = ""
        if m:
            for sp in m.get("spec") or []:
                val = str(sp.get("value") or sp.get("spec_value") or "").strip()
                if val:
                    specs.append({
                        "spec_key": str(sp.get("key") or sp.get("spec_key") or "").strip(),
                        "spec_value": val,
                    })
            raw_price = m.get("skuPrice")
            if isinstance(raw_price, (int, float)) and raw_price > 0:
                gp = round(float(raw_price) / 100.0, 2)
            qty = m.get("skuQuantity")
            is_onsale = 1 if int(m.get("skuOnSale", 1) or 0) == 1 else 0
            thumb = str(m.get("skuThumbUrl") or "")
        if not specs or gp in ("", None, 0):
            needs_hyd = True
        skus.append({
            "skuID": sid,
            "groupPrice": gp,
            "normalPrice": "",
            "quantity": qty,
            "isOnsale": is_onsale,
            "thumbUrl": thumb,
            "specs": specs,
        })

    raw_entry_price = entry.get("price")
    min_gp: Any = ""
    if isinstance(raw_entry_price, (int, float)) and raw_entry_price > 0:
        min_gp = round(float(raw_entry_price) / 100.0, 2)

    return {
        "goodsID": gid_s,
        "goodsName": str(entry.get("goodsName") or ""),
        "minGroupPrice": min_gp,
        "minNormalPrice": "",
        "salesTip": "",
        "groupID": str(entry.get("groupId") or ""),
        "thumbUrl": str(entry.get("hdUrl") or ""),
        "isOnSale": 1 if entry.get("isOnSale", True) else 0,
        "ambiguousPrice": needs_hyd or not skus,
        "hydratedFrom": "likes_merge_pay",
        "coupons": [],
        "skus": skus,
    }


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
    max_consecutive_no_raw: int = 2,
) -> Dict[str, Any]:
    """Fetch full verbatim SKUs & canonical checkout URLs for a batch of goods_ids via silent background H5 CDP.
    Automatically defeats ambiguousPrice=1 and oak_sku fake sold-out via single-request batch checkout hydration.
    Immediately aborts on any risk/captcha, logged-out redirect, or >= max_consecutive_no_raw consecutive
    `no_raw_data` soft-masks (circuit breaker to prevent escalating H5 rate limits into account-wide network-busy)."""
    gid_list = [str(g).strip() for g in gids if str(g).strip()]
    if not gid_list:
        return {"logged_in": True, "blocked": False, "items": {}, "errors": {}}

    browser_sess, tab_sess, tid = _open_temp_background_tab(port)
    items: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    consecutive_no_raw = 0
    breaker_limit = max(1, int(max_consecutive_no_raw or 2))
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
                consecutive_no_raw = 0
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
                consecutive_no_raw += 1
                if consecutive_no_raw >= breaker_limit:
                    for rem in gid_list[idx + 1 :]:
                        errors[rem] = "aborted_after_consecutive_no_raw_data"
                    return {
                        "logged_in": True,
                        "blocked": False,
                        "reason": "goods_h5_circuit_breaker",
                        "circuit_breaker_tripped": True,
                        "items": items,
                        "errors": errors,
                    }
            if idx + 1 < len(gid_list):
                time.sleep(random.uniform(delay_min, delay_max))
        return {"logged_in": True, "blocked": False, "reason": "ok", "items": items, "errors": errors}
    finally:
        _close_temp_background_tab(browser_sess, tab_sess, tid)


def fetch_pdd_h5_goods_via_likes(
    gids: Iterable[str],
    port: Optional[int] = None,
    device: Optional[str] = None,
    phone_factory: Optional[Any] = None,
    chunk_size: int = 6,
    delay_min: float = 1.2,
    delay_max: float = 2.0,
) -> Dict[str, Any]:
    """Primary Likes-Page Extractor (v4.1): extract full SKU specs, prices & canonical checkout URLs via
    `likes.html` with ZERO `goods.html` hits (avoids high-risk web `goods.html` frequency soft-masking).

    Workflow:
      1. Open one isolated silent background tab on `https://mobile.yangkeduo.com/likes.html`.
      2. Snapshot pre-existing favorites: immediately hydrate any requested `gid` already present
         (NEVER modifies or deletes pre-existing user favorites). Immediately halt with
         `blocked=True, reason="h5_network_busy_rate_limited"` if `likes.html` shows '网络繁忙/系统繁忙'.
      3. For remaining `gid`s, process in chunks of `chunk_size` (<= 8 so every chunk fits on page 1):
         - Android phone 1-click taps bottom-left `收藏` (NEVER touches Buy/Pay).
         - Reload `likes.html` -> read full `window.rawData.baseStore.goodsSet[gid].skuIdList`.
         - Detect `h5_network_busy_rate_limited` OR phone/H5 account mismatch cleanly.
         - Hydrate all SKUs directly inside the `likes.html` tab via `_hydrate_raw_goods_in_tab`
           (`oak_sku` -> `transac_batch_checkout.html` -> `order_checkout.html`), ZERO `goods.html` hits.
         - In `finally`: ALWAYS un-favorite ONLY the temporary items added by this run (in reverse order
           so the last item skips deep-link navigation), preserving 100% of user's own favorites.
    """
    gid_list = list(dict.fromkeys(str(g).strip() for g in gids if str(g).strip()))
    cleanup: Dict[str, Any] = {"removed": [], "failed": [], "pre_existing_preserved": []}
    if not gid_list:
        return {"logged_in": True, "blocked": False, "reason": "empty", "items": {}, "errors": {}, "cleanup": cleanup}

    eff_chunk = max(1, min(int(chunk_size or 6), 8))
    browser_sess, tab_sess, tid = _open_temp_background_tab(port)
    items: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    phone: Any = None
    try:
        # Step B0: Snapshot pre-existing favorites first (zero phone calls if already in likes.html)
        init_state = _navigate_likes_and_poll(tab_sess, timeout_s=6.5, reset_first=False)
        if init_state.get("risk") or init_state.get("rateLimited"):
            r_tag = "h5_network_busy_rate_limited" if init_state.get("rateLimited") else "risk_or_captcha"
            for g in gid_list:
                errors[g] = r_tag
            return {
                "logged_in": bool(init_state.get("rateLimited")),
                "blocked": True,
                "reason": r_tag,
                "items": items,
                "errors": errors,
                "cleanup": cleanup,
            }
        if init_state.get("loginRedirect"):
            return {
                "logged_in": False,
                "blocked": False,
                "reason": "login_redirect",
                "items": items,
                "errors": errors,
                "cleanup": cleanup,
            }

        initial_goods_set = init_state.get("goodsSet") if isinstance(init_state.get("goodsSet"), dict) else {}
        pre_existing_ids = set(initial_goods_set.keys())

        def _hydrate_likes_entry(gid: str, entry: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool, bool]:
            raw_goods = _build_raw_goods_from_likes_entry(gid, entry)
            if _needs_sku_hydration(raw_goods):
                raw_goods, h_blocked, h_login = _hydrate_raw_goods_in_tab(tab_sess, raw_goods, gid)
                if h_blocked:
                    return None, True, False
                if h_login:
                    return None, False, True
            src_tag = str(raw_goods.get("hydratedFrom") or "raw")
            raw_goods["hydratedFrom"] = src_tag if src_tag.startswith("likes_") else f"likes_{src_tag}"
            return parse_pdd_raw_data(raw_goods, gid), False, False

        for gid in gid_list:
            if gid in initial_goods_set:
                cleanup["pre_existing_preserved"].append(gid)
                parsed, h_blocked, h_login = _hydrate_likes_entry(gid, initial_goods_set[gid])
                if h_blocked:
                    return {
                        "logged_in": True,
                        "blocked": True,
                        "reason": "risk_or_captcha_during_likes_hydrate",
                        "items": items,
                        "errors": errors,
                        "cleanup": cleanup,
                    }
                if h_login:
                    return {
                        "logged_in": False,
                        "blocked": False,
                        "reason": "login_redirect",
                        "items": items,
                        "errors": errors,
                        "cleanup": cleanup,
                    }
                if parsed and parsed.get("skus"):
                    items[gid] = parsed
                else:
                    errors[gid] = "likes_no_skus"

        remaining = [g for g in gid_list if g not in items and g not in pre_existing_ids]
        if not remaining:
            return {"logged_in": True, "blocked": False, "reason": "ok", "items": items, "errors": errors, "cleanup": cleanup}

        # Step B1: Lazily initialize Android phone only for items not already in likes.html
        try:
            if phone_factory is not None:
                phone = phone_factory()
            else:
                from lib.adb_pdd import PddPhone
                phone = PddPhone(device=device)
        except Exception as exc:
            for g in remaining:
                errors[g] = f"phone_unavailable:{exc}"
            return {
                "logged_in": True,
                "blocked": False,
                "reason": "phone_unavailable",
                "items": items,
                "errors": errors,
                "cleanup": cleanup,
            }

        phone_blocked = False
        screen_locked = False
        h5_blocked = False
        h5_logged_out = False
        halt_reason = "ok"

        for offset in range(0, len(remaining), eff_chunk):
            chunk = remaining[offset : offset + eff_chunk]
            temp_added: List[str] = []
            try:
                # 1) 1-click favorite every item in this chunk on Android phone
                for idx_c, gid in enumerate(chunk):
                    fres = phone.favorite_goods(gid)
                    if fres.get("blocked"):
                        phone_blocked = True
                        halt_reason = "phone_risk_or_captcha"
                        errors[gid] = "phone_risk_or_captcha"
                        break
                    if fres.get("err") == "screen_locked":
                        screen_locked = True
                        halt_reason = "screen_locked"
                        errors[gid] = "screen_locked"
                        break
                    if fres.get("ok"):
                        if fres.get("toggled") and gid not in pre_existing_ids:
                            temp_added.append(gid)
                        elif fres.get("already_favorited") and gid not in cleanup["pre_existing_preserved"]:
                            cleanup["pre_existing_preserved"].append(gid)
                    else:
                        errors[gid] = f"phone_favorite_failed:{fres.get('err', 'unknown')}"
                    if idx_c + 1 < len(chunk):
                        time.sleep(random.uniform(0.35, 0.7))

                if phone_blocked or screen_locked:
                    break

                # Skip pointless likes.html reload if every phone favorite in this chunk failed
                if not temp_added and not any(g in cleanup["pre_existing_preserved"] for g in chunk):
                    continue

                # 2) Allow PDD cloud sync and reload likes.html cleanly (reset_first=True prevents stale rawData)
                time.sleep(0.9)
                state = _navigate_likes_and_poll(tab_sess, timeout_s=6.5, reset_first=True)
                if state.get("risk") or state.get("rateLimited"):
                    h5_blocked = True
                    halt_reason = "h5_network_busy_rate_limited" if state.get("rateLimited") else "risk_or_captcha"
                    for g in remaining[offset:]:
                        errors[g] = halt_reason
                    break
                if state.get("loginRedirect"):
                    h5_logged_out = True
                    halt_reason = "login_redirect"
                    break

                goods_set = state.get("goodsSet") if isinstance(state.get("goodsSet"), dict) else {}

                # 3) Detect phone-vs-H5 account mismatch (retry once in case cloud sync lagged ~1s)
                if temp_added and not any(g in goods_set for g in temp_added):
                    time.sleep(1.5)
                    state = _navigate_likes_and_poll(tab_sess, timeout_s=6.5, reset_first=True)
                    if state.get("risk") or state.get("rateLimited"):
                        h5_blocked = True
                        halt_reason = "h5_network_busy_rate_limited" if state.get("rateLimited") else "risk_or_captcha"
                        for g in remaining[offset:]:
                            errors[g] = halt_reason
                        break
                    if state.get("loginRedirect"):
                        h5_logged_out = True
                        halt_reason = "login_redirect"
                        break
                    goods_set = state.get("goodsSet") if isinstance(state.get("goodsSet"), dict) else {}

                if temp_added and not any(g in goods_set for g in temp_added):
                    halt_reason = "account_mismatch_phone_vs_h5"
                    for g in remaining[offset:]:
                        errors[g] = "account_mismatch_phone_vs_h5"
                    break

                # 4) Hydrate every found item directly inside the likes.html tab (ZERO goods.html hits)
                for idx_h, gid in enumerate(chunk):
                    if gid in items:
                        continue
                    entry = goods_set.get(gid)
                    if not entry:
                        errors.setdefault(gid, "not_in_likes_after_favorite")
                        continue
                    parsed, h_blk, h_log = _hydrate_likes_entry(gid, entry)
                    if h_blk:
                        h5_blocked = True
                        halt_reason = "risk_or_captcha_during_likes_hydrate"
                        break
                    if h_log:
                        h5_logged_out = True
                        halt_reason = "login_redirect"
                        break
                    if parsed and parsed.get("skus"):
                        items[gid] = parsed
                    else:
                        errors[gid] = "likes_no_skus"
                    if idx_h + 1 < len(chunk):
                        time.sleep(random.uniform(delay_min, delay_max))

                if h5_blocked or h5_logged_out:
                    break
            finally:
                # GUARANTEED ZERO FAVORITES POLLUTION:
                # Remove ONLY temporary favorites added by this chunk, in reverse order so the last
                # item already on screen skips deep-link navigation. Never interact with locked/captcha screens.
                for gid in reversed(temp_added):
                    if phone_blocked or screen_locked:
                        cleanup["failed"].append({"gid": gid, "reason": halt_reason})
                        continue
                    try:
                        ures = phone.unfavorite_goods(gid)
                        if ures.get("blocked"):
                            phone_blocked = True
                            halt_reason = "phone_risk_or_captcha"
                            cleanup["failed"].append({"gid": gid, "reason": "phone_risk_or_captcha"})
                        elif ures.get("err") == "screen_locked":
                            screen_locked = True
                            halt_reason = "screen_locked"
                            cleanup["failed"].append({"gid": gid, "reason": "screen_locked"})
                        elif ures.get("ok"):
                            cleanup["removed"].append(gid)
                        else:
                            cleanup["failed"].append({"gid": gid, "reason": str(ures.get("err") or "unfavorite_failed")})
                    except Exception as exc:
                        cleanup["failed"].append({"gid": gid, "reason": str(exc)})

            if halt_reason != "ok":
                break

        return {
            "logged_in": not h5_logged_out,
            "blocked": phone_blocked or h5_blocked,
            "reason": halt_reason,
            "items": items,
            "errors": errors,
            "cleanup": cleanup,
        }
    finally:
        if phone is not None:
            try:
                phone.close()
            except Exception:
                pass
        _close_temp_background_tab(browser_sess, tab_sess, tid)


def resolve_pdd_checkout_links(
    jobs: List[Dict[str, Any]],
    port: Optional[int] = None,
    cached_goods: Optional[Dict[str, Dict[str, Any]]] = None,
    delay_min: float = 1.5,
    delay_max: float = 2.6,
    prefer_likes_primary: bool = True,
    allow_goods_fallback: bool = False,
    allow_likes_fallback: bool = True,
    device: Optional[str] = None,
    likes_chunk_size: int = 6,
    max_consecutive_no_raw: int = 2,
    plan_a_fetcher: Optional[Any] = None,
    likes_fetcher: Optional[Any] = None,
) -> Dict[str, Any]:
    """Resolve verified `order_checkout.html?goods_id=...&sku_id=...&goods_number=1` URLs for final
    visually-selected `{row, gid, spec}` jobs with anti-risk Likes-Primary order (v4.1):
      - Default (`prefer_likes_primary=True`, ZERO `goods.html` hits!):
        Android phone 1-click `收藏` -> Chrome `likes.html` `skuIdList` -> `transac_batch_checkout.html`
        hydration -> `finally` removes ONLY temporary favorites.
        Never touches high-risk web `goods.html` unless caller explicitly enables `allow_goods_fallback=True`
        (and even then, `goods.html` trips a 2-consecutive-failure circuit breaker).
      - Optional Legacy Mode (`prefer_likes_primary=False`):
        `goods.html` (with 2-consecutive-`no_raw_data` circuit breaker) -> automatic `likes.html` fallback.
    """
    goods_map: Dict[str, Dict[str, Any]] = dict(cached_goods or {})
    missing_gids: List[str] = []
    for job in jobs:
        gid = str(job.get("gid") or "").strip()
        if not gid:
            src = str(job.get("source") or "")
            m = re.search(r"[?&]goods_id=(\d{6,22})", src)
            gid = m.group(1) if m else ""
        if gid and not _has_usable_hydrated_skus(goods_map.get(gid)) and gid not in missing_gids:
            missing_gids.append(gid)

    fetch_meta: Dict[str, Any] = {
        "logged_in": True,
        "blocked": False,
        "reason": "cached",
        "primary_plan": "likes_primary" if prefer_likes_primary else "goods_h5_primary",
        "errors": {},
        "plan_a_gids": [],
        "plan_a_fetched": [],
        "plan_b_triggered": False,
        "plan_b_gids": [],
        "plan_b_fetched": [],
        "plan_b_reason": "",
        "plan_b_cleanup": {"removed": [], "failed": [], "pre_existing_preserved": []},
        "goods_fallback_triggered": False,
        "goods_fallback_gids": [],
        "goods_fallback_fetched": [],
    }

    def _run_likes(target_gids: List[str]) -> Dict[str, Any]:
        if likes_fetcher is not None:
            return likes_fetcher(target_gids)
        return fetch_pdd_h5_goods_via_likes(
            target_gids,
            port=port,
            device=device,
            chunk_size=likes_chunk_size,
            delay_min=delay_min,
            delay_max=delay_max,
        )

    def _run_goods(target_gids: List[str]) -> Dict[str, Any]:
        if plan_a_fetcher is not None:
            return plan_a_fetcher(target_gids)
        return fetch_pdd_h5_goods(
            target_gids,
            port=port,
            delay_min=delay_min,
            delay_max=delay_max,
            max_consecutive_no_raw=max_consecutive_no_raw,
        )

    if missing_gids:
        if prefer_likes_primary:
            # v4.1 Default Primary Path: Phone 1-click 收藏 + Chrome likes.html (0 goods.html hits!)
            fetch_meta["plan_b_triggered"] = True
            fetch_meta["plan_b_gids"] = list(missing_gids)
            fetched_likes = _run_likes(missing_gids)
            likes_items = fetched_likes.get("items") or {}
            likes_errors = dict(fetched_likes.get("errors") or {})
            for g, gdata in likes_items.items():
                if _has_usable_hydrated_skus(gdata):
                    goods_map[g] = gdata
            fetch_meta["logged_in"] = bool(fetched_likes.get("logged_in", False))
            fetch_meta["blocked"] = bool(fetched_likes.get("blocked", False))
            fetch_meta["reason"] = str(fetched_likes.get("reason") or "")
            fetch_meta["errors"] = dict(likes_errors)
            fetch_meta["plan_b_fetched"] = [g for g in missing_gids if _has_usable_hydrated_skus(likes_items.get(g))]
            fetch_meta["plan_b_reason"] = str(fetched_likes.get("reason") or "")
            fetch_meta["plan_b_cleanup"] = fetched_likes.get("cleanup") or fetch_meta["plan_b_cleanup"]

            hard_stop_reasons = ("screen_locked", "account_mismatch_phone_vs_h5", "h5_network_busy_rate_limited")
            if fetch_meta["blocked"] or not fetch_meta["logged_in"] or fetch_meta["reason"] in hard_stop_reasons:
                return {**fetch_meta, "resolved": [], "unresolved": jobs, "goods": goods_map}

            # Optional explicit opt-in goods.html fallback ONLY for items likes_primary could not hydrate
            likes_failed = [g for g in missing_gids if not _has_usable_hydrated_skus(goods_map.get(g))]
            if likes_failed and allow_goods_fallback:
                fetch_meta["goods_fallback_triggered"] = True
                fetch_meta["goods_fallback_gids"] = list(likes_failed)
                fetch_meta["plan_a_gids"] = list(likes_failed)
                fetched_goods = _run_goods(likes_failed)
                goods_items = fetched_goods.get("items") or {}
                goods_errors = fetched_goods.get("errors") or {}
                for g, gdata in goods_items.items():
                    if _has_usable_hydrated_skus(gdata):
                        goods_map[g] = gdata
                        fetch_meta["errors"].pop(g, None)
                for g, g_err in goods_errors.items():
                    if not _has_usable_hydrated_skus(goods_map.get(g)):
                        l_err = likes_errors.get(g)
                        fetch_meta["errors"][g] = f"likes:{l_err}|goods_h5:{g_err}" if l_err else f"goods_h5:{g_err}"
                fetched_ok = [g for g in likes_failed if _has_usable_hydrated_skus(goods_items.get(g))]
                fetch_meta["goods_fallback_fetched"] = fetched_ok
                fetch_meta["plan_a_fetched"] = fetched_ok
                if fetched_goods.get("blocked"):
                    fetch_meta["blocked"] = True
                    fetch_meta["reason"] = str(fetched_goods.get("reason") or "risk_or_captcha")
                elif fetched_goods.get("logged_in") is False:
                    fetch_meta["logged_in"] = False
                    fetch_meta["reason"] = str(fetched_goods.get("reason") or "login_redirect")
                elif fetched_goods.get("reason") == "goods_h5_circuit_breaker":
                    fetch_meta["reason"] = "goods_h5_circuit_breaker"
        else:
            # Explicit opt-in legacy mode: goods.html (guarded by circuit breaker) -> likes.html fallback
            fetch_meta["plan_a_gids"] = list(missing_gids)
            fetched_a = _run_goods(missing_gids)
            plan_a_items = fetched_a.get("items") or {}
            plan_a_errors = dict(fetched_a.get("errors") or {})
            goods_map.update(plan_a_items)
            fetch_meta["logged_in"] = bool(fetched_a.get("logged_in", False))
            fetch_meta["blocked"] = bool(fetched_a.get("blocked", False))
            fetch_meta["reason"] = str(fetched_a.get("reason") or "")
            fetch_meta["errors"] = dict(plan_a_errors)
            fetch_meta["plan_a_fetched"] = [g for g in missing_gids if _has_usable_hydrated_skus(plan_a_items.get(g))]

            if fetch_meta["blocked"] or not fetch_meta["logged_in"]:
                return {**fetch_meta, "resolved": [], "unresolved": jobs, "goods": goods_map}

            plan_a_failed_gids = [g for g in missing_gids if not _has_usable_hydrated_skus(goods_map.get(g))]
            if plan_a_failed_gids and allow_likes_fallback:
                fetch_meta["plan_b_triggered"] = True
                fetch_meta["plan_b_gids"] = list(plan_a_failed_gids)
                fetched_b = _run_likes(plan_a_failed_gids)
                plan_b_items = fetched_b.get("items") or {}
                plan_b_errors = fetched_b.get("errors") or {}
                for g, gdata in plan_b_items.items():
                    if _has_usable_hydrated_skus(gdata):
                        goods_map[g] = gdata
                        fetch_meta["errors"].pop(g, None)
                for g, b_err in plan_b_errors.items():
                    if not _has_usable_hydrated_skus(goods_map.get(g)):
                        a_err = plan_a_errors.get(g)
                        fetch_meta["errors"][g] = f"plan_a:{a_err}|plan_b:{b_err}" if a_err else f"plan_b:{b_err}"

                fetch_meta["plan_b_fetched"] = [g for g in plan_a_failed_gids if _has_usable_hydrated_skus(plan_b_items.get(g))]
                fetch_meta["plan_b_reason"] = str(fetched_b.get("reason") or "")
                fetch_meta["plan_b_cleanup"] = fetched_b.get("cleanup") or fetch_meta["plan_b_cleanup"]

                if fetched_b.get("blocked"):
                    fetch_meta["blocked"] = True
                    fetch_meta["reason"] = str(fetched_b.get("reason") or "risk_or_captcha")
                elif fetched_b.get("logged_in") is False:
                    fetch_meta["logged_in"] = False
                    fetch_meta["reason"] = str(fetched_b.get("reason") or "login_redirect")
                elif fetch_meta["plan_b_reason"] in ("screen_locked", "account_mismatch_phone_vs_h5", "h5_network_busy_rate_limited"):
                    fetch_meta["reason"] = fetch_meta["plan_b_reason"]

    resolved: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    for job in jobs:
        gid = str(job.get("gid") or "").strip()
        if not gid:
            m = re.search(r"[?&]goods_id=(\d{6,22})", str(job.get("source") or ""))
            gid = m.group(1) if m else ""
        spec = str(job.get("spec") or "").strip()
        gdata = goods_map.get(gid)
        if not gdata or not _has_usable_hydrated_skus(gdata):
            unresolved.append({**job, "gid": gid, "reason": fetch_meta["errors"].get(gid, "goods_not_fetched")})
            continue
        matched, match_kind = match_spec_to_sku(spec, gdata.get("skus") or [])
        if matched and matched.get("checkout_url"):
            hyd_from = str(gdata.get("hydrated_from") or "goods_raw_data")
            if hyd_from.startswith("likes_"):
                c_plan = "likes_primary" if prefer_likes_primary else "plan_b_likes"
            else:
                c_plan = "goods_h5_fallback" if prefer_likes_primary else "plan_a_goods_h5"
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
                "hydrated_from": hyd_from,
                "checkout_plan": c_plan,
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
_REGION_SUFFIX_RE = re.compile(
    r"(?:维吾尔自治区|回族自治区|壮族自治区|特别行政区|自治区|自治州|自治县|地区|省|市|盟|区|县)$"
)


_REMOTE_PROVINCE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "西藏": ("西藏", "拉萨", "林芝", "日喀则", "昌都", "山南", "那曲", "阿里"),
    "新疆": (
        "新疆", "乌鲁木齐", "喀什", "伊犁", "阿克苏", "吐鲁番", "哈密",
        "克拉玛依", "昌吉", "库尔勒", "巴音郭楞", "和田", "阿勒泰", "塔城",
        "石河子", "博尔塔拉", "克孜勒苏", "阿拉尔", "图木舒克", "五家渠",
    ),
    "内蒙古": (
        "内蒙古", "内蒙", "呼和浩特", "包头", "通辽", "赤峰", "鄂尔多斯",
        "呼伦贝尔", "锡林郭勒", "巴彦淖尔", "乌海", "乌兰察布", "兴安盟", "阿拉善",
    ),
    "青海": ("青海", "西宁", "海东", "海西", "玉树", "格尔木", "海北", "黄南", "果洛"),
    "宁夏": ("宁夏", "银川", "石嘴山", "吴忠", "固原", "中卫"),
    "甘肃": (
        "甘肃", "兰州", "酒泉", "嘉峪关", "张掖", "敦煌", "天水", "白银",
        "武威", "平凉", "庆阳", "定西", "陇南", "临夏", "甘南", "金昌",
    ),
    "海南": (
        "海南", "海口", "三亚", "三沙", "儋州", "琼海", "文昌", "万宁",
        "东方", "五指山", "澄迈", "陵水", "临高", "乐东", "琼中", "保亭", "白沙",
    ),
}


def resolve_remote_province(text: str) -> str:
    """Resolve a city/region token (e.g. '呼和浩特', '通辽', '拉萨', '喀什') to its canonical remote province."""
    s = _norm_region_token(text)
    if not s:
        return ""
    for prov, aliases in _REMOTE_PROVINCE_ALIASES.items():
        if any(alias in s for alias in aliases):
            return prov
    return ""


def _norm_region_token(text: str) -> str:
    s = re.sub(r"\s+", "", str(text or "")).strip()
    if not s:
        return ""
    return _REGION_SUFFIX_RE.sub("", s) or s


def match_pdd_addresses_by_region(addresses: List[Dict[str, Any]], region: str) -> Dict[str, Any]:
    """Match saved PDD addresses against a target region (e.g. '西藏', '拉萨', '呼和浩特', '新疆').

    Matching priority (v4.0):
      1. Exact city/district/province token match (`match_level="exact"`)
      2. Same-province fallback for remote provinces (`match_level="province_fallback"`), e.g.
         '呼和浩特' automatically reuses a saved '内蒙古自治区通辽市' address, and '拉萨' reuses '西藏自治区林芝市'.
      3. Otherwise returns `found=False` (`match_level="none"`) without mutating addresses.
    """
    raw_region = str(region or "").strip()
    tokens = [
        _norm_region_token(tok)
        for tok in re.split(r"[\s,/、\-·]+", raw_region)
        if tok.strip()
    ]
    tokens = [t for t in tokens if t]
    resolved_prov = resolve_remote_province(raw_region)
    if not resolved_prov:
        for tok in tokens:
            rp = resolve_remote_province(tok)
            if rp:
                resolved_prov = rp
                break

    matched_exact: List[Dict[str, Any]] = []
    matched_prov: List[Dict[str, Any]] = []
    existing_regions: List[str] = []
    seen_reg: set = set()

    for addr in addresses or []:
        if not isinstance(addr, dict):
            continue
        aid = str(addr.get("address_id") or addr.get("addressId") or "").strip()
        snap = str(addr.get("address_snapshot_id") or addr.get("addressSnapshotId") or "").strip()
        prov = str(addr.get("province") or addr.get("province_name") or "").strip()
        city = str(addr.get("city") or addr.get("city_name") or "").strip()
        dist = str(addr.get("district") or addr.get("district_name") or "").strip()
        detail = str(addr.get("address") or addr.get("address_detail") or "").strip()
        name = str(addr.get("name") or "").strip()
        is_def = str(addr.get("is_default") or "") == "1" or addr.get("is_top") == 1 or bool(addr.get("isDefault"))

        region_label = "".join([x for x in (prov, city, dist) if x]) or detail[:24]
        if region_label and region_label not in seen_reg:
            seen_reg.add(region_label)
            existing_regions.append(region_label)

        haystack_parts = [
            prov, city, dist, detail,
            _norm_region_token(prov), _norm_region_token(city), _norm_region_token(dist),
        ]
        haystack = " ".join(p for p in haystack_parts if p)

        rec_obj = {
            "address_id": aid,
            "address_snapshot_id": snap,
            "province": prov,
            "city": city,
            "district": dist,
            "address": detail,
            "name": name,
            "is_default": is_def,
            "region_label": region_label,
        }
        if tokens and all(tok in haystack for tok in tokens):
            matched_exact.append(rec_obj)
        elif resolved_prov and resolved_prov in _norm_region_token(prov):
            matched_prov.append(rec_obj)

    matched_exact.sort(key=lambda x: (0 if x.get("is_default") else 1, x.get("address_id") or ""))
    matched_prov.sort(key=lambda x: (0 if x.get("is_default") else 1, x.get("address_id") or ""))

    if matched_exact and matched_exact[0].get("address_id"):
        matched = matched_exact
        match_level = "exact"
    elif matched_prov and matched_prov[0].get("address_id"):
        matched = matched_prov
        match_level = "province_fallback"
    else:
        matched = []
        match_level = "none"

    found = bool(matched and matched[0].get("address_id"))
    rec = matched[0] if found else None
    existing_str = "、".join(existing_regions[:10]) if existing_regions else "（地址簿为空）"
    prompt = (
        ""
        if found
        else f"当前拼多多账号收货地址簿中未找到「{raw_region}」地区地址（已有地区：{existing_str}）。"
             f"因拼多多不同地区的运费与配送范围差异较大，无法用其他地区地址替代核价；是否确认添加一个「{raw_region}」地区的收货地址后再继续找链接？"
    )
    return {
        "region": raw_region,
        "resolved_province": resolved_prov,
        "is_remote_region": bool(resolved_prov),
        "match_level": match_level,
        "found": found,
        "total_addresses": len([a for a in (addresses or []) if isinstance(a, dict)]),
        "matched_addresses": matched,
        "recommended_address_id": rec["address_id"] if rec else "",
        "recommended_snapshot_id": rec["address_snapshot_id"] if rec else "",
        "existing_regions": existing_regions,
        "needs_user_confirmation_to_add": not found,
        "prompt_for_user": prompt,
    }


_H5_LIST_ADDRESSES_JS = r"""(async () => {
  const url = location.href || '';
  const body = (document.body && document.body.innerText ? document.body.innerText : '').slice(0, 1500);
  const loginRedirect = /\/login\.html|\/login\b|account_login/i.test(url)
    || /登录拼多多|验证码登录|微信一键登录|请先登录/.test(body);
  const risk = /请完成验证|安全验证|滑动验证|访问频繁|访问过于频繁|操作频繁|异常访问|人机验证/.test(body)
    || /verify|captcha|punish/i.test(url);
  if (loginRedirect || risk) {
    return { ok: false, loginRedirect, risk, addresses: [] };
  }
  const endpoints = ['/proxy/api/addresses', '/proxy/api/api/galen/v2/addresses'];
  for (const ep of endpoints) {
    try {
      const r = await fetch(ep, { credentials: 'include' });
      if (/\/login\.html/i.test(r.url)) return { ok: false, loginRedirect: true, risk: false, addresses: [] };
      if (!r.ok) continue;
      const j = await r.json();
      const list = Array.isArray(j) ? j : (j.addresses || j.list || j.result || []);
      if (Array.isArray(list)) {
        return { ok: true, loginRedirect: false, risk: false, source: ep, addresses: list };
      }
    } catch (_) {}
  }
  return { ok: false, loginRedirect: false, risk: false, addresses: [], error: 'addresses_fetch_failed' };
})()"""


def check_pdd_region_addresses(region: str, port: Optional[int] = None) -> Dict[str, Any]:
    """Read-only background check of logged-in PDD account addresses for a target region.

    NEVER modifies default address and NEVER adds an address without explicit user confirmation.
    """
    browser_sess, tab_sess, tid = _open_temp_background_tab(port=port)
    try:
        tab_sess.call("Page.enable")
        tab_sess.call("Page.navigate", {"url": "https://mobile.yangkeduo.com/personal.html"})
        time.sleep(1.5)
        raw = tab_sess.js(_H5_LIST_ADDRESSES_JS, timeout=15.0) or {}
    finally:
        _close_temp_background_tab(browser_sess, tab_sess, tid)

    if raw.get("risk"):
        return {
            "logged_in": False,
            "blocked": True,
            "reason": "risk_or_captcha",
            "region": str(region or "").strip(),
            "found": False,
            "needs_user_confirmation_to_add": False,
        }
    if raw.get("loginRedirect") or not raw.get("ok"):
        return {
            "logged_in": False,
            "blocked": False,
            "reason": "login_redirect" if raw.get("loginRedirect") else str(raw.get("error") or "addresses_unavailable"),
            "region": str(region or "").strip(),
            "found": False,
            "needs_user_confirmation_to_add": False,
        }
    matched = match_pdd_addresses_by_region(raw.get("addresses") or [], region)
    return {
        "logged_in": True,
        "blocked": False,
        "reason": "ok" if matched["found"] else "region_address_missing",
        "source": raw.get("source") or "",
        **matched,
    }


def _build_freight_probe_js(items: List[Dict[str, Any]], sel_address_id: str, address_snapshot_id: str = "") -> str:
    cfg = json.dumps(
        {
            "items": items,
            "sel_address_id": str(sel_address_id or "").strip(),
            "address_snapshot_id": str(address_snapshot_id or "").strip(),
        },
        ensure_ascii=False,
    )
    body = r"""  const parseRawData = (html) => {
    const m = html.match(/window\.rawData\s*=\s*(\{[\s\S]*?\})\s*;?\s*<\/script>/);
    if (!m) return null;
    try { return JSON.parse(m[1]); } catch (_) { return null; }
  };
  const visibleTextOf = (html) => String(html || '')
    .replace(/<script[\s\S]*?<\/script>/gi, ' ')
    .replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 1200);
  const out = { blocked: false, loginRedirect: false, reason: '', results: [] };
  let addrQs = '';
  if (cfg.sel_address_id) {
    addrQs += '&sel_address_id=' + encodeURIComponent(cfg.sel_address_id);
  }
  if (cfg.address_snapshot_id) {
    addrQs += '&address_snapshot_id=' + encodeURIComponent(cfg.address_snapshot_id);
  }
  const cacheByKey = new Map();
  for (const it of cfg.items) {
    const gid = String(it.gid || '').trim();
    const sid = String(it.sku_id || '').trim();
    const qty = Math.max(1, Number(it.goods_number || 1) || 1);
    if (!gid || !sid) {
      out.results.push({ ...it, ok: false, reason: 'missing_gid_or_sku_id' });
      continue;
    }
    const cacheKey = `${gid}:${sid}:${qty}`;
    if (cacheByKey.has(cacheKey)) {
      out.results.push({ ...cacheByKey.get(cacheKey), row: it.row ?? null });
      continue;
    }
    try {
      const url = `/order_checkout.html?goods_id=${encodeURIComponent(gid)}&sku_id=${encodeURIComponent(sid)}&goods_number=${qty}&page_from=102${addrQs}`;
      const resp = await fetch(url, { credentials: 'include' });
      if (/\/login\.html/i.test(resp.url)) { out.loginRedirect = true; return out; }
      const html = await resp.text();
      const rd = parseRawData(html);
      const st = rd?.store || {};
      const visText = visibleTextOf(html);
      if (
        /verify|captcha|punish/i.test(resp.url)
        || st.renderError === true
        || /请完成验证|安全验证|滑动验证|访问频繁|访问过于频繁|人机验证|当前访问人数较多|排队中|网络繁忙|系统繁忙|请稍后再试/.test(visText)
      ) {
        out.blocked = true;
        out.reason = st.renderError === true || /当前访问人数较多|排队中|网络繁忙|系统繁忙/.test(visText)
          ? 'h5_checkout_rate_limited'
          : 'risk_or_captcha';
        return out;
      }
      const addr = st.addressInfo || st.address || {};
      const goodsCents = Number(
        st.goodsInfo?.goodsAmount ?? st.priceInfo?.orderPrice ?? st.goodsAmount ?? st.goodsPrice ?? st.skuInfo?.skuPrice ?? 0
      ) || 0;
      const orderCents = Number(st.orderAmount ?? st.payAmount ?? st.totalAmount ?? 0) || 0;
      const shipCost = st.shippingInfo?.cost ?? st.shippingPrice ?? st.freight ?? st.deliveryFee ?? st.expressFee ?? st.postage;
      let freightCents = shipCost != null && shipCost !== '' ? Number(shipCost) : -1;
      if (!Number.isFinite(freightCents) || freightCents < 0) {
        const diff = orderCents - goodsCents;
        freightCents = (goodsCents > 0 && orderCents > 0 && diff >= 0) ? diff : 0;
      }
      const unreachText = String(
        st.unreachableTip || st.unreachableReason || st.addressTip || st.cantDeliveryMsg || ''
      ).trim();
      const htmlUnreach = /该地区不支持配送|该收货地址暂不支持配送|超出配送范围|当前地区暂不支持发货|不配送该地区/.exec(visText);
      const reachable = !(
        unreachText || htmlUnreach || st.isUnReachableOrderDisplay === true || st.canDelivery === false || st.addressReachable === false
      );
      const provStr = String(addr.province || addr.provinceName || '');
      const cityStr = String(addr.city || addr.cityName || '');
      if (!rd || (goodsCents === 0 && orderCents === 0 && !provStr && !cityStr && reachable)) {
        const emptyRec = {
          row: it.row ?? null,
          gid,
          sku_id: sid,
          ok: false,
          reason: 'empty_checkout_store',
          reachable: false,
          unreachable_reason: '',
          goods_price_yuan: null,
          freight_yuan: null,
          order_amount_yuan: null,
          address_province: provStr,
          address_city: cityStr,
          address_id: String(addr.addressId || addr.address_id || cfg.sel_address_id || ''),
        };
        cacheByKey.set(cacheKey, emptyRec);
        out.results.push(emptyRec);
      } else {
        const rec = {
          row: it.row ?? null,
          gid,
          sku_id: sid,
          ok: true,
          reachable,
          unreachable_reason: unreachText || (htmlUnreach ? htmlUnreach[0] : ''),
          goods_price_yuan: goodsCents > 0 ? Number((goodsCents / 100).toFixed(2)) : null,
          freight_yuan: Number((Math.max(0, freightCents) / 100).toFixed(2)),
          order_amount_yuan: orderCents > 0 ? Number((orderCents / 100).toFixed(2)) : null,
          address_province: provStr,
          address_city: cityStr,
          address_id: String(addr.addressId || addr.address_id || cfg.sel_address_id || ''),
        };
        cacheByKey.set(cacheKey, rec);
        out.results.push(rec);
      }
    } catch (e) {
      out.results.push({ row: it.row ?? null, gid, sku_id: sid, ok: false, reason: String(e) });
    }
    await new Promise(r => setTimeout(r, 260));
  }
  return out;
})()"""
    return f"(async () => {{\n  const cfg = {cfg};\n{body}"


def check_pdd_checkout_freight(
    items: List[Dict[str, Any]],
    sel_address_id: str,
    address_snapshot_id: str = "",
    port: Optional[int] = None,
) -> Dict[str, Any]:
    """Silently probe real PDD checkout freight & delivery reachability for a saved sel_address_id.

    NEVER modifies the PDD account's default address.
    """
    aid = str(sel_address_id or "").strip()
    if not aid:
        raise ValueError("sel_address_id is required to probe regional PDD freight")
    browser_sess, tab_sess, tid = _open_temp_background_tab(port=port)
    try:
        tab_sess.call("Page.enable")
        tab_sess.call("Page.navigate", {"url": "https://mobile.yangkeduo.com/personal.html"})
        time.sleep(1.3)
        raw = tab_sess.js(_build_freight_probe_js(items, aid, address_snapshot_id), timeout=float(max(30, 8 * len(items)))) or {}
    finally:
        _close_temp_background_tab(browser_sess, tab_sess, tid)

    if raw.get("blocked"):
        return {
            "logged_in": False,
            "blocked": True,
            "reason": str(raw.get("reason") or "risk_or_captcha"),
            "results": [],
        }
    if raw.get("loginRedirect"):
        return {"logged_in": False, "blocked": False, "reason": "login_redirect", "results": []}
    return {
        "logged_in": True,
        "blocked": False,
        "reason": "ok",
        "sel_address_id": aid,
        "results": raw.get("results") or [],
    }
