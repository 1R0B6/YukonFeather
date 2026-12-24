#!/usr/bin/env python3
"""
utils.py
Shared runtime lifecycle events, interruptible sleep, file ownership helper,
USB-first / Desktop-fallback log directory resolver, CSV/key-value parsing,
timestamp formatting, dew point fallback math, and boot-time AST-based module
version compatibility checking.

Version: V0.1.1.3
"""

from __future__ import annotations

import ast
import json
import logging
import math
import os
import pwd
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from config import (
    BASE_VERSION,
    FILENAME_USE_LOCAL_TIME,
    USB_AUTO_MOUNT,
    USB_DISK_SYSTEM_MOUNTS,
    USB_EFI_PARTTYPES,
    USB_LOG_ENABLED,
    USB_LOG_SUBDIR,
    USB_MIN_FREE_BYTES,
    USB_PROBE_FILENAME,
    USB_ROOT_MOUNT_POINT,
    USB_SKIP_FSTYPES,
    USB_SYSTEM_MOUNTS,
    UTC_RE,
)

__version__ = "0.1.1.3"
VERSION_TAG = "V0.1.1.3"

log = logging.getLogger("feather_logger")

_VERSION_RE = re.compile(r"^[Vv]?(\d+(?:\.\d+)*)$")

# ---------------------------------------------------------------------------
# Global Runtime Lifecycle Events
# ---------------------------------------------------------------------------
shutdown_requested = threading.Event()     # OS halt requested (Sleepy Pi 2 BCM 24 HIGH or UI)
ui_shutdown_requested = threading.Event()  # OS halt specifically confirmed from HUD
restart_requested = threading.Event()      # Clean exit expecting systemd Restart=always
ui_stop_requested = threading.Event()      # Explicit HUD STOP button / window close
stop_requested = threading.Event()         # Clean exit without OS halt (e.g. SIGTERM)
crash_requested = threading.Event()        # Fatal exception cleanup


def request_os_shutdown(source: str = "ui") -> None:
    """Marks an OS shutdown request from either the HUD ('ui') or Sleepy Pi 2."""
    if source == "ui":
        ui_shutdown_requested.set()
    shutdown_requested.set()


def is_os_shutdown_requested() -> bool:
    return shutdown_requested.is_set() or ui_shutdown_requested.is_set()


def is_stopping() -> bool:
    return (
        shutdown_requested.is_set()
        or ui_shutdown_requested.is_set()
        or restart_requested.is_set()
        or ui_stop_requested.is_set()
        or stop_requested.is_set()
        or crash_requested.is_set()
    )


def handle_os_signal(signum, _frame) -> None:
    log.info("Received signal %d — stopping logger cleanly.", signum)
    stop_requested.set()


def sleep_interruptible(seconds: float, abort_event: Optional[threading.Event] = None) -> bool:
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        if is_stopping() or (abort_event is not None and abort_event.is_set()):
            return True
        time.sleep(min(0.1, deadline - time.monotonic()))
    return is_stopping() or (abort_event is not None and abort_event.is_set())


# ---------------------------------------------------------------------------
# Filesystem & USB-First Log Destination Helpers
# ---------------------------------------------------------------------------
def chown_for_sudo_user(path: Path) -> None:
    if os.geteuid() != 0:
        return
    sudo_user = os.environ.get("SUDO_USER")
    if not sudo_user:
        return
    try:
        pw = pwd.getpwnam(sudo_user)
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except (KeyError, OSError):
        pass


def unique_path(directory: Path, stem: str, ext: str = ".csv") -> Path:
    candidate = directory / f"{stem}{ext}"
    idx = 1
    while candidate.exists():
        candidate = directory / f"{stem}_{idx:02d}{ext}"
        idx += 1
    return candidate


def _extract_mountpoints(dev: dict) -> list[str]:
    if "mountpoints" in dev and isinstance(dev["mountpoints"], list):
        return [str(m) for m in dev["mountpoints"] if m]
    mp = dev.get("mountpoint")
    if mp:
        return [str(mp)]
    return []


def _subtree_has_system_mount(node: dict) -> bool:
    if any(m in USB_DISK_SYSTEM_MOUNTS for m in _extract_mountpoints(node)):
        return True
    for child in node.get("children") or []:
        if _subtree_has_system_mount(child):
            return True
    return False


def _is_writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(path).free < USB_MIN_FREE_BYTES:
            log.warning("Skipping %s — less than %d bytes free.", path, USB_MIN_FREE_BYTES)
            return False
        probe = path / USB_PROBE_FILENAME
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _lsblk_json(extra_args: tuple[str, ...] = ()) -> list[dict]:
    lsblk_bin = shutil.which("lsblk")
    if not lsblk_bin:
        return []

    cols_primary = "NAME,TYPE,TRAN,RM,RO,FSTYPE,MOUNTPOINTS,LABEL,PARTTYPE"
    cols_legacy = "NAME,TYPE,TRAN,RM,RO,FSTYPE,MOUNTPOINT,LABEL"

    for cols in (cols_primary, cols_legacy):
        cmd = [lsblk_bin, "-J", "-p", "-o", cols, *extra_args]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
        except (subprocess.SubprocessError, OSError):
            return []
        if res.returncode == 0:
            try:
                data = json.loads(res.stdout)
                return data.get("blockdevices") or []
            except (ValueError, TypeError):
                return []
        err_low = (res.stderr or "").lower()
        if "unknown column" not in err_low:
            return []
    return []


def _find_usb_storage_candidates() -> tuple[list[tuple[str, Path, str]], list[tuple[str, str, str]]]:
    """
    Returns (mounted, unmounted):
      mounted   = [(dev_path, mountpoint_path, label), ...]
      unmounted = [(dev_path, fstype, label), ...]
    Never selects internal SD card (mmcblk*) or any disk containing /, /boot, or /boot/firmware.
    """
    mounted: list[tuple[str, Path, str]] = []
    unmounted: list[tuple[str, str, str]] = []

    def walk(nodes: list[dict], parent_is_usb: bool = False, skip_disk: bool = False) -> None:
        for dev in nodes:
            dev_type = (dev.get("type") or "").lower()
            dev_name = str(dev.get("name") or "")
            tran = (dev.get("tran") or "").lower()
            rm = str(dev.get("rm")).lower() in ("true", "1")
            ro = str(dev.get("ro")).lower() in ("true", "1")
            fstype = (dev.get("fstype") or "").strip().lower()
            parttype = (dev.get("parttype") or "").strip().lower()
            label = (dev.get("label") or "").strip() or Path(dev_name).name
            children = dev.get("children") or []
            mps = _extract_mountpoints(dev)

            cur_skip = skip_disk or (dev_type == "disk" and _subtree_has_system_mount(dev))
            is_usb = parent_is_usb or (tran == "usb") or (rm and dev_name.startswith("/dev/sd"))

            is_leaf_volume = (dev_type == "part") or (dev_type == "disk" and not children)
            if (
                is_leaf_volume
                and is_usb
                and not cur_skip
                and not ro
                and fstype
                and fstype not in USB_SKIP_FSTYPES
                and parttype not in USB_EFI_PARTTYPES
                and not any(m in USB_SYSTEM_MOUNTS for m in mps)
            ):
                if mps:
                    mounted.append((dev_name, Path(mps[0]), label))
                else:
                    unmounted.append((dev_name, fstype, label))

            if children:
                walk(children, parent_is_usb=is_usb, skip_disk=cur_skip)

    walk(_lsblk_json())
    return mounted, unmounted


def _try_mount_usb(dev_path: str, fstype: str) -> Optional[Path]:
    """
    Attempts to mount an attached, unmounted USB partition without requiring
    hardcoded /etc/fstab entries. Uses udisksctl first (works without sudo on
    desktop sessions), then falls back to `mount` only when running as root.
    """
    udisksctl = shutil.which("udisksctl")
    if udisksctl:
        try:
            res = subprocess.run(
                [udisksctl, "mount", "-b", dev_path, "--no-user-interaction"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0:
                refreshed = _lsblk_json((dev_path,))
                for dev in refreshed:
                    mps = _extract_mountpoints(dev)
                    if mps and not any(m in USB_SYSTEM_MOUNTS for m in mps):
                        return Path(mps[0])
            else:
                log.warning(
                    "udisksctl mount failed for %s: %s",
                    dev_path,
                    (res.stderr or res.stdout or f"exit {res.returncode}").strip(),
                )
        except (subprocess.SubprocessError, OSError) as exc:
            log.warning("udisksctl error for %s: %s", dev_path, exc)

    if os.geteuid() == 0:
        mount_bin = shutil.which("mount")
        if mount_bin:
            mp = Path(USB_ROOT_MOUNT_POINT)
            try:
                if not os.path.ismount(mp):
                    mp.mkdir(parents=True, exist_ok=True)
                    opts = ["rw", "nosuid", "nodev", "noexec"]
                    sudo_user = os.environ.get("SUDO_USER")
                    if sudo_user and fstype in ("vfat", "msdos", "exfat"):
                        try:
                            pw = pwd.getpwnam(sudo_user)
                            opts.extend([f"uid={pw.pw_uid}", f"gid={pw.pw_gid}", "umask=002"])
                        except KeyError:
                            pass
                    res = subprocess.run(
                        [mount_bin, "-o", ",".join(opts), dev_path, str(mp)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    if res.returncode == 0:
                        return mp
                    log.warning(
                        "mount failed for %s -> %s: %s",
                        dev_path,
                        mp,
                        (res.stderr or res.stdout or f"exit {res.returncode}").strip(),
                    )
            except (subprocess.SubprocessError, OSError) as exc:
                log.warning("Root mount error for %s: %s", dev_path, exc)

    return None


def resolve_log_dir(
    desktop_dir: Path,
    usb_enabled: bool = USB_LOG_ENABLED,
    usb_subdir: str = USB_LOG_SUBDIR,
    auto_mount: bool = USB_AUTO_MOUNT,
) -> tuple[Path, str, str]:
    """
    Returns (log_dir, target_kind, target_label), preferring any writable attached
    USB stick and falling back to desktop_dir if none is found or writable.
      target_kind  = "USB" | "Desktop"
      target_label = e.g. "USB (YUKON)" | "USB (sda1)" | "Desktop"
    """
    if usb_enabled:
        try:
            mounted, unmounted = _find_usb_storage_candidates()
            for dev_path, mp, label in mounted:
                target = mp / usb_subdir if usb_subdir else mp
                if _is_writable_dir(target):
                    log.info("Using mounted USB stick %s (%s) -> %s", label, dev_path, target)
                    return target, "USB", f"USB ({label})"
                log.warning("Mounted USB stick %s (%s) is not writable; checking next.", label, target)

            if auto_mount:
                for dev_path, fstype, label in unmounted:
                    log.info("Attempting to mount attached USB stick %s (%s, %s)...", label, dev_path, fstype)
                    mp = _try_mount_usb(dev_path, fstype)
                    if mp is None:
                        continue
                    target = mp / usb_subdir if usb_subdir else mp
                    if _is_writable_dir(target):
                        log.info("Mounted and selected USB stick %s (%s) -> %s", label, dev_path, target)
                        return target, "USB", f"USB ({label})"
                    log.warning("Mounted USB stick %s (%s) is not writable.", label, target)
        except Exception as exc:
            log.warning("USB detection error (%s); falling back to Desktop.", exc)

    desktop_dir.mkdir(parents=True, exist_ok=True)
    chown_for_sudo_user(desktop_dir)
    return desktop_dir, "Desktop", "Desktop"


# ---------------------------------------------------------------------------
# Module Version Inspection & Boot Compatibility Check (AST, no imports)
# ---------------------------------------------------------------------------
def parse_version_tuple(version_str: Optional[str]) -> Optional[tuple[int, ...]]:
    if not version_str:
        return None
    m = _VERSION_RE.match(version_str.strip())
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def _base_3tuple(ver_tuple: tuple[int, ...]) -> tuple[int, int, int]:
    padded = ver_tuple + (0, 0, 0)
    return (padded[0], padded[1], padded[2])


def _format_tuple(ver_tuple: tuple[int, ...]) -> str:
    return ".".join(str(x) for x in ver_tuple)


def extract_module_version(path: Path) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Safely extracts top-level string literals for __version__ and VERSION_TAG
    using ast.parse() without importing or executing the module.
    Returns (version_str, version_tag, error_msg).
    """
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(path))
    except OSError as exc:
        return None, None, f"Read error: {exc}"
    except SyntaxError as exc:
        return None, None, f"Syntax error line {exc.lineno}: {exc.msg}"

    ver_str: Optional[str] = None
    tag_str: Optional[str] = None

    for node in tree.body:
        target_names: list[str] = []
        val_node = None
        if isinstance(node, ast.Assign):
            target_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            val_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_names = [node.target.id]
            val_node = node.value

        if isinstance(val_node, ast.Constant) and isinstance(val_node.value, str):
            if "__version__" in target_names:
                ver_str = val_node.value.strip()
            if "VERSION_TAG" in target_names:
                tag_str = val_node.value.strip()

    if ver_str is None and tag_str is not None:
        m = _VERSION_RE.match(tag_str)
        if m:
            ver_str = m.group(1)

    return ver_str, tag_str, None


def check_module_versions(
    script_dir: Path,
    expected_modules: tuple[str, ...],
    main_filename: str = "feather_logger.py",
) -> dict:
    """
    Compares every expected module's __version__ against the 3-part base version
    of main_filename (e.g. feather_logger.py V0.1.1 or V0.1.1.2 -> base 0.1.1).

    Rules:
      - Valid build: module's 3-part base == main's 3-part base AND module >= base
        (so 0.1.1, 0.1.1.1, 0.1.1.2 all pass under base 0.1.1).
      - OUTDATED: module's base < main's base (e.g. 0.1.1.x when main is 0.1.2).
      - MISMATCH: module's base > main's base (e.g. 0.1.2 when main is 0.1.1).
      - MISSING / NO VER / BAD VER / ERROR: flagged for review.

    Extra *.py files in script_dir not listed in expected_modules are reported
    as status="EXTRA" for visibility without failing the build check.
    """
    main_path = script_dir / main_filename
    main_ver_str, main_tag_str, main_err = (
        extract_module_version(main_path) if main_path.is_file() else (None, None, "Main file missing")
    )
    main_tuple = parse_version_tuple(main_ver_str) or parse_version_tuple(main_tag_str)
    if main_tuple is not None:
        base_tuple = _base_3tuple(main_tuple)
        main_ver_display = _format_tuple(main_tuple)
    else:
        fallback = parse_version_tuple(BASE_VERSION) or (0, 1, 1)
        base_tuple = _base_3tuple(fallback)
        main_ver_display = main_ver_str or BASE_VERSION

    base_str = _format_tuple(base_tuple)
    expected_set = set(expected_modules)
    modules: list[dict] = []

    ok_exact = 0
    ok_mixed = 0
    flagged = 0

    for fname in expected_modules:
        fpath = script_dir / fname
        if not fpath.is_file():
            modules.append({
                "name": fname,
                "version": "—",
                "status": "MISSING",
                "ok": False,
                "note": "File not found in script directory",
            })
            flagged += 1
            continue

        ver_str, tag_str, err = extract_module_version(fpath)
        if err is not None:
            modules.append({
                "name": fname,
                "version": "ERROR",
                "status": "ERROR",
                "ok": False,
                "note": err,
            })
            flagged += 1
            continue

        v_raw = ver_str or tag_str
        if not v_raw:
            modules.append({
                "name": fname,
                "version": "—",
                "status": "NO VER",
                "ok": False,
                "note": "Missing __version__ / VERSION_TAG",
            })
            flagged += 1
            continue

        mod_tuple = parse_version_tuple(v_raw)
        if mod_tuple is None:
            modules.append({
                "name": fname,
                "version": v_raw,
                "status": "BAD VER",
                "ok": False,
                "note": f"Unparseable version: {v_raw!r}",
            })
            flagged += 1
            continue

        mod_base = _base_3tuple(mod_tuple)
        v_disp = _format_tuple(mod_tuple)

        if mod_base < base_tuple:
            modules.append({
                "name": fname,
                "version": v_disp,
                "status": "OUTDATED",
                "ok": False,
                "note": f"Below base {base_str} (update to {base_str}.x)",
            })
            flagged += 1
        elif mod_base > base_tuple:
            modules.append({
                "name": fname,
                "version": v_disp,
                "status": "MISMATCH",
                "ok": False,
                "note": f"Ahead of base {base_str} (expected {base_str}.x)",
            })
            flagged += 1
        elif main_tuple is not None and mod_tuple == main_tuple:
            modules.append({
                "name": fname,
                "version": v_disp,
                "status": "OK",
                "ok": True,
                "note": "Main entry point" if fname == main_filename else "Matches main version",
            })
            ok_exact += 1
        elif mod_tuple > base_tuple:
            modules.append({
                "name": fname,
                "version": v_disp,
                "status": "SUB-REV",
                "ok": True,
                "note": f"Valid {base_str}.x sub-rev (main is {main_ver_display})",
            })
            ok_mixed += 1
        else:
            modules.append({
                "name": fname,
                "version": v_disp,
                "status": "BASE OK",
                "ok": True,
                "note": f"At base {base_str} (main is {main_ver_display})",
            })
            ok_mixed += 1

    # Report any extra .py files sitting in the same folder
    extras: list[dict] = []
    try:
        for extra_path in sorted(script_dir.glob("*.py")):
            if extra_path.name in expected_set:
                continue
            ever, etag, eerr = extract_module_version(extra_path)
            extras.append({
                "name": extra_path.name,
                "version": ever or etag or ("ERR" if eerr else "—"),
                "status": "EXTRA",
                "ok": True,
                "note": eerr or "Extra .py in directory (not in manifest)",
            })
    except OSError:
        pass

    if main_err or main_tuple is None:
        overall_ok = False
        overall_status = "MISMATCH"
        summary = f"Main {main_filename} version unreadable ({main_err or main_ver_str}); checked vs {base_str}"
    elif flagged > 0:
        overall_ok = False
        overall_status = "MISMATCH"
        summary = f"{flagged} flagged | {ok_exact + ok_mixed}/{len(expected_modules)} valid for base {base_str}.x"
    elif ok_mixed > 0:
        overall_ok = True
        overall_status = "VALID (MIXED)"
        summary = f"Valid {base_str}.x build ({ok_exact} exact, {ok_mixed} base/sub-rev)"
    else:
        overall_ok = True
        overall_status = "VALID"
        summary = f"All {len(expected_modules)} modules match V{main_ver_display}"

    return {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "main_file": main_filename,
        "main_version": main_ver_display,
        "main_tag": main_tag_str or f"V{main_ver_display}",
        "base_version": base_str,
        "overall_ok": overall_ok,
        "overall_status": overall_status,
        "summary": summary,
        "ok_exact": ok_exact,
        "ok_mixed": ok_mixed,
        "flagged_count": flagged,
        "total_expected": len(expected_modules),
        "modules": modules,
        "extras": extras,
    }


def log_version_report(report: dict, logger: Optional[logging.Logger] = None) -> None:
    tgt = logger or log
    lvl = logging.INFO if report["overall_ok"] else logging.WARNING
    tgt.log(
        lvl,
        "Version check [%s]: %s=V%s (base %s) — %s",
        report["overall_status"],
        report["main_file"],
        report["main_version"],
        report["base_version"],
        report["summary"],
    )
    for mod in report["modules"]:
        if not mod["ok"]:
            tgt.warning("  %-10s %s = %s (%s)", mod["status"], mod["name"], mod["version"], mod["note"])
        elif mod["status"] in ("SUB-REV", "BASE OK"):
            tgt.info("  %-10s %s = %s (%s)", mod["status"], mod["name"], mod["version"], mod["note"])
    for ext in report["extras"]:
        tgt.info("  %-10s %s = %s (%s)", ext["status"], ext["name"], ext["version"], ext["note"])


# ---------------------------------------------------------------------------
# Parsing & Formatting Helpers
# ---------------------------------------------------------------------------
def parse_kv_note(note: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in note.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def parse_hex_bytes(data_hex: str) -> bytes:
    cleaned = data_hex.strip()
    if not cleaned:
        return b""
    try:
        return bytes.fromhex(cleaned)
    except ValueError:
        return b""


def ascii_printable(raw: bytes) -> str:
    return "".join(chr(b) for b in raw if 32 <= b <= 126).strip()


def try_parse_float(d: dict[str, str], key: str) -> Optional[float]:
    val = d.get(key)
    if val is None:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def try_parse_int(d: dict[str, str], key: str, base: int = 10) -> Optional[int]:
    val = d.get(key)
    if val is None:
        return None
    try:
        return int(val, base)
    except ValueError:
        return None


def parse_valid_gps_utc(note: str) -> Optional[datetime]:
    m = UTC_RE.search(note)
    if not m:
        return None
    year, month, day, hour, minute, second = (int(g) for g in m.groups())
    if not (2024 <= year <= 2079):
        return None
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        return None


def format_log_stamp(dt_utc: datetime) -> str:
    if FILENAME_USE_LOCAL_TIME:
        return dt_utc.astimezone().strftime("%Y%m%d_%H%M%S")
    return dt_utc.strftime("%Y%m%d_%H%M%SZ")


# ---------------------------------------------------------------------------
# Sensor Math
# ---------------------------------------------------------------------------
def calc_dew_point_c(temp_c: float, rh_pct: float) -> float:
    a, b = 17.625, 243.04
    rh_safe = max(0.1, min(100.0, rh_pct))
    alpha = math.log(rh_safe / 100.0) + (a * temp_c) / (b + temp_c)
    return (b * alpha) / (a - alpha)
