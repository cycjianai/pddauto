#!/usr/bin/env python3
"""Multi-device Android pure-Wi-Fi fleet manager & smart job sharder for pddauto (v4.3.0).

Capabilities:
  1. `status`: Unified health check across all connected Android phones & tablets:
       - Detects default ADB (5037) AND any secondary macOS ADB server ports (e.g. 5038)
         that may exclusively claim a newly plugged-in USB device.
       - Discovers wireless debugging endpoints via `adb mdns services` (handles port rotation
         on Xiaomi/MIUI/HyperOS after reboot).
       - Probes screen resolution (auto-classifies phone vs portrait tablet e.g. 1440x2304),
         lock state (`deviceLocked`), active foreground app privacy guard (flags WeChat calls /
         video / dialer so automation never hijacks a device the user is actively using),
         Pinduoduo installation, and live `step2_pdd_search.py` worker occupancy.
       - Merges optional gitignored `local_fleet.json` metadata (friendly alias, shipping
         province such as remote-freight test accounts, brand notes, recommended delays).
  2. `wifi-enable`: One-command USB -> pure-Wi-Fi (`tcpip 5555`) cutover that handles both
       default 5037 and secondary ADB server ports (e.g. 5038), reads `wlan0` IP, and connects
       all devices cleanly onto default port 5037 so cables can be unplugged.
  3. `split`: Smart multi-device job sharder with zero overlap:
       - `inspect-sku`: groups by `gid` (same-product variants stay on one device), skips tags
         already having valid `snaps > 0` in `<workdir>/pdd_inspect/`, and caps each shard at
         `--max-inspect-per-device` (default 100) to avoid PDD's ~150-item detail soft-block.
       - `smart-kw`: groups by normalized `kw` so in-batch `[DEDUP]` 0.0s reuse stays 100%
         intact inside each device shard.
       - `img`: optionally deduplicates by `spuid` / store image before balanced sharding.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SKILL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FLEET_CONFIG = SKILL_ROOT / "local_fleet.json"

# Foreground packages/activities indicating the human user is actively using the device.
USER_BUSY_PATTERNS = (
    "com.tencent.mm",          # WeChat (calls, video, chats)
    "com.tencent.mobileqq",    # QQ
    "com.ss.android.ugc.aweme",  # Douyin
    "tv.danmaku.bili",         # Bilibili
    "com.android.incallui",    # Phone call
    "com.android.dialer",
    "com.xingin.xhs",          # Xiaohongshu
    "com.tencent.wemeet",      # Tencent Meeting
    "com.ss.android.lark",     # Feishu
    "com.alibaba.android.rimet",  # DingTalk
)


def classify_form_factor(width: int, height: int) -> str:
    """Classify Android device as tablet vs phone from physical portrait resolution."""
    if width <= 0 or height <= 0:
        return "unknown"
    short_side, long_side = sorted((width, height))
    ratio = long_side / float(short_side)
    # Typical phones: 2.05..2.30 (e.g. 1216x2640=2.17, 1440x3200=2.22).
    # Portrait Android tablets (e.g. iQOO Pad Pro 8.8" 1440x2304=1.60): < 1.85.
    return "tablet" if ratio < 1.85 else "phone"


def is_user_actively_using(current_focus: str) -> bool:
    """Return True if the foreground window indicates an active human app (e.g. WeChat call)."""
    focus = (current_focus or "").strip()
    if not focus:
        return False
    if "com.xunmeng.pinduoduo" in focus:
        return False
    return any(pat in focus for pat in USER_BUSY_PATTERNS)


def _norm_kw(kw: str) -> str:
    return re.sub(r"\s+", " ", (kw or "").strip().lower())


def _run_cmd(cmd: Sequence[str], timeout: float = 8.0) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except FileNotFoundError:
        return 127, "", f"not found: {cmd[0]}"


def detect_adb_server_ports() -> List[int]:
    """Detect all running local ADB server TCP ports (typically [5037], or [5037, 5038] on macOS)."""
    ports: Set[int] = {5037}
    rc, out, _ = _run_cmd(["ps", "aux"], timeout=4.0)
    if rc == 0:
        for line in out.splitlines():
            if "adb" in line and "fork-server" in line:
                m = re.search(r"tcp:(\d+)", line)
                if m:
                    ports.add(int(m.group(1)))
    return sorted(ports)


def parse_adb_devices_output(text: str) -> List[Dict[str, str]]:
    """Parse `adb devices -l` output into structured records."""
    rows: List[Dict[str, str]] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("List of devices") or s.startswith("*"):
            continue
        parts = s.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta: Dict[str, str] = {"serial": serial, "state": state}
        for tok in parts[2:]:
            if ":" in tok:
                k, v = tok.split(":", 1)
                meta[k] = v
        meta["transport"] = "wifi" if re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", serial) else "usb"
        rows.append(meta)
    return rows


def list_adb_devices(port: int = 5037) -> List[Dict[str, str]]:
    cmd = ["adb", "-P", str(port), "devices", "-l"] if port != 5037 else ["adb", "devices", "-l"]
    rc, out, _ = _run_cmd(cmd, timeout=5.0)
    if rc != 0:
        return []
    devs = parse_adb_devices_output(out)
    for d in devs:
        d["adb_port"] = str(port)
    return devs


def list_mdns_services(port: int = 5037) -> List[Dict[str, str]]:
    cmd = ["adb", "-P", str(port), "mdns", "services"] if port != 5037 else ["adb", "mdns", "services"]
    rc, out, _ = _run_cmd(cmd, timeout=5.0)
    if rc != 0:
        return []
    res: List[Dict[str, str]] = []
    seen: Set[Tuple[str, str]] = set()
    for line in out.splitlines():
        s = line.strip()
        if not s or s.startswith("List of"):
            continue
        parts = s.split()
        if len(parts) >= 3:
            key = (parts[0], parts[2])
            if key not in seen:
                seen.add(key)
                res.append({"service": parts[0], "type": parts[1], "endpoint": parts[2]})
    return res


def detect_running_pdd_workers() -> Dict[str, Dict[str, Any]]:
    """Map `--device <serial>` -> running step2_pdd_search.py process info."""
    active: Dict[str, Dict[str, Any]] = {}
    rc, out, _ = _run_cmd(["ps", "aux"], timeout=4.0)
    if rc != 0:
        return active
    for line in out.splitlines():
        if "step2_pdd_search.py" not in line or "grep" in line:
            continue
        parts = line.split(None, 10)
        if len(parts) < 11:
            continue
        pid = parts[1]
        cmdline = parts[10]
        m_dev = re.search(r"--device\s+(\S+)", cmdline)
        m_mode = re.search(r"--mode\s+(\S+)", cmdline)
        m_jobs = re.search(r"--jobs-file\s+(\S+)", cmdline)
        dev = m_dev.group(1) if m_dev else "default"
        active[dev] = {
            "pid": int(pid),
            "mode": m_mode.group(1) if m_mode else "",
            "jobs_file": Path(m_jobs.group(1)).name if m_jobs else "",
        }
    return active


def probe_device_details(serial: str, port: int = 5037) -> Dict[str, Any]:
    """Read-only probe of model, resolution, lock state, foreground app, and PDD package."""
    base = ["adb", "-P", str(port), "-s", serial] if port != 5037 else ["adb", "-s", serial]
    script = (
        "echo MODEL=$(getprop ro.product.model); "
        "echo BRAND=$(getprop ro.product.manufacturer); "
        "echo ANDROID=$(getprop ro.build.version.release); "
        "echo WM=$(wm size | tail -n 1); "
        "echo IP=$(ip route | awk '/wlan0/ {for(i=1;i<=NF;i++) if($i==\"src\") print $(i+1)}' | head -n 1); "
        "echo PDD=$(pm path com.xunmeng.pinduoduo 2>/dev/null | head -n 1); "
        "echo LOCKED=$(dumpsys trust | grep -o 'deviceLocked=[01]' | head -n 1); "
        "echo WAKE=$(dumpsys power | grep -o 'mWakefulness=[A-Za-z]*' | head -n 1); "
        "echo FOCUS=$(dumpsys window | grep -E 'mCurrentFocus=' | head -n 1)"
    )
    rc, out, err = _run_cmd(base + ["shell", script], timeout=8.0)
    info: Dict[str, Any] = {
        "probe_ok": rc == 0,
        "probe_err": err.strip() if rc != 0 else "",
    }
    if rc != 0:
        return info

    kv: Dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    width, height = 0, 0
    m_wm = re.search(r"(\d+)x(\d+)", kv.get("WM", ""))
    if m_wm:
        width, height = int(m_wm.group(1)), int(m_wm.group(2))

    focus = kv.get("FOCUS", "")
    locked = kv.get("LOCKED", "") == "deviceLocked=1"
    user_busy = is_user_actively_using(focus)
    info.update(
        {
            "model": kv.get("MODEL", ""),
            "brand": kv.get("BRAND", ""),
            "android_version": kv.get("ANDROID", ""),
            "width": width,
            "height": height,
            "form_factor": classify_form_factor(width, height),
            "wifi_ip": kv.get("IP", ""),
            "pdd_installed": ("base.apk" in kv.get("PDD", "") or "com.xunmeng.pinduoduo" in kv.get("PDD", "")),
            "device_locked": locked,
            "wakefulness": kv.get("WAKE", "").replace("mWakefulness=", ""),
            "current_focus": focus,
            "user_busy": user_busy,
        }
    )
    return info


def load_fleet_config(path: Optional[Path]) -> Dict[str, Any]:
    cfg_path = path or DEFAULT_FLEET_CONFIG
    if cfg_path and cfg_path.is_file():
        try:
            return json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _match_profile(
    dev: Dict[str, Any],
    profiles: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    serial = dev.get("serial", "")
    model = (dev.get("model") or "").lower()
    wifi_ip = dev.get("wifi_ip") or (serial.split(":")[0] if ":" in serial else "")
    for p in profiles:
        if serial and serial in (p.get("wifi_endpoint", ""), p.get("usb_serial", "")):
            return p
        if wifi_ip and p.get("wifi_ip") and wifi_ip == p.get("wifi_ip"):
            return p
        if model and p.get("model") and model == str(p["model"]).lower():
            return p
    return None


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_fleet_config(Path(args.config) if args.config else None)
    profiles = cfg.get("devices") if isinstance(cfg.get("devices"), list) else []
    ports = detect_adb_server_ports()
    workers = detect_running_pdd_workers()
    mdns = list_mdns_services(5037)

    primary_devs = list_adb_devices(5037)
    secondary_usb_warnings: List[Dict[str, Any]] = []
    for p in ports:
        if p == 5037:
            continue
        for d in list_adb_devices(p):
            if d["transport"] == "usb":
                secondary_usb_warnings.append(
                    {
                        "adb_port": p,
                        "serial": d["serial"],
                        "state": d["state"],
                        "model": d.get("model", ""),
                        "hint": f"USB device claimed by secondary adb server port {p}; run `pdd_fleet.py wifi-enable` to cut over to Wi-Fi on default port 5037.",
                    }
                )

    enriched: List[Dict[str, Any]] = []
    for d in primary_devs:
        entry = dict(d)
        if d["state"] == "device":
            entry.update(probe_device_details(d["serial"], port=5037))
        else:
            entry["probe_ok"] = False
            entry["device_locked"] = None
            entry["user_busy"] = False
        prof = _match_profile(entry, profiles)
        if prof:
            entry["alias"] = prof.get("alias", "")
            entry["shipping_region"] = prof.get("shipping_region", "")
            entry["preferred_modes"] = prof.get("preferred_modes", [])
            entry["recommended_delay"] = prof.get("recommended_delay", [6.0, 10.0])
            entry["max_inspect_per_batch"] = prof.get("max_inspect_per_batch", 100)
            entry["notes"] = prof.get("notes", "")
        worker = workers.get(d["serial"])
        entry["active_worker"] = worker
        entry["ready_for_new_job"] = bool(
            d["state"] == "device"
            and entry.get("probe_ok")
            and entry.get("pdd_installed")
            and not entry.get("device_locked")
            and not entry.get("user_busy")
            and worker is None
        )
        enriched.append(entry)

    # Check if any configured profile is currently offline
    online_serials = {e["serial"] for e in enriched}
    online_models = {(e.get("model") or "").lower() for e in enriched if e.get("model")}
    offline_profiles = []
    for p in profiles:
        ep = p.get("wifi_endpoint", "")
        usb = p.get("usb_serial", "")
        mdl = str(p.get("model") or "").lower()
        if ep not in online_serials and usb not in online_serials and (not mdl or mdl not in online_models):
            offline_profiles.append(
                {
                    "alias": p.get("alias", ""),
                    "model": p.get("model", ""),
                    "last_wifi_endpoint": ep,
                    "reconnect_hint": p.get("reconnect_hint", "Reconnect Wi-Fi or toggle Wireless Debugging"),
                }
            )

    payload = {
        "adb_server_ports": ports,
        "devices": enriched,
        "ready_idle_devices": [e["serial"] for e in enriched if e["ready_for_new_job"]],
        "offline_configured_devices": offline_profiles,
        "secondary_adb_usb_claims": secondary_usb_warnings,
        "mdns_services": mdns,
        "config_loaded": bool(cfg),
    }

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"ADB servers detected: {ports} | Fleet config loaded: {payload['config_loaded']}")
        for e in enriched:
            alias = e.get("alias") or e.get("model") or e["serial"]
            ff = e.get("form_factor", "?")
            res = f"{e.get('width', 0)}x{e.get('height', 0)}"
            region = f" region={e['shipping_region']}" if e.get("shipping_region") else ""
            w = e.get("active_worker")
            w_str = f"BUSY(pid={w['pid']} {w['mode']})" if w else ("USER_ACTIVE" if e.get("user_busy") else ("LOCKED" if e.get("device_locked") else ("READY" if e["ready_for_new_job"] else e["state"])))
            print(f"  - [{w_str}] {alias} ({e['serial']}, {ff} {res}{region})")
        if offline_profiles:
            print("Offline configured devices:")
            for op in offline_profiles:
                print(f"  - [OFFLINE] {op['alias']} ({op['model']}) -> {op['reconnect_hint']}")
        if secondary_usb_warnings:
            print("Secondary ADB server USB claims:")
            for sw in secondary_usb_warnings:
                print(f"  - port {sw['adb_port']}: {sw['serial']} ({sw['model']}) -> {sw['hint']}")
    return 0


def cmd_wifi_enable(args: argparse.Namespace) -> int:
    """Enable tcpip 5555 on any USB-attached device (scanning port 5037 + secondary ports) and connect on 5037."""
    ports = detect_adb_server_ports()
    target_port = 5037
    target_serial = args.serial
    found = None

    for p in ports:
        for d in list_adb_devices(p):
            if d["transport"] != "usb":
                continue
            if target_serial and d["serial"] != target_serial:
                continue
            if d["state"] == "device":
                found = (p, d)
                break
        if found:
            break

    if not found:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "no_authorized_usb_device_found",
                    "checked_adb_ports": ports,
                    "hint": "Ensure USB debugging is ON (vivo/iQOO: select '管理文件'; Xiaomi: enable 'USB调试(安全设置)') and tap Allow on device screen.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    src_port, dev = found
    serial = dev["serial"]
    base = ["adb", "-P", str(src_port), "-s", serial] if src_port != 5037 else ["adb", "-s", serial]

    rc_ip, out_ip, _ = _run_cmd(
        base + ["shell", "ip route | awk '/wlan0/ {for(i=1;i<=NF;i++) if($i==\"src\") print $(i+1)}' | head -n 1"],
        timeout=6.0,
    )
    wifi_ip = out_ip.strip()
    if rc_ip != 0 or not re.match(r"^\d+\.\d+\.\d+\.\d+$", wifi_ip):
        print(json.dumps({"ok": False, "serial": serial, "error": "wifi_ip_not_found", "raw": wifi_ip}, ensure_ascii=False))
        return 2

    tcp_port = int(args.tcp_port)
    rc_tcp, out_tcp, err_tcp = _run_cmd(base + ["tcpip", str(tcp_port)], timeout=8.0)
    time.sleep(2.0)
    endpoint = f"{wifi_ip}:{tcp_port}"
    rc_conn, out_conn, err_conn = _run_cmd(["adb", "connect", endpoint], timeout=8.0)
    devs_5037 = {d["serial"]: d["state"] for d in list_adb_devices(5037)}
    state_5037 = devs_5037.get(endpoint, "missing")

    result = {
        "ok": rc_tcp == 0 and state_5037 in ("device", "unauthorized"),
        "usb_serial": serial,
        "usb_adb_port": src_port,
        "wifi_endpoint": endpoint,
        "state_on_default_5037": state_5037,
        "needs_allow_tap_on_device": state_5037 == "unauthorized",
        "tcpip_output": (out_tcp or err_tcp).strip(),
        "connect_output": (out_conn or err_conn).strip(),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 3


def split_inspect_jobs(
    jobs: List[Dict[str, Any]],
    devices: List[str],
    done_tags: Optional[Set[str]] = None,
    max_per_device: int = 100,
) -> Dict[str, Any]:
    """Group inspect-sku jobs by gid (same-product variants stay together) and balance across devices.

    Enforces `max_per_device` (default 100) per wave so no single account hits PDD's ~150-item
    detail-page fake-sold-out soft-block ceiling. Overflow items are returned in `overflow`.
    """
    if not devices:
        raise ValueError("At least one device is required")
    done = done_tags or set()

    groups: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
    seen_tags: Set[str] = set()
    skipped_done = 0
    for idx, j in enumerate(jobs, 1):
        tag = str(j.get("tag") or f"R{j.get('row', idx)}").strip()
        if tag in done or tag in seen_tags:
            skipped_done += 1
            continue
        seen_tags.add(tag)
        gid = str(j["gid"]).strip()
        groups.setdefault(gid, []).append(j)

    shards: Dict[str, List[Dict[str, Any]]] = {d: [] for d in devices}
    overflow: List[Dict[str, Any]] = []

    for gid, items in groups.items():
        # Pick the lightest device that can fit this gid group under max_per_device
        candidates = sorted(devices, key=lambda d: (len(shards[d]), devices.index(d)))
        placed = False
        for d in candidates:
            if max_per_device <= 0 or len(shards[d]) + len(items) <= max_per_device or len(shards[d]) == 0:
                shards[d].extend(items)
                placed = True
                break
        if not placed:
            overflow.extend(items)

    return {
        "mode": "inspect-sku",
        "skipped_done": skipped_done,
        "shards": shards,
        "overflow": overflow,
    }


def split_kw_jobs(
    jobs: List[Dict[str, Any]],
    devices: List[str],
    done_rows: Optional[Set[int]] = None,
) -> Dict[str, Any]:
    """Group smart-kw jobs by normalized keyword so in-batch [DEDUP] stays intact per device."""
    if not devices:
        raise ValueError("At least one device is required")
    done = done_rows or set()

    groups: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
    seen_rows: Set[int] = set()
    skipped_done = 0
    for j in jobs:
        r = int(j["row"])
        if r in done or r in seen_rows:
            skipped_done += 1
            continue
        seen_rows.add(r)
        kkey = _norm_kw(str(j.get("kw", "")))
        groups.setdefault(kkey, []).append(j)

    shards: Dict[str, List[Dict[str, Any]]] = {d: [] for d in devices}
    for _, items in groups.items():
        target = min(devices, key=lambda d: (len(shards[d]), devices.index(d)))
        shards[target].extend(items)

    return {
        "mode": "smart-kw",
        "skipped_done": skipped_done,
        "shards": shards,
        "overflow": [],
    }


def split_img_jobs(
    jobs: List[Dict[str, Any]],
    devices: List[str],
    done_rows: Optional[Set[int]] = None,
    manifest_rows: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Optional SPU/image-dedup + balanced sharding for `--mode img`."""
    if not devices:
        raise ValueError("At least one device is required")
    done = done_rows or set()
    row_meta = {int(r["row"]): r for r in (manifest_rows or []) if "row" in r}

    groups: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
    seen_rows: Set[int] = set()
    skipped_done = 0
    for j in jobs:
        r = int(j["row"])
        if r in done or r in seen_rows:
            skipped_done += 1
            continue
        seen_rows.add(r)
        meta = row_meta.get(r, {})
        gkey = str(meta.get("spuid") or meta.get("store_img_hash") or r)
        groups.setdefault(gkey, []).append(j)

    reps: List[Dict[str, Any]] = []
    rep_groups: Dict[str, List[int]] = {}
    for _, items in groups.items():
        rep = items[0]
        reps.append(rep)
        rep_groups[str(rep["row"])] = [int(x["row"]) for x in items]

    shards: Dict[str, List[Dict[str, Any]]] = {d: [] for d in devices}
    for idx, rep in enumerate(reps):
        shards[devices[idx % len(devices)]].append(rep)

    return {
        "mode": "img",
        "skipped_done": skipped_done,
        "dedup_groups": rep_groups,
        "shards": shards,
        "overflow": [],
    }


def cmd_split(args: argparse.Namespace) -> int:
    jobs = json.loads(Path(args.jobs_file).read_text(encoding="utf-8"))
    devices = [d.strip() for d in args.devices.split(",") if d.strip()]
    if not devices:
        raise SystemExit("--devices must contain at least one device serial")

    workdir = Path(args.workdir).resolve() if args.workdir else Path(args.jobs_file).resolve().parent
    out_dir = Path(args.out_dir).resolve() if args.out_dir else workdir
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "inspect-sku":
        done_tags: Set[str] = set()
        insp_dir = workdir / "pdd_inspect"
        if insp_dir.is_dir():
            for fp in insp_dir.glob("*.json"):
                try:
                    d = json.loads(fp.read_text(encoding="utf-8"))
                    if d.get("snaps") and not d.get("blocked"):
                        done_tags.add(str(d.get("tag") or ""))
                except Exception:
                    pass
        res = split_inspect_jobs(jobs, devices, done_tags=done_tags, max_per_device=args.max_inspect_per_device)
    elif args.mode == "smart-kw":
        done_rows: Set[int] = set()
        kw_dir = workdir / "pdd_kw"
        if kw_dir.is_dir():
            for fp in kw_dir.glob("R*.json"):
                try:
                    d = json.loads(fp.read_text(encoding="utf-8"))
                    if d.get("cands") and not d.get("blocked"):
                        done_rows.add(int(fp.stem.lstrip("R")))
                except Exception:
                    pass
        res = split_kw_jobs(jobs, devices, done_rows=done_rows)
    else:
        done_rows = set()
        img_dir = workdir / "pdd_img"
        if img_dir.is_dir():
            for fp in img_dir.glob("R*.json"):
                try:
                    d = json.loads(fp.read_text(encoding="utf-8"))
                    if d.get("cands") and not d.get("blocked"):
                        done_rows.add(int(fp.stem.lstrip("R")))
                except Exception:
                    pass
        manifest_rows = None
        mf = workdir / "manifest.json"
        if mf.is_file():
            manifest_rows = json.loads(mf.read_text(encoding="utf-8")).get("rows")
        res = split_img_jobs(jobs, devices, done_rows=done_rows, manifest_rows=manifest_rows)

    written: Dict[str, Any] = {}
    prefix = args.prefix or f"pdd_{args.mode.replace('-', '_')}_shard"
    for dev, shard_jobs in res["shards"].items():
        safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", dev).strip("_")
        out_p = out_dir / f"{prefix}_{safe}.json"
        out_p.write_text(json.dumps(shard_jobs, ensure_ascii=False, indent=2), encoding="utf-8")
        written[dev] = {"file": str(out_p), "count": len(shard_jobs)}

    overflow_file = None
    if res["overflow"]:
        ov_p = out_dir / f"{prefix}_wave2_overflow.json"
        ov_p.write_text(json.dumps(res["overflow"], ensure_ascii=False, indent=2), encoding="utf-8")
        overflow_file = str(ov_p)

    summary = {
        "mode": res["mode"],
        "skipped_done": res["skipped_done"],
        "written": written,
        "overflow_count": len(res["overflow"]),
        "overflow_file": overflow_file,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


# =============================================================================
# Dynamic Rolling Work-Stealing Pool (v4.4.0)
# =============================================================================
# Instead of statically splitting 1,000 items into fixed huge buckets (where fast
# devices finish early and sit idle while slower or captcha-hit devices lag),
# all pending jobs across 1+ orders sit in a single file-locked pool. Each online
# device continuously grabs small micro-batches (~15 items), runs them at full
# speed, and immediately steals the next micro-batch upon completion. If any
# device hits a captcha or soft-cooldown, its unfinished items are returned to
# the pool immediately so the remaining healthy devices keep running nonstop.


def _job_item_key(mode: str, item: Dict[str, Any]) -> str:
    if mode == "inspect-sku":
        tag = str(item.get("tag") or f"R{item.get('row', '')}").strip()
        gid = str(item.get("gid") or "").strip()
        return f"{tag}_{gid}"
    return f"R{item.get('row')}"


def _is_job_done_on_disk(mode: str, workdir: Path, item: Dict[str, Any]) -> bool:
    if mode == "inspect-sku":
        tag = str(item.get("tag") or f"R{item.get('row', '')}").strip()
        gid = str(item.get("gid") or "").strip()
        fp = workdir / "pdd_inspect" / f"{tag}_{gid}.json"
        if not fp.is_file():
            return False
        try:
            d = json.loads(fp.read_text(encoding="utf-8"))
            return bool(d.get("snaps")) and not d.get("blocked")
        except Exception:
            return False
    sub = "pdd_kw" if mode == "smart-kw" else "pdd_img"
    fp = workdir / sub / f"R{item['row']}.json"
    if not fp.is_file():
        return False
    try:
        d = json.loads(fp.read_text(encoding="utf-8"))
        return bool(d.get("cands")) and not d.get("blocked")
    except Exception:
        return False


def build_pool_groups(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Build atomic work groups (gid-grouped for inspect-sku, kw-grouped for smart-kw, 1-per-rep for img).

    Each entry in `entries` has: `{"mode": ..., "workdir": ..., "jobs": [...]}`.
    """
    groups: List[Dict[str, Any]] = []
    seq = 0
    for ent in entries:
        mode = str(ent["mode"])
        wd = str(Path(ent["workdir"]).resolve())
        wd_p = Path(wd)
        jobs = list(ent.get("jobs") or [])

        grouped: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
        for j in jobs:
            if _is_job_done_on_disk(mode, wd_p, j):
                continue
            if mode == "inspect-sku":
                gk = f"gid:{str(j['gid']).strip()}"
            elif mode == "smart-kw":
                gk = f"kw:{_norm_kw(str(j.get('kw', '')))}"
            else:
                gk = f"row:{j['row']}"
            grouped.setdefault(gk, []).append(j)

        for gk, g_jobs in grouped.items():
            seq += 1
            groups.append(
                {
                    "id": f"G{seq:05d}",
                    "mode": mode,
                    "workdir": wd,
                    "group_key": gk,
                    "jobs": g_jobs,
                    "status": "pending",
                    "leased_by": "",
                    "attempts": 0,
                }
            )
    return groups


class PoolStore:
    """File-locked atomic work-stealing queue shared across concurrent device workers."""

    def __init__(self, pool_path: Path) -> None:
        self.pool_path = Path(pool_path).resolve()
        self.lock_path = self.pool_path.with_suffix(self.pool_path.suffix + ".lock")
        self.pool_path.parent.mkdir(parents=True, exist_ok=True)

    def _with_lock(self, fn):
        with open(self.lock_path, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                data = json.loads(self.pool_path.read_text(encoding="utf-8")) if self.pool_path.is_file() else {"groups": []}
                result, changed = fn(data)
                if changed:
                    tmp = self.pool_path.with_name(f".{self.pool_path.name}.{os.getpid()}.tmp")
                    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                    tmp.replace(self.pool_path)
                return result
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def init_groups(self, groups: List[Dict[str, Any]]) -> int:
        def _op(data):
            data["groups"] = groups
            data["created_at"] = time.time()
            return len(groups), True
        return self._with_lock(_op)

    def claim_chunk(
        self,
        device: str,
        chunk_size: int,
        allowed_modes: Sequence[str],
        max_items_for_mode: Optional[Dict[str, int]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically lease up to `chunk_size` items of one (mode, workdir) for `device`."""
        allowed = [m for m in allowed_modes]
        caps = max_items_for_mode or {}

        def _op(data):
            groups = data.get("groups") or []
            # Pick first pending group whose mode is allowed (priority follows allowed_modes order)
            chosen_mode = None
            chosen_wd = None
            for m in allowed:
                if m in caps and caps[m] <= 0:
                    continue
                for g in groups:
                    if g.get("status") == "pending" and g.get("mode") == m:
                        chosen_mode = m
                        chosen_wd = g.get("workdir")
                        break
                if chosen_mode:
                    break
            if not chosen_mode:
                return None, False

            limit = max(1, int(chunk_size))
            if chosen_mode in caps:
                limit = min(limit, max(1, int(caps[chosen_mode])))

            leased_ids: List[str] = []
            leased_jobs: List[Dict[str, Any]] = []
            for g in groups:
                if g.get("status") != "pending":
                    continue
                if g.get("mode") != chosen_mode or g.get("workdir") != chosen_wd:
                    continue
                g_jobs = g.get("jobs") or []
                if leased_jobs and len(leased_jobs) + len(g_jobs) > limit:
                    continue
                g["status"] = "leased"
                g["leased_by"] = device
                g["attempts"] = int(g.get("attempts", 0)) + 1
                leased_ids.append(g["id"])
                leased_jobs.extend(g_jobs)
                if len(leased_jobs) >= limit:
                    break

            if not leased_ids:
                return None, False
            return {
                "mode": chosen_mode,
                "workdir": chosen_wd,
                "group_ids": leased_ids,
                "jobs": leased_jobs,
            }, True

        return self._with_lock(_op)

    def settle_chunk(
        self,
        device: str,
        group_ids: Sequence[str],
        done_keys: Set[str],
        requeue_unfinished: bool = True,
    ) -> Dict[str, int]:
        """Mark finished items done; return any unfinished items back to pending for other devices."""
        gid_set = set(group_ids)

        def _op(data):
            done_g, requeued_g, remaining_items = 0, 0, 0
            for g in data.get("groups") or []:
                if g.get("id") not in gid_set:
                    continue
                mode = g["mode"]
                rem = [j for j in (g.get("jobs") or []) if _job_item_key(mode, j) not in done_keys]
                if not rem:
                    g["status"] = "done"
                    g["leased_by"] = device
                    done_g += 1
                elif requeue_unfinished:
                    g["jobs"] = rem
                    g["status"] = "pending"
                    g["leased_by"] = ""
                    requeued_g += 1
                    remaining_items += len(rem)
                else:
                    g["jobs"] = rem
                    g["status"] = "failed"
                    remaining_items += len(rem)
            return {"done_groups": done_g, "requeued_groups": requeued_g, "remaining_items": remaining_items}, True

        return self._with_lock(_op)

    def summary(self) -> Dict[str, int]:
        def _op(data):
            counts = {"pending_groups": 0, "leased_groups": 0, "done_groups": 0, "failed_groups": 0, "pending_items": 0, "done_items": 0}
            for g in data.get("groups") or []:
                st = g.get("status", "pending")
                n = len(g.get("jobs") or [])
                if st == "pending":
                    counts["pending_groups"] += 1
                    counts["pending_items"] += n
                elif st == "leased":
                    counts["leased_groups"] += 1
                elif st == "done":
                    counts["done_groups"] += 1
                    counts["done_items"] += n
                else:
                    counts["failed_groups"] += 1
            return counts, False
        return self._with_lock(_op)


def _run_pool_device_worker(
    store: PoolStore,
    device: str,
    chunk_size: int,
    allowed_modes: List[str],
    max_inspect_per_device: int,
    delay_min: float,
    delay_max: float,
    log_dir: Path,
    results_out: Dict[str, Any],
) -> None:
    safe_dev = re.sub(r"[^a-zA-Z0-9_-]+", "_", device).strip("_")
    step2_script = Path(__file__).resolve().parent / "step2_pdd_search.py"
    modes = list(allowed_modes)
    inspect_used = 0
    total_done = 0
    chunks_run = 0
    halt_reason = "completed"

    while modes:
        caps: Dict[str, int] = {}
        if "inspect-sku" in modes and max_inspect_per_device > 0:
            rem_cap = max_inspect_per_device - inspect_used
            if rem_cap <= 0:
                modes.remove("inspect-sku")
                print(f"[POOL:{device}] Reached safe inspect-sku cap ({max_inspect_per_device}); switching to remaining modes {modes}", flush=True)
                continue
            caps["inspect-sku"] = rem_cap

        chunk = store.claim_chunk(device, chunk_size=chunk_size, allowed_modes=modes, max_items_for_mode=caps)
        if not chunk:
            break

        mode = chunk["mode"]
        wd = Path(chunk["workdir"])
        jobs = chunk["jobs"]
        chunks_run += 1
        chunk_file = log_dir / f".pool_chunk_{safe_dev}_{chunks_run}.json"
        chunk_file.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8")

        d_min = delay_min if mode != "smart-kw" else max(delay_min, 7.0)
        d_max = max(d_min, delay_max if mode != "smart-kw" else max(delay_max, 11.0))
        cmd = [
            sys.executable,
            str(step2_script),
            "--workdir", str(wd),
            "--mode", mode,
            "--jobs-file", str(chunk_file),
            "--delay-min", str(d_min),
            "--delay-max", str(d_max),
            "--device", device,
        ]
        print(f"[POOL:{device}] Claimed chunk #{chunks_run}: mode={mode} items={len(jobs)} workdir={wd.name}", flush=True)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        (log_dir / f"pool_{safe_dev}.log").open("a", encoding="utf-8").write(
            f"\n=== CHUNK #{chunks_run} mode={mode} items={len(jobs)} rc={proc.returncode} ===\n{combined}"
        )

        # Verify on disk which items actually succeeded
        done_keys = {_job_item_key(mode, j) for j in jobs if _is_job_done_on_disk(mode, wd, j)}
        total_done += len(done_keys)
        if mode == "inspect-sku":
            inspect_used += len(done_keys)

        if proc.returncode == 0:
            # Mark all items in chunk done (including genuinely empty/sold-out single items)
            all_keys = {_job_item_key(mode, j) for j in jobs}
            store.settle_chunk(device, chunk["group_ids"], done_keys=all_keys, requeue_unfinished=False)
            print(f"[POOL:{device}] Finished chunk #{chunks_run} ({len(done_keys)}/{len(jobs)} ok; total_done={total_done})", flush=True)
        else:
            # Return ALL unfinished items immediately to the shared pool so other devices steal them!
            settled = store.settle_chunk(device, chunk["group_ids"], done_keys=done_keys, requeue_unfinished=True)
            if "DETAIL_RATE_LIMITED_HALT" in combined and mode == "inspect-sku":
                modes = [m for m in modes if m != "inspect-sku"]
                print(
                    f"[POOL:{device}] Hit inspect-sku detail soft-block; requeued {settled['remaining_items']} items "
                    f"for peer devices and rotating to {modes}!",
                    flush=True,
                )
                continue
            if "SEARCH_COOLDOWN_HALT" in combined:
                modes = [m for m in modes if m != mode]
                print(
                    f"[POOL:{device}] Hit {mode} soft-cooldown; requeued {settled['remaining_items']} items "
                    f"for peer devices and rotating to {modes}!",
                    flush=True,
                )
                continue
            halt_reason = f"rc={proc.returncode} ({'captcha_or_risk' if proc.returncode == 9 else ('screen_locked' if proc.returncode == 8 else 'error')})"
            print(
                f"[POOL:{device}] HALTED ({halt_reason}); requeued {settled['remaining_items']} unfinished items "
                f"back to shared pool so peer devices keep running!",
                flush=True,
            )
            break

    results_out[device] = {
        "chunks_run": chunks_run,
        "total_done": total_done,
        "inspect_used": inspect_used,
        "status": halt_reason,
    }


def cmd_run_pool(args: argparse.Namespace) -> int:
    pool_path = Path(args.pool_file).resolve()
    store = PoolStore(pool_path)
    devices = [d.strip() for d in args.devices.split(",") if d.strip()]
    if not devices:
        raise SystemExit("--devices must contain at least one ADB serial")

    allowed_modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    log_dir = Path(args.log_dir).resolve() if args.log_dir else pool_path.parent
    log_dir.mkdir(parents=True, exist_ok=True)

    results: Dict[str, Any] = {}
    threads: List[threading.Thread] = []
    for dev in devices:
        t = threading.Thread(
            target=_run_pool_device_worker,
            args=(
                store,
                dev,
                int(args.chunk_size),
                allowed_modes,
                int(args.max_inspect_per_device),
                float(args.delay_min),
                float(args.delay_max),
                log_dir,
                results,
            ),
            daemon=False,
        )
        t.start()
        threads.append(t)

    for t in threads:
        t.join()

    final = {
        "pool_summary": store.summary(),
        "devices": results,
    }
    print("POOL_RUN_SUMMARY=" + json.dumps(final, ensure_ascii=False), flush=True)
    return 0 if final["pool_summary"]["pending_items"] == 0 else 9


def main() -> int:
    ap = argparse.ArgumentParser(description="pddauto v4.4 multi-device Android pure-Wi-Fi fleet manager & dynamic work-stealing pool")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Check all connected & configured Android devices, locks, privacy guard & active workers")
    p_st.add_argument("--config", default=None, help="Optional path to local_fleet.json")
    p_st.add_argument("--json", action="store_true", help="Output structured JSON")
    p_st.set_defaults(func=cmd_status)

    p_wf = sub.add_parser("wifi-enable", help="Switch a USB-attached Android device (5037 or secondary port) to pure Wi-Fi tcpip 5555 on port 5037")
    p_wf.add_argument("--serial", default=None, help="Optional specific USB serial")
    p_wf.add_argument("--tcp-port", type=int, default=5555, help="Wi-Fi ADB TCP port (default 5555)")
    p_wf.set_defaults(func=cmd_wifi_enable)

    p_sp = sub.add_parser("split", help="Smart multi-device job sharder (gid-grouped inspect-sku, kw-grouped smart-kw, spu-dedup img)")
    p_sp.add_argument("--mode", required=True, choices=["inspect-sku", "smart-kw", "img"])
    p_sp.add_argument("--jobs-file", required=True, help="Input master jobs JSON")
    p_sp.add_argument("--devices", required=True, help="Comma-separated ADB device serials")
    p_sp.add_argument("--workdir", default=None, help="Order workdir for auto-skipping already completed items")
    p_sp.add_argument("--out-dir", default=None, help="Output directory for shard JSONs")
    p_sp.add_argument("--prefix", default=None, help="Output filename prefix")
    p_sp.add_argument("--max-inspect-per-device", type=int, default=100, help="[inspect-sku] Max jobs per device wave to avoid ~150-item detail soft-block (default 100)")
    p_sp.set_defaults(func=cmd_split)

    p_rp = sub.add_parser("run-pool", help="Run a dynamic rolling work-stealing pool across all devices (fast devices auto-take more chunks; captcha/soft-block auto-requeues for peer devices)")
    p_rp.add_argument("--pool-file", required=True, help="Shared pool JSON created with build_pool_groups")
    p_rp.add_argument("--devices", required=True, help="Comma-separated ADB device serials")
    p_rp.add_argument("--modes", default="inspect-sku,smart-kw,img", help="Comma-separated mode priority order (default: inspect-sku,smart-kw,img)")
    p_rp.add_argument("--chunk-size", type=int, default=15, help="Micro-batch items per grab (default 15)")
    p_rp.add_argument("--max-inspect-per-device", type=int, default=100, help="Safe per-device inspect-sku cap before auto-rotating to smart-kw/img (default 100)")
    p_rp.add_argument("--delay-min", type=float, default=6.0, help="Minimum inter-item sleep seconds")
    p_rp.add_argument("--delay-max", type=float, default=9.5, help="Maximum inter-item sleep seconds")
    p_rp.add_argument("--log-dir", default=None, help="Directory for per-device pool logs")
    p_rp.set_defaults(func=cmd_run_pool)

    args = ap.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
