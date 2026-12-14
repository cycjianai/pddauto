#!/usr/bin/env python3
"""OS-level exclusive channel mutexes (1688 / PDD) & explicit risk-halt markers.

Guarantees:
1. Only ONE process on this machine can drive the shared 1688 Chrome tab or shared
   Pinduoduo Android device / H5 session at any instant, even if multiple sessions exist.
2. Uses POSIX `fcntl.flock` on persistent inode lockfiles (never unlinked), so any crash
   or SIGKILL releases the kernel lock instantaneously with zero stale-lock risk.
3. Records explicit `.risk_halt.json` markers whenever a script exits on CAPTCHA/slider,
   rate-limit ('网络繁忙'), auth expiry, or phone lockscreen so auto-resume NEVER waits out
   or retries a CAPTCHA/anti-bot challenge.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple


RISK_HALT_FILENAME = ".risk_halt.json"


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def get_lock_dir() -> Path:
    env_dir = os.environ.get("PDDAUTO_LOCK_DIR", "").strip()
    if env_dir:
        p = Path(env_dir).expanduser().resolve()
    else:
        here = Path(__file__).resolve()
        # .../<workspace>/.agents/skills/procurement-sourcing/scripts/lib/channel_lock.py
        if len(here.parents) >= 6 and (here.parents[5] / ".pddauto_runs").is_dir():
            p = here.parents[5] / ".pddauto_runs" / ".locks"
        elif len(here.parents) >= 6:
            p = here.parents[5] / ".pddauto_runs" / ".locks"
        else:
            p = Path.home() / ".gemini/antigravity/sidecar_data/yuandian-procurement-watcher/data/locks"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _lock_file_path(channel: str) -> Path:
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in str(channel).strip().lower())
    if not safe:
        safe = "default"
    return get_lock_dir() / f"channel_{safe}.lock"


def _read_holder_meta(path: Path) -> Dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore").strip()
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def is_channel_locked(channel: str) -> Tuple[bool, Dict[str, Any]]:
    """Non-blocking probe: returns `(True, holder_meta)` if another live process holds the lock."""
    path = _lock_file_path(channel)
    if not path.exists():
        return False, {}
    fh = path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True, _read_holder_meta(path)
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        return False, {}
    finally:
        try:
            fh.close()
        except OSError:
            pass


@contextlib.contextmanager
def acquire_channel_lock(
    channel: str,
    owner: str = "",
    timeout_seconds: Optional[float] = None,
    poll_interval: float = 0.25,
    quiet: bool = False,
) -> Iterator[Path]:
    """Acquire an exclusive OS-level lock for `channel` ('1688' or 'pdd') until exit."""
    if os.environ.get("PDDAUTO_DISABLE_CHANNEL_LOCK") == "1":
        yield _lock_file_path(channel)
        return

    path = _lock_file_path(channel)
    fh = path.open("a+", encoding="utf-8")
    acquired = False
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            holder = _read_holder_meta(path)
            if not quiet:
                print(
                    f"[CHANNEL_LOCK] Waiting for '{channel}' channel lock "
                    f"(held by pid={holder.get('pid', '?')} owner={holder.get('owner', '?')})...",
                    flush=True,
                )
            if timeout_seconds is None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                acquired = True
            else:
                deadline = time.monotonic() + max(0.0, float(timeout_seconds))
                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            holder = _read_holder_meta(path)
                            raise TimeoutError(
                                f"Timed out after {timeout_seconds}s waiting for '{channel}' channel lock "
                                f"(held by pid={holder.get('pid', '?')} owner={holder.get('owner', '?')})"
                            )
                        time.sleep(max(0.05, float(poll_interval)))

        meta = {
            "channel": channel,
            "pid": os.getpid(),
            "owner": owner,
            "acquired_at": _now_iso(),
        }
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps(meta, ensure_ascii=False))
            fh.flush()
        except OSError:
            pass

        yield path
    finally:
        if acquired:
            try:
                fh.seek(0)
                fh.truncate()
                fh.flush()
            except OSError:
                pass
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


def write_risk_halt_marker(
    workdir: Optional[Path],
    channel: str,
    reason: str,
    exit_code: int,
    detail: str = "",
) -> Optional[Path]:
    """Persist an explicit risk/CAPTCHA/auth/phone-lock halt marker inside `workdir`."""
    if not workdir:
        return None
    try:
        wd = Path(workdir).resolve()
        wd.mkdir(parents=True, exist_ok=True)
        marker = wd / RISK_HALT_FILENAME
        payload = {
            "channel": str(channel),
            "reason": str(reason),
            "exit_code": int(exit_code),
            "detail": str(detail or "")[:400],
            "halted_at": _now_iso(),
            "pid": os.getpid(),
        }
        tmp = marker.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(marker)
        return marker
    except OSError:
        return None


def clear_risk_halt_marker(workdir: Optional[Path], channel: Optional[str] = None) -> None:
    """Clear risk halt marker only after a subsequent live run succeeds cleanly."""
    if not workdir:
        return
    try:
        marker = Path(workdir).resolve() / RISK_HALT_FILENAME
        if not marker.is_file():
            return
        if channel:
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("channel") and str(data["channel"]) != str(channel):
                    return
            except Exception:
                pass
        marker.unlink(missing_ok=True)
    except OSError:
        pass


def read_risk_halt_marker(workdir: Optional[Path]) -> Optional[Dict[str, Any]]:
    if not workdir:
        return None
    try:
        marker = Path(workdir).resolve() / RISK_HALT_FILENAME
        if not marker.is_file():
            return None
        data = json.loads(marker.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None
