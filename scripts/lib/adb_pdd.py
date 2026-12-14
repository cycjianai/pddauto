#!/usr/bin/env python3
"""
Pinduoduo Native Android App ADB + Warm macOS Vision OCR Engine (pddauto v4.1)
- Auto-discovers ADB binary, online Android device serial, and bundled mac_ocr binary
  (auto-recompiling from mac_ocr.swift whenever source is newer).
- High-throughput capture pipeline (3-4x faster with zero quality loss):
  * Fast raw RGBA/RGBX framebuffer screencap (~520ms vs ~2,260ms PNG compression on device)
    with automatic transparent fallback to `screencap -p` PNG for non-standard pixel formats.
  * Persistent `mac_ocr --daemon` Vision OCR process (~180ms/frame warm vs ~380-1,000ms cold).
  * 51ms `dumpsys activity` page-state & duplicate-gid verification instead of redundant OCR.
  * Zero duplicate detail-page OCR (`det` frame passed straight into `_capture_detail_and_sku`).
  * Smart conditional SKU drawer scroll (skips unnecessary swipe on short drawers).
- Supports:
  1. Smart Keyword Search with brand-flagship banner bypass coordinates + optional sort_sales=False.
  2. Atomic Single-Photo Album Image Search with pixel-vector thumbnail verification & guaranteed finally cleanup.
  3. Direct SKU Drawer Inspector (deep-link goods_id + tap target SKUs with below-fold scroll fallback).
  4. Safe 1-Click Favorite / Unfavorite helpers for primary `likes.html` checkout-link synthesis (taps ONLY bottom-left 收藏/已收藏, NEVER touches Buy/Pay, fast-detects sold-out / deep-link mask).
- STRICT ANTI-CAPTCHA / NO-BYPASS:
  Immediately aborts and returns {"blocked": True} on any risk/captcha/login/real-name gate.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from PIL import Image, ImageChops, ImageOps, ImageStat

SKILL_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_OCR = SKILL_ROOT / "scripts" / "bin" / "mac_ocr"
SWIFT_OCR_SRC = SKILL_ROOT / "scripts" / "tools" / "mac_ocr.swift"

RISK_RE = re.compile(
    r"请完成验证|安全验证|请先登录|操作频繁|访问频繁|访问过于频繁|实名认证|账号存在风险|已限制部分操作|完成验证后"
)
ADDR_MASK_RE = re.compile(r"街道|幢|\d室|收货地址|手机尾号|收货人|更换支付方式|路.{0,10}号")


def resolve_adb() -> str:
    for cand in (os.environ.get("ADB_BIN"), "/opt/homebrew/bin/adb", "/usr/local/bin/adb", shutil.which("adb")):
        if cand and os.path.isfile(cand):
            return cand
    raise RuntimeError("adb binary not found. Install via `brew install android-platform-tools`.")


def _needs_ocr_recompile() -> bool:
    if not SWIFT_OCR_SRC.is_file():
        return False
    if not (BUNDLED_OCR.is_file() and os.access(BUNDLED_OCR, os.X_OK)):
        return True
    try:
        return SWIFT_OCR_SRC.stat().st_mtime > BUNDLED_OCR.stat().st_mtime
    except OSError:
        return False


def resolve_ocr() -> str:
    if _needs_ocr_recompile() and shutil.which("swiftc"):
        BUNDLED_OCR.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["swiftc", "-O", str(SWIFT_OCR_SRC), "-o", str(BUNDLED_OCR)], check=True)
        os.chmod(BUNDLED_OCR, 0o755)
        return str(BUNDLED_OCR)
    if BUNDLED_OCR.is_file() and os.access(BUNDLED_OCR, os.X_OK):
        return str(BUNDLED_OCR)
    if os.path.isfile("/tmp/mac_ocr") and os.access("/tmp/mac_ocr", os.X_OK):
        return "/tmp/mac_ocr"
    raise RuntimeError(f"mac_ocr binary missing at {BUNDLED_OCR} and swiftc compilation unavailable.")


def resolve_device_and_port(adb: str, explicit: Optional[str] = None) -> Tuple[str, Optional[int]]:
    """Discover online Android device serial and optional alternate ADB server port (handles macOS 5037 conflicts)."""
    env_port_raw = os.environ.get("ADB_SERVER_PORT") or os.environ.get("ANDROID_ADB_SERVER_PORT")
    ports_to_try: List[Optional[int]] = []
    if env_port_raw and env_port_raw.isdigit():
        ports_to_try.append(int(env_port_raw))
    ports_to_try.extend([None, 5038])

    env_dev = explicit or os.environ.get("ADB_DEVICE")
    last_err: Optional[Exception] = None
    for port in ports_to_try:
        cmd = [adb] + (["-P", str(port)] if port else []) + ["devices"]
        try:
            proc = subprocess.run(cmd, timeout=8.0, capture_output=True, text=True)
            if proc.returncode != 0:
                last_err = RuntimeError(proc.stderr.strip() or proc.stdout.strip())
                continue
            online = []
            for line in proc.stdout.splitlines()[1:]:
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1] == "device":
                    online.append(parts[0])
            if env_dev:
                if env_dev in online:
                    return env_dev, port
                if online and explicit:
                    return explicit, port
            elif online:
                return online[0], port
        except Exception as exc:
            last_err = exc
    if env_dev:
        return env_dev, int(env_port_raw) if (env_port_raw and env_port_raw.isdigit()) else None
    raise RuntimeError(
        f"No online Android device found via `adb devices` (checked default & 5038). Connect USB & enable debugging. Last error: {last_err}"
    )


def resolve_device(adb: str, explicit: Optional[str] = None) -> str:
    dev, _ = resolve_device_and_port(adb, explicit)
    return dev


def decode_raw_screencap(raw: bytes) -> Optional[Image.Image]:
    """Decode Android raw RGBA_8888 / RGBX_8888 screencap buffer (12-byte or 16-byte header)."""
    if len(raw) < 16:
        return None
    w, h, fmt = struct.unpack_from("<III", raw, 0)
    if not (16 <= w <= 8192 and 16 <= h <= 8192):
        return None
    expected = w * h * 4
    hdr = len(raw) - expected
    if fmt not in (1, 2) or hdr not in (12, 16):
        return None
    mode = "RGBA" if fmt == 1 else "RGBX"
    return Image.frombuffer(mode, (w, h), raw[hdr:], "raw", mode, 0, 1).convert("RGB")


class PddPhone:
    def __init__(self, device: Optional[str] = None, work_tmp: Optional[Path] = None):
        self.adb = resolve_adb()
        self.ocr_bin = resolve_ocr()
        self.device, self.adb_port = resolve_device_and_port(self.adb, device)
        self.tmp_dir = work_tmp or Path("/tmp/pddauto_observe")
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.frame_path = self.tmp_dir / "frame.jpg"
        # Backward-compatible attribute alias
        self.frame_png = self.frame_path
        self.last_frame_img: Optional[Image.Image] = None
        self._use_raw_screencap = True
        self._daemon_supported = True
        self._ocr_proc: Optional[subprocess.Popen[str]] = None
        self._last_wakeup = 0.0
        self.screen_w, self.screen_h = self._detect_resolution()
        atexit.register(self.close)

    def __enter__(self) -> "PddPhone":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        proc = self._ocr_proc
        self._ocr_proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if proc.stdin:
                    try:
                        proc.stdin.write("__QUIT__\n")
                        proc.stdin.flush()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
        except Exception:
            pass

    def _detect_resolution(self) -> Tuple[int, int]:
        try:
            out = self.shell("wm", "size")
            m = re.search(r"(\d+)x(\d+)", out)
            if m:
                return int(m.group(1)), int(m.group(2))
        except Exception:
            pass
        return 1216, 2640

    def _sx(self, x: float) -> int:
        return int(round(x * self.screen_w / 1216.0))

    def _sy(self, y: float) -> int:
        return int(round(y * self.screen_h / 2640.0))

    def _adb_cmd(self, *args: str) -> List[str]:
        base = [self.adb]
        if getattr(self, "adb_port", None):
            base.extend(["-P", str(self.adb_port)])
        base.extend(["-s", self.device])
        base.extend(args)
        return base

    def run(self, args: List[str], timeout: float = 15.0) -> bytes:
        return subprocess.run(args, timeout=timeout, check=True, capture_output=True).stdout

    def shell(self, *args: Any, timeout: float = 15.0) -> str:
        return self.run(self._adb_cmd("shell", shlex.join(map(str, args))), timeout=timeout).decode(
            errors="ignore"
        )

    def go(self, url: str) -> str:
        return self.shell("am", "start", "-W", "-a", "android.intent.action.VIEW", "-d", url)

    def tap(self, x: float, y: float) -> None:
        self.shell("input", "tap", int(round(x)), int(round(y)))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 260) -> None:
        self.shell("input", "swipe", x1, y1, x2, y2, ms)

    def back(self) -> None:
        self.shell("input", "keyevent", "4")

    def wakeup(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_wakeup) < 25.0:
            return
        self.shell("input", "keyevent", "KEYCODE_WAKEUP")
        # Dismiss non-password swipe keyguard cleanly (no-op if device has PIN/pattern/biometric lock)
        try:
            self.shell("wm", "dismiss-keyguard")
        except Exception:
            pass
        self._last_wakeup = now

    def ensure_screen_ready(self) -> bool:
        """Wake screen & dismiss lock-free keyguard; return True only when screen is actually unlocked."""
        self.wakeup()
        if not self.is_screen_locked():
            return True
        # One forced wake + dismiss-keyguard retry in case the screen turned off between batches
        self.wakeup(force=True)
        time.sleep(0.5)
        return not self.is_screen_locked()

    def screenshot(self, dest: Optional[Path] = None) -> Path:
        out_p = dest or self.frame_path
        if self._use_raw_screencap:
            try:
                raw = self.run(self._adb_cmd("exec-out", "screencap"))
                im = decode_raw_screencap(raw)
                if im is not None:
                    self.last_frame_img = im
                    if out_p.suffix.lower() == ".png":
                        im.save(out_p, format="PNG")
                    else:
                        im.save(out_p, format="JPEG", quality=90)
                    return out_p
            except Exception:
                pass
            # Non-standard format or raw failure: remember and fall back cleanly to PNG
            self._use_raw_screencap = False

        png_bytes = self.run(self._adb_cmd("exec-out", "screencap", "-p"))
        if out_p.suffix.lower() == ".png":
            out_p.write_bytes(png_bytes)
            self.last_frame_img = Image.open(out_p).convert("RGB")
        else:
            tmp_png = self.tmp_dir / "_fallback.png"
            tmp_png.write_bytes(png_bytes)
            im = Image.open(tmp_png).convert("RGB")
            self.last_frame_img = im
            im.save(out_p, format="JPEG", quality=90)
        return out_p

    def _ensure_ocr_daemon(self) -> Optional[subprocess.Popen[str]]:
        if not self._daemon_supported:
            return None
        if self._ocr_proc is not None and self._ocr_proc.poll() is None:
            return self._ocr_proc
        try:
            self._ocr_proc = subprocess.Popen(
                [self.ocr_bin, "--daemon"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            return self._ocr_proc
        except Exception:
            self._daemon_supported = False
            self._ocr_proc = None
            return None

    def _run_ocr(self, img_path: Path) -> Dict[str, Any]:
        if self._daemon_supported:
            for attempt in range(2):
                proc = self._ensure_ocr_daemon()
                if proc is None or proc.stdin is None or proc.stdout is None:
                    break
                try:
                    proc.stdin.write(f"{img_path}\n")
                    proc.stdin.flush()
                    line = proc.stdout.readline()
                    if line:
                        return json.loads(line)
                    # Daemon exited immediately (likely legacy binary without --daemon)
                    rc = proc.poll()
                    self.close()
                    if attempt == 0 and rc not in (None, 0):
                        self._daemon_supported = False
                        break
                except Exception:
                    self.close()
                    if attempt == 1:
                        self._daemon_supported = False
        return json.loads(self.run([self.ocr_bin, str(img_path)]))

    def ocr_frame(self, save_jpg: Optional[Path] = None) -> List[Tuple[int, int, str]]:
        self.screenshot(self.frame_path)
        data = self._run_ocr(self.frame_path)
        obs: List[Tuple[int, int, str]] = []
        for o in data.get("observations", []):
            cx = round(self.screen_w * (o["x"] + o["width"] / 2.0))
            cy = round(self.screen_h * (1.0 - o["y"] - o["height"] / 2.0))
            obs.append((cx, cy, str(o["text"]).strip()))
        if save_jpg:
            if self.last_frame_img is not None:
                self.last_frame_img.save(save_jpg, format="JPEG", quality=88)
            else:
                Image.open(self.frame_path).convert("RGB").save(save_jpg, format="JPEG", quality=88)
        return obs

    def is_blocked(self, obs: List[Tuple[int, int, str]]) -> bool:
        min_y = self._sy(130)
        return any(RISK_RE.search(t) for _, y, t in obs if y > min_y)

    def is_spec_drawer(self, obs: List[Tuple[int, int, str]]) -> bool:
        max_sel_y = self._sy(1550)
        min_btn_y = self._sy(2250)
        return any("已选" in t and y < max_sel_y for _, y, t in obs) or any(
            ("提交订单" in t or "确认下单" in t) for _, y, t in obs if y > min_btn_y
        )

    def is_pdd_foreground(self) -> bool:
        txt = self.shell("dumpsys", "activity", "activities")
        return bool(re.search(r"topResumedActivity=ActivityRecord\{[^}]+com\.xunmeng\.pinduoduo/", txt))

    def is_screen_locked(self) -> bool:
        """Fast (~50ms) check for Android keyguard/lockscreen (never bypasses; lets caller halt immediately)."""
        txt = self.shell("dumpsys", "window", "policy")
        if re.search(r"KeyguardServiceDelegate[\s\S]{0,120}?showing=true", txt):
            return True
        if re.search(r"(?:isStatusBarKeyguard|mShowingLockscreen)=true", txt):
            return True
        return False

    def inspect_pdd_activity(self) -> Tuple[Optional[str], bool]:
        """Fast (~50ms) Activity-stack check returning (current_goods_id, is_on_search_result)."""
        dump = self.shell("dumpsys", "activity", "com.xunmeng.pinduoduo")
        blocks = dump.split("  ACTIVITY ")
        if not blocks:
            return None, False
        recent = blocks[-1]
        bundles = re.findall(r"mArguments=Bundle\[\{(.*?)\}\]", recent, re.S)
        gid: Optional[str] = None
        on_search = False
        for b in reversed(bundles):
            if gid is None and "goods.html" in b:
                m = re.search(r'goods_id[=:" ]+(\d{6,20})', b)
                if m:
                    gid = m.group(1)
            if "search_result.html" in b or '"type": "search"' in b or "search_key=" in b:
                on_search = True
        if gid is not None:
            # Top activity is a goods detail page, not search result
            on_search = False
        return gid, on_search

    def current_goods_id(self) -> Optional[str]:
        gid, _ = self.inspect_pdd_activity()
        return gid

    def _wait_for_card_goods_id(
        self, delays: Tuple[float, ...] = (0.55, 0.35, 0.35)
    ) -> Tuple[Optional[str], bool]:
        gid: Optional[str] = None
        on_search = False
        for d in delays:
            time.sleep(d)
            gid, on_search = self.inspect_pdd_activity()
            if gid:
                return gid, False
        return None, on_search

    def _save_hero_crop(self, out_path: Path) -> None:
        im = self.last_frame_img
        if im is None and self.frame_path.exists():
            im = Image.open(self.frame_path).convert("RGB")
        if im is not None:
            w, h = im.size
            im.crop((0, int(h * 0.045), w, int(h * 0.51))).resize((360, 360)).save(out_path, quality=86)

    def _capture_detail_and_sku(
        self,
        out_dir: Path,
        hero_name: str,
        det: Optional[List[Tuple[int, int, str]]] = None,
    ) -> Tuple[List[str], List[str]]:
        if det is None:
            det = self.ocr_frame()
        self._save_hero_crop(out_dir / hero_name)
        det_lines = [t for _, y, t in det if self._sy(1150) < y < self._sy(2280)]
        btn = [
            (x, y)
            for x, y, t in det
            if x >= self._sx(580)
            and y > self._sy(2310)
            and re.search(r"免拼|拼单|购买|抢购|发起|[￥¥]\s*\d", t)
            and not re.search("提交|支付|下单", t)
        ]
        sku_lines: List[str] = []
        if btn:
            self.tap(*btn[-1])
            time.sleep(0.8)
            dr = self.ocr_frame()
            if not self.is_spec_drawer(dr) and not self.is_blocked(dr):
                time.sleep(0.45)
                dr = self.ocr_frame()
            if self.is_spec_drawer(dr):
                sku_lines = [t for _, y, t in dr if self._sy(650) < y < self._sy(2450) and not ADDR_MASK_RE.search(t)]
                # Smart conditional scroll: only swipe when SKU drawer is crowded or reaches near bottom
                needs_scroll = len(sku_lines) >= 6 or any(self._sy(1800) < y < self._sy(2300) for _, y, _ in dr)
                if needs_scroll:
                    self.swipe(self._sx(600), self._sy(2100), self._sx(600), self._sy(1350), 250)
                    time.sleep(0.38)
                    dr2 = self.ocr_frame()
                    if self.is_spec_drawer(dr2):
                        for _, y, t in dr2:
                            if self._sy(1050) < y < self._sy(2320) and t not in sku_lines and not ADDR_MASK_RE.search(t):
                                sku_lines.append(t)
                self.back()
                time.sleep(0.28)
        return det_lines[:18], sku_lines[:35]

    def _ensure_back_on_search(self, keyword: str, sort_sales: bool) -> Tuple[bool, bool]:
        """Ensure device is back on search_result.html using fast 50ms dumpsys before falling back to OCR.
        Returns (ready, blocked)."""
        gid, on_search = self.inspect_pdd_activity()
        if on_search and not gid:
            return True, False
        if gid:
            # Extra back if detail page didn't pop cleanly
            self.back()
            time.sleep(0.42)
            gid, on_search = self.inspect_pdd_activity()
            if on_search and not gid:
                return True, False
        cur = self.ocr_frame()
        if self.is_blocked(cur):
            return False, True
        if any("销量" in t for _, y, t in cur if y < self._sy(650)):
            return True, False
        self.go("pinduoduo://com.xunmeng.pinduoduo/search_result.html?search_key=" + quote(keyword))
        time.sleep(1.1)
        cur = self.ocr_frame()
        if self.is_blocked(cur):
            return False, True
        if sort_sales:
            sbtn = next(((x, y) for x, y, t in cur if t.strip() == "销量" and y < self._sy(650)), None)
            if sbtn:
                self.tap(*sbtn)
                time.sleep(0.85)
        return True, False

    def smart_kw_search(
        self,
        keyword: str,
        out_dir: Path,
        tag: str,
        max_cards: int = 2,
        sort_sales: bool = True,
    ) -> Dict[str, Any]:
        """Brand-banner-bypassing keyword search (probes y=1080 and y=1800 until max_cards unique gids captured)."""
        out_dir.mkdir(parents=True, exist_ok=True)
        if not self.ensure_screen_ready():
            return {"mode": "smart_kw", "keyword": keyword, "err": "screen_locked", "blocked": False, "cands": []}
        self.go("pinduoduo://com.xunmeng.pinduoduo/search_result.html?search_key=" + quote(keyword))
        view: List[Tuple[int, int, str]] = []
        on_search_ready = False
        for d in (0.9, 0.8, 1.0):
            time.sleep(d)
            view = self.ocr_frame()
            if self.is_blocked(view):
                return {"mode": "smart_kw", "keyword": keyword, "blocked": True, "cands": []}
            if any("销量" in t for _, y, t in view if y < self._sy(750)):
                on_search_ready = True
                break
        if not on_search_ready:
            gid_chk, on_s = self.inspect_pdd_activity()
            if on_s and not gid_chk:
                on_search_ready = True
            else:
                # Never tap homepage cards if search_result.html failed to open; retry once cleanly
                self.go("pinduoduo://com.xunmeng.pinduoduo/search_result.html?search_key=" + quote(keyword.replace(" ", "")))
                time.sleep(1.5)
                view = self.ocr_frame()
                if self.is_blocked(view):
                    return {"mode": "smart_kw", "keyword": keyword, "blocked": True, "cands": []}
                gid_chk, on_s = self.inspect_pdd_activity()
                if (on_s and not gid_chk) or any("销量" in t for _, y, t in view if y < self._sy(750)):
                    on_search_ready = True
        if not on_search_ready:
            return {"mode": "smart_kw", "keyword": keyword, "err": "not_on_search_page", "blocked": False, "cands": []}
        if sort_sales:
            sbtn = next(((x, y) for x, y, t in view if t.strip() == "销量" and y < self._sy(750)), None)
            if sbtn:
                self.tap(*sbtn)
                time.sleep(0.85)

        cands: List[Dict[str, Any]] = []
        seen_gids = set()
        # Banner-bypass coordinates: top cards sit below y=1000 when brand flagship banner renders
        tap_pts = [
            (self._sx(300), self._sy(1080)),
            (self._sx(900), self._sy(1080)),
            (self._sx(300), self._sy(1800)),
            (self._sx(900), self._sy(1800)),
        ]
        for pt_idx, (cx, cy) in enumerate(tap_pts):
            if len(cands) >= max_cards:
                break
            if pt_idx > 0:
                ready, blocked = self._ensure_back_on_search(keyword, sort_sales)
                if blocked:
                    return {"mode": "smart_kw", "keyword": keyword, "blocked": True, "cands": cands}
                if not ready:
                    break
            self.tap(cx, cy)
            gid, still_on_search = self._wait_for_card_goods_id()
            if not gid:
                if still_on_search:
                    # Tap hit banner/whitespace; stay on search results and try next coordinate
                    continue
                probe = self.ocr_frame()
                if self.is_blocked(probe):
                    return {"mode": "smart_kw", "keyword": keyword, "blocked": True, "cands": cands}
                self.back()
                time.sleep(0.42)
                continue
            if gid in seen_gids:
                # Duplicate card detected in 50ms without wasting a screenshot/OCR
                self.back()
                time.sleep(0.42)
                continue

            # Brief settle for detail hero & coupon price text to finish painting
            time.sleep(0.45)
            det = self.ocr_frame()
            if self.is_blocked(det):
                return {"mode": "smart_kw", "keyword": keyword, "blocked": True, "cands": cands}
            if any("商品已售罄" in t for _, y, t in det if y < self._sy(600)):
                self.back()
                time.sleep(0.42)
                continue

            seen_gids.add(gid)
            cidx = len(cands)
            hero_name = f"{tag}_k{cidx}_{gid}_hero.jpg"
            # Pass already-captured `det` to avoid duplicate detail OCR!
            det_lines, sku_lines = self._capture_detail_and_sku(out_dir, hero_name, det=det)
            self.back()
            time.sleep(0.42)
            cands.append({
                "idx": cidx,
                "gid": gid,
                "hero": str(out_dir / hero_name),
                "detail": det_lines,
                "sku": sku_lines,
            })
        return {"mode": "smart_kw", "keyword": keyword, "sort_sales": sort_sales, "blocked": False, "cands": cands}

    @staticmethod
    def _vec(im: Image.Image) -> Image.Image:
        return ImageOps.fit(im.convert("RGB"), (18, 18), method=Image.Resampling.BILINEAR)

    def _find_verified_album_tile(self, store_img: Path) -> Tuple[Optional[Tuple[int, int, List[float]]], str]:
        expected = self._vec(Image.open(store_img))
        started = time.monotonic()
        for _ in range(13):
            obs = self.ocr_frame()
            if self.is_blocked(obs):
                return None, "blocked"
            if not self.is_pdd_foreground():
                return None, "not_in_pdd_foreground"
            if any("请对准商品或码" in t for _, _, t in obs):
                self.tap(self._sx(1115), self._sy(1164))
                time.sleep(0.25)
                obs = self.ocr_frame()
            if any("开启全部照片权限" in t or "照片权限" in t for _, _, t in obs):
                return None, "missing_photo_permission"
            if any("我的相册" in t for _, _, t in obs) and any(("拍照" in t or "最近搜索" in t) for _, _, t in obs):
                base_im = self.last_frame_img or Image.open(self.frame_path).convert("RGB")
                im = base_im.resize((442, 960))
                album_y = next((y for _, y, t in obs if "我的相册" in t), None)
                top_candidates = [775, 777, 779, 781]
                if album_y is not None:
                    base_top = int(round(album_y * 960.0 / float(self.screen_h))) + 24
                    for t_cand in range(max(680, base_top), min(845, base_top + 72), 4):
                        if t_cand not in top_candidates:
                            top_candidates.append(t_cand)
                scores: List[float] = []
                best_tops: List[int] = []
                for k in range(4):
                    x = 110.5 * k
                    best_sc = 999.0
                    best_t = 777
                    for top in top_candidates:
                        sc = round(
                            sum(
                                ImageStat.Stat(
                                    ImageChops.difference(
                                        expected, self._vec(im.crop((round(x + 1), top, round(x + 109.5), top + 109)))
                                    )
                                ).mean
                            )
                            / 3.0,
                            2,
                        )
                        if sc < best_sc:
                            best_sc = sc
                            best_t = top
                    scores.append(best_sc)
                    best_tops.append(best_t)
                if min(scores) <= 24.0:
                    slot = scores.index(min(scores))
                    px = round((55 + 110.5 * slot) * self.screen_w / 442.0)
                    py = round((best_tops[slot] + 54.5) * self.screen_h / 960.0)
                    return (px, py, scores), ""
                self.back()
                time.sleep(0.38)
                continue
            if any(t == "首页" for _, y, t in obs if y > self._sy(2300)) and any("个人中心" in t for _, y, t in obs if y > self._sy(2300)):
                self.tap(self._sx(1090), self._sy(222))
                time.sleep(0.5)
                continue
            self.back()
            time.sleep(0.35)
            if time.monotonic() - started > 32:
                break
        return None, "album_tile_not_found"

    def atomic_image_search(
        self,
        store_img: Path,
        out_dir: Path,
        tag: str,
        max_cards: int = 2,
        sort_sales: bool = False,
    ) -> Dict[str, Any]:
        """Atomic single-photo PDD album image search with guaranteed zero album pollution."""
        if not store_img.is_file():
            return {"mode": "image", "err": f"missing_store_img:{store_img}", "blocked": False, "cands": []}
        out_dir.mkdir(parents=True, exist_ok=True)
        if not self.ensure_screen_ready():
            return {"mode": "image", "err": "screen_locked", "blocked": False, "cands": []}
        remote = f"/sdcard/DCIM/Camera/pddauto_atomic_{tag}_{int(time.time())}.jpg"
        self.run(self._adb_cmd("push", str(store_img), remote))
        self.shell("am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d", "file://" + remote)
        cands: List[Dict[str, Any]] = []
        try:
            self.go("pinduoduo://com.xunmeng.pinduoduo/search_image_capture.html")
            time.sleep(0.75)
            located, reason = self._find_verified_album_tile(store_img)
            if not located:
                return {"mode": "image", "err": reason, "blocked": reason == "blocked", "cands": []}
            px, py, _ = located
            self.tap(px, py)
            start = time.monotonic()
            view: List[Tuple[int, int, str]] = []
            ok = False
            while time.monotonic() - start < 26:
                time.sleep(0.85)
                view = self.ocr_frame()
                t = " ".join(v[2] for v in view)
                if self.is_blocked(view):
                    return {"mode": "image", "blocked": True, "cands": []}
                if "销量" in t and "价格" in t:
                    ok = True
                    break
                if ("再试一次" in t or "取消" in t) and "请对准商品或码" in t:
                    self.tap(self._sx(1115), self._sy(1164))
                    time.sleep(0.3)
                    self.tap(px, py)
            if not ok:
                return {"mode": "image", "err": "search_timeout", "blocked": False, "cands": []}
            if sort_sales:
                sbtn = next(((x, y) for x, y, t in view if t.strip() == "销量" and self._sy(350) < y < self._sy(700)), None)
                if sbtn:
                    self.tap(*sbtn)
                    time.sleep(0.85)

            seen_gids = set()
            img_pts = [
                (self._sx(300), self._sy(980)),
                (self._sx(900), self._sy(980)),
                (self._sx(300), self._sy(1850)),
                (self._sx(900), self._sy(1850)),
            ]
            for pt_idx, (cx, cy) in enumerate(img_pts):
                if len(cands) >= max_cards:
                    break
                if pt_idx > 0:
                    cur = self.ocr_frame()
                    if self.is_blocked(cur):
                        return {"mode": "image", "blocked": True, "cands": cands}
                    if not any("销量" in t for _, y, t in cur if y < self._sy(750)):
                        break
                self.tap(cx, cy)
                gid, _ = self._wait_for_card_goods_id()
                if not gid:
                    probe = self.ocr_frame()
                    if self.is_blocked(probe):
                        return {"mode": "image", "blocked": True, "cands": cands}
                    if any("销量" in t for _, y, t in probe if y < self._sy(750)):
                        continue
                    self.back()
                    time.sleep(0.42)
                    continue
                if gid in seen_gids:
                    self.back()
                    time.sleep(0.42)
                    continue
                time.sleep(0.45)
                det = self.ocr_frame()
                if self.is_blocked(det):
                    return {"mode": "image", "blocked": True, "cands": cands}
                if any("商品已售罄" in t for _, y, t in det if y < self._sy(600)):
                    self.back()
                    time.sleep(0.42)
                    continue
                seen_gids.add(gid)
                cidx = len(cands)
                hero_name = f"{tag}_c{cidx}_{gid}_hero.jpg"
                det_lines, sku_lines = self._capture_detail_and_sku(out_dir, hero_name, det=det)
                self.back()
                time.sleep(0.42)
                cands.append({
                    "idx": cidx,
                    "gid": gid,
                    "hero": str(out_dir / hero_name),
                    "detail": det_lines,
                    "sku": sku_lines,
                })
            return {"mode": "image", "blocked": False, "cands": cands}
        finally:
            # GUARANTEED ZERO ALBUM POLLUTION
            try:
                self.shell("rm", "-f", remote)
                self.shell("am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d", "file://" + remote)
            except Exception:
                pass

    def inspect_goods_skus(self, gid: str, tap_keywords: List[str], out_dir: Path, tag: str) -> Dict[str, Any]:
        """Direct deep-link to a specific goods_id and tap specific SKU keywords to verify live coupon prices."""
        out_dir.mkdir(parents=True, exist_ok=True)
        if not self.ensure_screen_ready():
            return {"gid": gid, "err": "screen_locked", "blocked": False, "snaps": []}
        self.go(f"pinduoduo://com.xunmeng.pinduoduo/goods.html?goods_id={gid}")
        time.sleep(1.25)
        det = self.ocr_frame(out_dir / f"{tag}_{gid}_det.jpg")
        if self.is_blocked(det):
            return {"gid": gid, "blocked": True}
        btn = [
            (x, y)
            for x, y, t in det
            if x >= self._sx(580)
            and y > self._sy(2310)
            and re.search(r"免拼|拼单|购买|抢购|发起|[￥¥]\s*\d", t)
            and not re.search("提交|支付|下单", t)
        ]
        if not btn:
            # Adaptive retry if detail page was still rendering
            time.sleep(0.75)
            det = self.ocr_frame(out_dir / f"{tag}_{gid}_det.jpg")
            if self.is_blocked(det):
                return {"gid": gid, "blocked": True}
            btn = [
                (x, y)
                for x, y, t in det
                if x >= self._sx(580)
                and y > self._sy(2310)
                and re.search(r"免拼|拼单|购买|抢购|发起|[￥¥]\s*\d", t)
                and not re.search("提交|支付|下单", t)
            ]
        det_lines = [t for _, y, t in det if self._sy(100) < y < self._sy(2350)]
        snaps: List[Dict[str, Any]] = []
        if btn:
            self.tap(*btn[-1])
            time.sleep(0.85)
            dr = self.ocr_frame(out_dir / f"{tag}_{gid}_sku0.jpg")
            if not self.is_spec_drawer(dr) and not self.is_blocked(dr):
                time.sleep(0.45)
                dr = self.ocr_frame(out_dir / f"{tag}_{gid}_sku0.jpg")
            if self.is_blocked(dr):
                return {"gid": gid, "blocked": True}
            snaps.append(
                {"label": "initial", "lines": [t for _, y, t in dr if self._sy(500) < y < self._sy(2450) and not ADDR_MASK_RE.search(t)]}
            )
            scrolled_dr: Optional[List[Tuple[int, int, str]]] = None
            for ti, kw in enumerate(tap_keywords):
                hit = next(((x, y, t) for x, y, t in dr if kw in t and self._sy(900) < y < self._sy(2300)), None)
                if not hit and scrolled_dr is None:
                    # Try scrolling the SKU drawer once to find below-the-fold options
                    self.swipe(self._sx(600), self._sy(2050), self._sx(600), self._sy(1250), 260)
                    time.sleep(0.38)
                    scrolled_dr = self.ocr_frame(out_dir / f"{tag}_{gid}_sku1.jpg")
                    snaps.append({
                        "label": "scrolled",
                        "lines": [t for _, y, t in scrolled_dr if self._sy(500) < y < self._sy(2450) and not ADDR_MASK_RE.search(t)],
                    })
                    dr = scrolled_dr
                    hit = next(((x, y, t) for x, y, t in dr if kw in t and self._sy(900) < y < self._sy(2300)), None)
                if hit:
                    self.tap(hit[0], hit[1])
                    time.sleep(0.75)
                    dr2 = self.ocr_frame(out_dir / f"{tag}_{gid}_tap{ti}.jpg")
                    if self.is_blocked(dr2):
                        return {"gid": gid, "blocked": True}
                    snaps.append({
                        "label": f"tap:{kw}",
                        "tapped": hit[2],
                        "lines": [t for _, y, t in dr2 if self._sy(500) < y < self._sy(2450) and not ADDR_MASK_RE.search(t)],
                    })
            self.back()
            time.sleep(0.3)
        self.back()
        return {"gid": gid, "blocked": False, "detail": det_lines[:25], "snaps": snaps}

    def _find_favorite_button(
        self, obs: List[Tuple[int, int, str]]
    ) -> Tuple[Optional[Tuple[int, int, str]], str]:
        """Locate the safe bottom-left `收藏` / `已收藏` button ONLY (x < 45% width, y > 84% height).
        NEVER matches the right-side Buy/Pay button."""
        max_x = self.screen_w * 0.45
        min_y = self.screen_h * 0.84
        not_fav_hit: Optional[Tuple[int, int, str]] = None
        for x, y, t in obs:
            if x >= max_x or y <= min_y:
                continue
            txt = t.strip()
            if txt == "已收藏" or ("已收藏" in txt and len(txt) <= 6):
                return (x, y, txt), "favorited"
            if txt == "收藏" or ("收藏" in txt and "已" not in txt and len(txt) <= 5):
                not_fav_hit = (x, y, txt)
        if not_fav_hit is not None:
            return not_fav_hit, "not_favorited"
        return None, "missing"

    def _is_goods_masked_or_sold_out(self, obs: List[Tuple[int, int, str]]) -> bool:
        """Detect PDD sold-out / deep-link soft-mask screen ('商品已售罄，推荐以下相似商品')."""
        max_y = self.screen_h * 0.45
        return any(
            ("商品已售罄" in t or "商品已下架" in t or "已售罄，推荐" in t or "推荐以下相似商品" in t)
            for _, y, t in obs
            if y < max_y
        )

    def favorite_goods(self, gid: str) -> Dict[str, Any]:
        """1-click favorite a goods_id on the native PDD App for primary `likes.html` checkout synthesis.
        Taps ONLY bottom-left `收藏` (NEVER enters Buy/Pay). Preserves pre-existing favorites (`toggled=False`)."""
        gid_s = str(gid or "").strip()
        if not gid_s.isdigit():
            return {"gid": gid_s, "ok": False, "blocked": False, "err": "invalid_gid", "already_favorited": False, "toggled": False}
        if not self.ensure_screen_ready():
            return {"gid": gid_s, "ok": False, "blocked": False, "err": "screen_locked", "already_favorited": False, "toggled": False}
        if self.current_goods_id() != gid_s:
            self.go(f"pinduoduo://com.xunmeng.pinduoduo/goods.html?goods_id={gid_s}")
            time.sleep(1.5)

        for attempt in range(3):
            obs = self.ocr_frame()
            if self.is_blocked(obs):
                return {"gid": gid_s, "ok": False, "blocked": True, "err": "blocked", "already_favorited": False, "toggled": False}
            if self._is_goods_masked_or_sold_out(obs):
                return {
                    "gid": gid_s,
                    "ok": False,
                    "blocked": False,
                    "err": "goods_sold_out_or_deeplink_masked",
                    "already_favorited": False,
                    "toggled": False,
                }
            if self.is_spec_drawer(obs):
                self.back()
                time.sleep(0.4)
                continue
            hit, state = self._find_favorite_button(obs)
            if state == "favorited":
                return {"gid": gid_s, "ok": True, "blocked": False, "already_favorited": True, "toggled": False}
            if state == "not_favorited" and hit is not None:
                self.tap(hit[0], hit[1])
                time.sleep(1.1)
                for _verify in range(2):
                    after = self.ocr_frame()
                    if self.is_blocked(after):
                        return {"gid": gid_s, "ok": False, "blocked": True, "err": "blocked", "already_favorited": False, "toggled": True}
                    if self.is_spec_drawer(after):
                        # Safety net: if PDD ever popped a spec sheet, dismiss immediately without touching Pay
                        self.back()
                        time.sleep(0.4)
                        continue
                    _, after_state = self._find_favorite_button(after)
                    if after_state == "favorited":
                        return {"gid": gid_s, "ok": True, "blocked": False, "already_favorited": False, "toggled": True}
                    time.sleep(0.65)
                return {
                    "gid": gid_s,
                    "ok": False,
                    "blocked": False,
                    "err": "favorite_toggle_unconfirmed",
                    "already_favorited": False,
                    "toggled": False,
                }
            if attempt < 2:
                time.sleep(0.75)

        return {
            "gid": gid_s,
            "ok": False,
            "blocked": False,
            "err": "favorite_button_not_found",
            "already_favorited": False,
            "toggled": False,
        }

    def unfavorite_goods(self, gid: str) -> Dict[str, Any]:
        """Remove a temporary favorite added by `favorite_goods()` so the user's favorites stay 100% clean."""
        gid_s = str(gid or "").strip()
        if not gid_s.isdigit():
            return {"gid": gid_s, "ok": False, "blocked": False, "err": "invalid_gid", "removed": False}
        if not self.ensure_screen_ready():
            return {"gid": gid_s, "ok": False, "blocked": False, "err": "screen_locked", "removed": False}
        if self.current_goods_id() != gid_s:
            self.go(f"pinduoduo://com.xunmeng.pinduoduo/goods.html?goods_id={gid_s}")
            time.sleep(1.4)

        for attempt in range(3):
            obs = self.ocr_frame()
            if self.is_blocked(obs):
                return {"gid": gid_s, "ok": False, "blocked": True, "err": "blocked", "removed": False}
            if self._is_goods_masked_or_sold_out(obs):
                return {"gid": gid_s, "ok": False, "blocked": False, "err": "goods_sold_out_or_deeplink_masked", "removed": False}
            if self.is_spec_drawer(obs):
                self.back()
                time.sleep(0.4)
                continue
            hit, state = self._find_favorite_button(obs)
            if state == "not_favorited":
                return {"gid": gid_s, "ok": True, "blocked": False, "removed": False, "already_absent": True}
            if state == "favorited" and hit is not None:
                self.tap(hit[0], hit[1])
                time.sleep(1.0)
                for _verify in range(2):
                    after = self.ocr_frame()
                    if self.is_blocked(after):
                        return {"gid": gid_s, "ok": False, "blocked": True, "err": "blocked", "removed": False}
                    if self.is_spec_drawer(after):
                        self.back()
                        time.sleep(0.4)
                        continue
                    _, after_state = self._find_favorite_button(after)
                    if after_state == "not_favorited":
                        return {"gid": gid_s, "ok": True, "blocked": False, "removed": True}
                    time.sleep(0.65)
                return {"gid": gid_s, "ok": False, "blocked": False, "err": "unfavorite_unconfirmed", "removed": False}
            if attempt < 2:
                time.sleep(0.75)

        return {"gid": gid_s, "ok": False, "blocked": False, "err": "favorite_button_not_found", "removed": False}
