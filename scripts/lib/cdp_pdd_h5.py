#!/usr/bin/env python3
"""
Pinduoduo H5 100% Silent Background Chrome CDP Probe & SKU Extractor (pddauto v3.6)
- Uses an isolated temporary background tab (`Target.createTarget(..., background=True)`)
  and closes it in `finally`: NEVER steals focus/mouse and NEVER touches existing business tabs.
- Fast 1-second login probe (`probe_pdd_h5_login`): detects `login.html` redirect immediately so
  batch runs NEVER waste minutes probing dozens of URLs when H5 session is logged out.
- When Chrome 9222 has an active logged-in `mobile.yangkeduo.com` session, extracts full verbatim
  SKU specs, stock, prices, thumbnails, and direct checkout URLs from `window.rawData` in ~2s/item.
- STRICT ANTI-CAPTCHA / NO-BYPASS:
  Immediately aborts and returns `blocked=True` on any verification/risk/captcha prompt.
"""

from __future__ import annotations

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
    const skus = Array.isArray(goods.skus) ? goods.skus.map(s => ({
      skuID: s.skuID ?? s.skuId ?? s.sku_id ?? '',
      groupPrice: s.groupPrice ?? s.group_price ?? '',
      normalPrice: s.normalPrice ?? s.normal_price ?? '',
      price: s.price ?? '',
      quantity: s.quantity ?? s.stock ?? null,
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
      isOnSale: goods.isOnSale ?? goods.is_onsale ?? 1,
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


def parse_pdd_raw_data(raw_goods: Dict[str, Any], goods_id: str) -> Dict[str, Any]:
    """Normalize raw `window.rawData.store.initDataObj.goods` payload into clean verbatim SKUs."""
    gid = str(raw_goods.get("goodsID") or goods_id).strip()
    group_id = str(raw_goods.get("groupID") or "").strip()
    parsed_skus: List[Dict[str, Any]] = []
    for s in raw_goods.get("skus") or []:
        sku_id = str(s.get("skuID") or "").strip()
        specs_raw = [
            {
                "key": str(sp.get("spec_key") or ""),
                "value": str(sp.get("spec_value") or ""),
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
        checkout_url = ""
        if sku_id and gid and group_id:
            checkout_url = (
                f"https://mobile.yangkeduo.com/order_checkout.html"
                f"?sku_id={sku_id}&goods_id={gid}&group_id={group_id}&goods_number=1&source_channel=0"
            )
        parsed_skus.append({
            "sku_id": sku_id,
            "spec": spec_verbatim,
            "specs_raw": specs_raw,
            "group_price": gp,
            "normal_price": np_,
            "stock": qty_int,
            "thumb": str(s.get("thumbUrl") or ""),
            "checkout_url": checkout_url,
        })

    return {
        "gid": gid,
        "url": f"https://mobile.yangkeduo.com/goods.html?goods_id={gid}",
        "goods_name": str(raw_goods.get("goodsName") or ""),
        "min_group_price": _norm_price(raw_goods.get("minGroupPrice")),
        "min_normal_price": _norm_price(raw_goods.get("minNormalPrice")),
        "sales_tip": str(raw_goods.get("salesTip") or ""),
        "group_id": group_id,
        "thumb": str(raw_goods.get("thumbUrl") or ""),
        "is_on_sale": raw_goods.get("isOnSale", 1),
        "coupons": list(raw_goods.get("coupons") or []),
        "skus": parsed_skus,
    }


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


def _navigate_and_poll(tab_sess: CDPSession, url: str, timeout_s: float = 4.5) -> Dict[str, Any]:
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
        state = _navigate_and_poll(tab_sess, url, timeout_s=4.0)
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
    delay_min: float = 1.2,
    delay_max: float = 2.0,
) -> Dict[str, Any]:
    """Fetch full verbatim SKUs for a batch of goods_ids via silent background H5 CDP.
    Immediately aborts on the very first item if H5 is logged out or hits risk control."""
    gid_list = [str(g).strip() for g in gids if str(g).strip()]
    if not gid_list:
        return {"logged_in": True, "blocked": False, "items": {}, "errors": {}}

    browser_sess, tab_sess, tid = _open_temp_background_tab(port)
    items: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    try:
        for idx, gid in enumerate(gid_list):
            url = f"https://mobile.yangkeduo.com/goods.html?goods_id={gid}"
            state = _navigate_and_poll(tab_sess, url, timeout_s=5.0)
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
                items[gid] = parse_pdd_raw_data(state["goods"], gid)
            else:
                errors[gid] = "no_raw_data"
            if idx + 1 < len(gid_list):
                time.sleep(random.uniform(delay_min, delay_max))
        return {"logged_in": True, "blocked": False, "reason": "ok", "items": items, "errors": errors}
    finally:
        _close_temp_background_tab(browser_sess, tab_sess, tid)
