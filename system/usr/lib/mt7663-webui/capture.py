#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MediaTek MT7663 / MT7668 Router Web UI - PCAP Capture Engine
Clean, unfiltered packet capture on hotspot interface `ap0` using tcpdump.

Copyright (C) 2026 Van der Decken <elsangithub@users.noreply.github.com>
Licensed under the GNU General Public License v2.0 (GPL-2.0).
"""

import io
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import tarfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

CAPTURE_DIR = Path("/var/lib/mt7663-webui/captures")
CAPTURE_IFACE = "ap0"
TCPDUMP_BIN = "/usr/bin/tcpdump"
SEGMENT_SIZE_MB = 64
SEGMENT_SIZE_BYTES = SEGMENT_SIZE_MB * 1024 * 1024
RESERVE_MIN_BYTES = 512 * 1024 * 1024
RESERVE_MAX_BYTES = 2 * 1024 * 1024 * 1024
WATCHDOG_INTERVAL_SEC = 1.0
MAX_STDERR_BYTES = 32768
MAX_DURATION_MINUTES_CAP = 10080  # 7 days safety cap for input validation

SESSION_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")

STAT_CAPTURED_RE = re.compile(r"(\d+)\s+packets?\s+captured", re.IGNORECASE)
STAT_RECEIVED_RE = re.compile(r"(\d+)\s+packets?\s+received\s+by\s+filter", re.IGNORECASE)
STAT_DROPPED_RE = re.compile(r"(\d+)\s+packets?\s+dropped\s+by\s+kernel", re.IGNORECASE)


def _resolve_tcpdump_bin(preferred=TCPDUMP_BIN):
    if preferred and os.path.isfile(preferred) and os.access(preferred, os.X_OK):
        return preferred
    found = shutil.which("tcpdump")
    if found:
        return found
    for candidate in ("/usr/bin/tcpdump", "/usr/sbin/tcpdump"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return preferred


def _read_boot_id():
    try:
        return BOOT_ID_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        return "unknown"


def _now_iso_pair():
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone()
    return now_utc.isoformat(), now_local.isoformat()


def _fsync_dir(dir_path):
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass


def _ensure_capture_dir(capture_dir=CAPTURE_DIR):
    capture_dir.mkdir(parents=True, exist_ok=True)
    if os.path.islink(capture_dir):
        raise RuntimeError("Capture directory must not be a symlink.")
    try:
        os.chmod(capture_dir, 0o700)
    except Exception:
        pass
    return capture_dir


def _is_valid_session_id(session_id):
    return isinstance(session_id, str) and bool(SESSION_ID_RE.match(session_id))


def _resolve_session_dir(session_id, capture_dir=CAPTURE_DIR):
    if not _is_valid_session_id(session_id):
        raise ValueError("Invalid session ID.")
    root_real = os.path.realpath(str(capture_dir))
    session_path = capture_dir / session_id
    if os.path.islink(session_path):
        raise ValueError("Symlink sessions are rejected.")
    session_real = os.path.realpath(str(session_path))
    if os.path.commonpath([root_real, session_real]) != root_real or session_real == root_real:
        raise ValueError("Session path escapes capture directory.")
    return Path(session_real)


def _resolve_child_file(session_dir, filename):
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        raise ValueError("Invalid filename.")
    candidate = session_dir / filename
    if os.path.islink(candidate):
        raise ValueError("Symlink files are rejected.")
    session_real = os.path.realpath(str(session_dir))
    candidate_real = os.path.realpath(str(candidate))
    if os.path.commonpath([session_real, candidate_real]) != session_real:
        raise ValueError("File path escapes session directory.")
    return Path(candidate_real)


def compute_reserve_bytes(total_bytes):
    """min(2 GiB, max(512 MiB, 10% of total filesystem))"""
    ten_pct = total_bytes // 10
    return min(RESERVE_MAX_BYTES, max(RESERVE_MIN_BYTES, ten_pct))


def get_disk_quota_info(capture_dir=CAPTURE_DIR, require_same_root=True):
    """Compute filesystem free space, system reserve, dynamic quota, and existing captures size."""
    _ensure_capture_dir(capture_dir)
    cap_stat = os.stat(capture_dir)
    root_stat = os.stat("/")
    same_fs = (cap_stat.st_dev == root_stat.st_dev)

    usage = shutil.disk_usage(str(capture_dir))
    reserve_bytes = compute_reserve_bytes(usage.total)
    available_quota = max(0, usage.free - reserve_bytes)

    total_captures_bytes = 0
    if capture_dir.exists():
        for entry in capture_dir.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if not _is_valid_session_id(entry.name):
                continue
            for f in entry.iterdir():
                if f.is_symlink() or not f.is_file():
                    continue
                try:
                    total_captures_bytes += f.stat().st_size
                except OSError:
                    pass

    return {
        "capture_dir": str(capture_dir),
        "same_as_root_fs": same_fs,
        "fs_total_bytes": usage.total,
        "fs_used_bytes": usage.used,
        "fs_free_bytes": usage.free,
        "reserve_bytes": reserve_bytes,
        "quota_bytes": available_quota,
        "min_start_bytes": reserve_bytes + SEGMENT_SIZE_BYTES,
        "total_captures_bytes": total_captures_bytes,
        "segment_size_mb": SEGMENT_SIZE_MB,
    }


def _atomic_write_json(path, payload):
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    with open(tmp_path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp_path, 0o600)
    except Exception:
        pass
    os.replace(tmp_path, path)
    _fsync_dir(path.parent)


def _read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _list_segment_files(session_dir, session_id):
    """Map tcpdump -C output files (session.pcap, session.pcap1, ...) to deterministic indices."""
    if not session_dir.exists() or os.path.islink(session_dir):
        return []
    base = "session.pcap"
    pattern = re.compile(r"^session\.pcap(\d*)$")
    matched = []
    for entry in session_dir.iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        m = pattern.match(entry.name)
        if not m:
            continue
        suffix = m.group(1)
        index = 0 if suffix == "" else int(suffix)
        try:
            size = entry.stat().st_size
        except OSError:
            size = 0
        matched.append((index, entry.name, size))
    matched.sort(key=lambda item: item[0])
    return [
        {
            "index": idx,
            "filename": fname,
            "download_name": f"capture-{session_id}-segment-{idx:03d}.pcap",
            "size_bytes": size,
        }
        for idx, fname, size in matched
    ]


def _parse_tcpdump_stats(stderr_text):
    stats = {
        "packets_captured": None,
        "packets_received_by_filter": None,
        "packets_dropped_by_kernel": None,
    }
    if not stderr_text:
        return stats
    m_cap = STAT_CAPTURED_RE.search(stderr_text)
    if m_cap:
        stats["packets_captured"] = int(m_cap.group(1))
    m_rcv = STAT_RECEIVED_RE.search(stderr_text)
    if m_rcv:
        stats["packets_received_by_filter"] = int(m_rcv.group(1))
    m_drp = STAT_DROPPED_RE.search(stderr_text)
    if m_drp:
        stats["packets_dropped_by_kernel"] = int(m_drp.group(1))
    return stats


def _pid_is_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _iface_is_up(iface=CAPTURE_IFACE):
    oper_path = Path(f"/sys/class/net/{iface}/operstate")
    flags_path = Path(f"/sys/class/net/{iface}/flags")
    if not oper_path.exists() and not flags_path.exists():
        return False, "missing"
    try:
        flags = int(flags_path.read_text(encoding="utf-8").strip(), 16)
        if not (flags & 0x1):  # IFF_UP
            return False, "down"
    except Exception:
        pass
    try:
        oper = oper_path.read_text(encoding="utf-8").strip()
    except Exception:
        oper = "unknown"
    return True, oper


class CaptureManager:
    """Thread-safe manager for a single active tcpdump capture session on ap0."""

    def __init__(self, capture_dir=CAPTURE_DIR, tcpdump_bin=TCPDUMP_BIN, iface=CAPTURE_IFACE):
        self.capture_dir = Path(capture_dir)
        self.tcpdump_bin = tcpdump_bin
        self.iface = iface
        self._lock = threading.RLock()
        self._proc = None
        self._stderr_chunks = []
        self._stderr_bytes = 0
        self._stderr_thread = None
        self._watchdog_thread = None
        self._stop_event = threading.Event()
        self._active_session_id = None
        self._active_start_mono = None
        self._active_max_duration_sec = None
        self._requested_stop_reason = None
        try:
            self.reconcile_sessions()
        except Exception:
            pass

    def _stderr_reader(self, pipe):
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                if self._stderr_bytes < MAX_STDERR_BYTES:
                    keep = chunk[: MAX_STDERR_BYTES - self._stderr_bytes]
                    self._stderr_chunks.append(keep)
                    self._stderr_bytes += len(keep)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def reconcile_sessions(self):
        """Mark stale `running` sessions from previous boot/process as `interrupted`."""
        _ensure_capture_dir(self.capture_dir)
        current_boot_id = _read_boot_id()
        with self._lock:
            for entry in self.capture_dir.iterdir():
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if not _is_valid_session_id(entry.name):
                    continue
                meta_path = entry / "metadata.json"
                if not meta_path.exists() or os.path.islink(meta_path):
                    continue
                try:
                    meta = _read_json(meta_path)
                except Exception:
                    continue
                if meta.get("status") == "running":
                    if entry.name == self._active_session_id and self._proc is not None:
                        continue
                    same_boot = (meta.get("boot_id") == current_boot_id)
                    pid = meta.get("pid")
                    if (not same_boot) or (not _pid_is_alive(pid)):
                        end_utc, end_local = _now_iso_pair()
                        segments = _list_segment_files(entry, entry.name)
                        meta["status"] = "interrupted"
                        meta["stop_reason"] = "interrupted"
                        meta["ended_at_utc"] = end_utc
                        meta["ended_at_local"] = end_local
                        meta["last_segment_may_be_incomplete"] = True
                        meta["segments"] = segments
                        meta["total_size_bytes"] = sum(s["size_bytes"] for s in segments)
                        meta["segment_count"] = len(segments)
                        try:
                            _atomic_write_json(meta_path, meta)
                        except Exception:
                            pass

    def _build_tcpdump_cmd(self, output_prefix):
        # Strictly fixed argv list — no shell, no BPF filter, no user input.
        tcpdump_bin = _resolve_tcpdump_bin(self.tcpdump_bin)
        return [
            tcpdump_bin,
            "-i", self.iface,
            "-nn",
            "-s", "0",
            "-B", "16384",
            "-U",
            "-C", str(SEGMENT_SIZE_MB),
            "-Z", "root",
            "-w", str(output_prefix),
        ]

    def _chmod_session_files(self, session_dir):
        if not session_dir.exists():
            return
        for f in session_dir.iterdir():
            if f.is_symlink() or not f.is_file():
                continue
            try:
                os.chmod(f, 0o600)
            except Exception:
                pass

    def _finalize_locked(self, exit_code, reason, forced_kill=False):
        session_id = self._active_session_id
        if not session_id:
            return None
        session_dir = self.capture_dir / session_id
        meta_path = session_dir / "metadata.json"
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2.0)
        stderr_text = b"".join(self._stderr_chunks).decode("utf-8", errors="replace").strip()
        stats = _parse_tcpdump_stats(stderr_text)
        segments = _list_segment_files(session_dir, session_id)
        total_bytes = sum(s["size_bytes"] for s in segments)
        end_utc, end_local = _now_iso_pair()
        duration_sec = 0
        if self._active_start_mono is not None:
            duration_sec = max(0, int(time.monotonic() - self._active_start_mono))

        self._chmod_session_files(session_dir)

        try:
            meta = _read_json(meta_path)
        except Exception:
            meta = {"session_id": session_id, "interface": self.iface}

        if reason == "error":
            final_status = "failed"
        elif forced_kill or reason == "interrupted":
            final_status = "interrupted"
        else:
            final_status = "stopped"

        meta.update({
            "status": final_status,
            "stop_reason": reason,
            "forced_kill": forced_kill,
            "last_segment_may_be_incomplete": bool(forced_kill or reason in ("interrupted", "error")),
            "ended_at_utc": end_utc,
            "ended_at_local": end_local,
            "duration_sec": duration_sec,
            "exit_code": exit_code,
            "segments": segments,
            "segment_count": len(segments),
            "total_size_bytes": total_bytes,
            "stats": stats,
        })
        if stderr_text and final_status == "failed":
            meta["stderr_tail"] = stderr_text[-500:]
        try:
            _atomic_write_json(meta_path, meta)
        except Exception:
            pass

        self._proc = None
        self._stderr_chunks = []
        self._stderr_bytes = 0
        self._stderr_thread = None
        self._active_session_id = None
        self._active_start_mono = None
        self._active_max_duration_sec = None
        self._requested_stop_reason = None
        self._stop_event.set()
        return meta

    def _terminate_proc(self, proc):
        forced_kill = False
        if proc.poll() is not None:
            return proc.returncode, forced_kill
        try:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=8.0)
            return proc.returncode, forced_kill
        except subprocess.TimeoutExpired:
            pass
        except ProcessLookupError:
            return proc.poll(), forced_kill

        try:
            proc.terminate()
            proc.wait(timeout=3.0)
            return proc.returncode, forced_kill
        except subprocess.TimeoutExpired:
            pass
        except ProcessLookupError:
            return proc.poll(), forced_kill

        forced_kill = True
        try:
            proc.kill()
            proc.wait(timeout=3.0)
        except Exception:
            pass
        return proc.poll(), forced_kill

    def _watchdog_loop(self):
        while not self._stop_event.wait(WATCHDOG_INTERVAL_SEC):
            stop_reason = None
            with self._lock:
                proc = self._proc
                if proc is None:
                    return
                if proc.poll() is not None:
                    reason = self._requested_stop_reason
                    if not reason:
                        reason = "error" if (proc.returncode not in (0, -signal.SIGINT)) else "stopped"
                    self._finalize_locked(proc.returncode, reason, forced_kill=False)
                    return

                # Check duration limit
                if self._active_max_duration_sec and self._active_start_mono is not None:
                    elapsed = time.monotonic() - self._active_start_mono
                    if elapsed >= self._active_max_duration_sec:
                        stop_reason = "duration_limit"

                # Check root filesystem free space reserve margin
                if not stop_reason:
                    try:
                        usage = shutil.disk_usage(str(self.capture_dir))
                        reserve = compute_reserve_bytes(usage.total)
                        if usage.free <= reserve + SEGMENT_SIZE_BYTES:
                            stop_reason = "disk_reserve"
                    except Exception:
                        pass

                if stop_reason:
                    self._requested_stop_reason = stop_reason
                    target_proc = self._proc
                else:
                    target_proc = None

            if stop_reason and target_proc is not None:
                rc, forced = self._terminate_proc(target_proc)
                with self._lock:
                    if self._proc is target_proc:
                        self._finalize_locked(rc, stop_reason, forced_kill=forced)
                return

    def start(self, hotspot_running, is_default_admin_pass, is_default_hotspot_pass=False,
              client_count=0, max_duration_minutes=None):
        """Run preflight checks and start a clean unfiltered tcpdump session."""
        if is_default_admin_pass:
            return False, 403, "Default admin password is still active. Change Web UI admin password before starting capture. (Password admin masih bawaan. Ganti password Web UI terlebih dahulu.)"

        tcpdump_bin = _resolve_tcpdump_bin(self.tcpdump_bin)
        if not os.path.isfile(tcpdump_bin) or not os.access(tcpdump_bin, os.X_OK):
            return False, 400, f"tcpdump not found (checked {self.tcpdump_bin} and PATH). Install tcpdump package first."

        if not hotspot_running:
            return False, 400, "Hotspot is not running. Start the hotspot before capturing. (Hotspot belum aktif.)"

        iface_ok, iface_state = _iface_is_up(self.iface)
        if not iface_ok:
            return False, 400, f"Interface {self.iface} is not available or down ({iface_state})."

        max_duration_sec = None
        if max_duration_minutes not in (None, "", 0, "0"):
            try:
                mins = int(max_duration_minutes)
            except (ValueError, TypeError):
                return False, 400, "Invalid max duration value (minutes)."
            if mins < 1 or mins > MAX_DURATION_MINUTES_CAP:
                return False, 400, f"Max duration must be between 1 and {MAX_DURATION_MINUTES_CAP} minutes."
            max_duration_sec = mins * 60

        try:
            quota = get_disk_quota_info(self.capture_dir)
        except Exception as e:
            return False, 500, f"Capture directory error: {e}"

        if not quota["same_as_root_fs"]:
            return False, 400, "Capture directory is not on the root filesystem (/)."

        if quota["fs_free_bytes"] < quota["min_start_bytes"]:
            return False, 400, (
                "Insufficient free disk space for system reserve plus one 64 MB segment. "
                "(Ruang bebas tidak cukup untuk cadangan sistem + minimal 1 segmen 64 MB.)"
            )

        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return False, 409, "A capture session is already running. (Sesi capture sedang berjalan.)"

            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            session_id = f"{stamp}-{secrets.token_hex(3)}"
            session_dir = _resolve_session_dir(session_id, self.capture_dir)
            session_dir.mkdir(parents=True, exist_ok=False)
            os.chmod(session_dir, 0o700)

            output_prefix = session_dir / "session.pcap"
            cmd = self._build_tcpdump_cmd(output_prefix)

            start_utc, start_local = _now_iso_pair()
            meta = {
                "session_id": session_id,
                "interface": self.iface,
                "status": "running",
                "stop_reason": None,
                "started_at_utc": start_utc,
                "started_at_local": start_local,
                "ended_at_utc": None,
                "ended_at_local": None,
                "duration_sec": 0,
                "max_duration_minutes": (max_duration_sec // 60) if max_duration_sec else None,
                "boot_id": _read_boot_id(),
                "pid": None,
                "quota_at_start_bytes": quota["quota_bytes"],
                "reserve_at_start_bytes": quota["reserve_bytes"],
                "fs_free_at_start_bytes": quota["fs_free_bytes"],
                "segment_size_mb": SEGMENT_SIZE_MB,
                "client_count_at_start": client_count,
                "default_hotspot_password_warning": bool(is_default_hotspot_pass),
                "forced_kill": False,
                "last_segment_may_be_incomplete": False,
                "segments": [],
                "segment_count": 0,
                "total_size_bytes": 0,
                "stats": {
                    "packets_captured": None,
                    "packets_received_by_filter": None,
                    "packets_dropped_by_kernel": None,
                },
                "exit_code": None,
            }

            self._stderr_chunks = []
            self._stderr_bytes = 0
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    close_fds=True,
                )
            except Exception as e:
                shutil.rmtree(session_dir, ignore_errors=True)
                return False, 500, f"Failed to start tcpdump: {e}"

            meta["pid"] = proc.pid
            _atomic_write_json(session_dir / "metadata.json", meta)

            self._proc = proc
            self._active_session_id = session_id
            self._active_start_mono = time.monotonic()
            self._active_max_duration_sec = max_duration_sec
            self._requested_stop_reason = None
            self._stop_event.clear()

            self._stderr_thread = threading.Thread(
                target=self._stderr_reader, args=(proc.stderr,), daemon=True
            )
            self._stderr_thread.start()

            # Brief health check so immediate tcpdump failures surface right away
            time.sleep(0.35)
            if proc.poll() is not None:
                final_meta = self._finalize_locked(proc.returncode, "error", forced_kill=False)
                err_tail = (final_meta or {}).get("stderr_tail", "")
                return False, 500, f"tcpdump exited immediately (code {proc.returncode}). {err_tail}".strip()

            self._chmod_session_files(session_dir)

            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop, daemon=True
            )
            self._watchdog_thread.start()

        warnings = []
        if is_default_hotspot_pass:
            warnings.append("Hotspot still uses default password (password123). Nearby devices may join and pollute the capture.")
        if client_count > 1:
            warnings.append(f"{client_count} clients are connected to ap0. All hotspot client traffic will be captured.")

        return True, 200, {
            "session_id": session_id,
            "metadata": meta,
            "warnings": warnings,
        }

    def stop(self, reason="manual"):
        with self._lock:
            proc = self._proc
            if proc is None:
                return False, 409, "No capture session is currently running."
            self._requested_stop_reason = reason
        rc, forced = self._terminate_proc(proc)
        with self._lock:
            if self._proc is proc:
                meta = self._finalize_locked(rc, reason, forced_kill=forced)
            else:
                meta = None
        return True, 200, meta

    def get_status(self, client_count=0, hotspot_running=False, is_default_admin_pass=False,
                   is_default_hotspot_pass=False):
        try:
            quota = get_disk_quota_info(self.capture_dir)
        except Exception as e:
            quota = {
                "capture_dir": str(self.capture_dir),
                "same_as_root_fs": False,
                "fs_total_bytes": 0,
                "fs_used_bytes": 0,
                "fs_free_bytes": 0,
                "reserve_bytes": 0,
                "quota_bytes": 0,
                "min_start_bytes": SEGMENT_SIZE_BYTES,
                "total_captures_bytes": 0,
                "segment_size_mb": SEGMENT_SIZE_MB,
                "error": str(e),
            }

        iface_ok, iface_state = _iface_is_up(self.iface)
        tcpdump_bin = _resolve_tcpdump_bin(self.tcpdump_bin)
        tcpdump_ok = os.path.isfile(tcpdump_bin) and os.access(tcpdump_bin, os.X_OK)

        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            active_id = self._active_session_id if running else None
            duration_sec = 0
            max_dur_min = None
            active_size = 0
            active_segments = 0
            if running and active_id:
                if self._active_start_mono is not None:
                    duration_sec = max(0, int(time.monotonic() - self._active_start_mono))
                if self._active_max_duration_sec:
                    max_dur_min = self._active_max_duration_sec // 60
                segs = _list_segment_files(self.capture_dir / active_id, active_id)
                active_segments = len(segs)
                active_size = sum(s["size_bytes"] for s in segs)

        warnings = []
        warning_codes = []
        if is_default_admin_pass:
            warnings.append("Web UI admin password is still default. Change it before starting capture.")
            warning_codes.append({"code": "default_admin_pass"})
        if is_default_hotspot_pass:
            warnings.append("Hotspot password is still default (password123). Nearby devices may join and pollute the capture.")
            warning_codes.append({"code": "default_hotspot_pass"})
        if client_count > 1:
            warnings.append(f"{client_count} clients are currently connected to ap0. All traffic on ap0 will be recorded.")
            warning_codes.append({"code": "multi_client", "count": client_count})

        return {
            "running": running,
            "active_session_id": active_id,
            "interface": self.iface,
            "interface_up": iface_ok,
            "interface_state": iface_state,
            "hotspot_running": hotspot_running,
            "tcpdump_available": tcpdump_ok,
            "duration_sec": duration_sec,
            "max_duration_minutes": max_dur_min,
            "active_size_bytes": active_size,
            "active_segment_count": active_segments,
            "client_count": client_count,
            "default_admin_password": is_default_admin_pass,
            "default_hotspot_password": is_default_hotspot_pass,
            "warnings": warnings,
            "warning_codes": warning_codes,
            "storage": quota,
        }

    def list_sessions(self):
        self.reconcile_sessions()
        sessions = []
        with self._lock:
            active_id = self._active_session_id if (self._proc is not None and self._proc.poll() is None) else None
            for entry in sorted(self.capture_dir.iterdir(), key=lambda p: p.name, reverse=True):
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if not _is_valid_session_id(entry.name):
                    continue
                meta_path = entry / "metadata.json"
                if not meta_path.exists() or os.path.islink(meta_path):
                    continue
                try:
                    meta = _read_json(meta_path)
                except Exception:
                    continue
                segments = _list_segment_files(entry, entry.name)
                meta["segments"] = segments
                meta["segment_count"] = len(segments)
                meta["total_size_bytes"] = sum(s["size_bytes"] for s in segments)
                meta["is_active"] = (entry.name == active_id)
                if entry.name == active_id and self._active_start_mono is not None:
                    meta["duration_sec"] = max(0, int(time.monotonic() - self._active_start_mono))
                sessions.append(meta)
        return sessions

    def get_segment_file(self, session_id, segment_idx):
        session_dir = _resolve_session_dir(session_id, self.capture_dir)
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise RuntimeError("Downloads are blocked while a capture session is running.")
        if not session_dir.exists():
            raise FileNotFoundError("Session not found.")
        try:
            idx = int(segment_idx)
        except (ValueError, TypeError):
            raise ValueError("Invalid segment index.")
        segments = _list_segment_files(session_dir, session_id)
        for seg in segments:
            if seg["index"] == idx:
                path = _resolve_child_file(session_dir, seg["filename"])
                return path, seg["download_name"], seg["size_bytes"]
        raise FileNotFoundError("Segment not found.")

    def get_metadata_file(self, session_id):
        session_dir = _resolve_session_dir(session_id, self.capture_dir)
        if not session_dir.exists():
            raise FileNotFoundError("Session not found.")
        meta_path = _resolve_child_file(session_dir, "metadata.json")
        if not meta_path.exists():
            raise FileNotFoundError("Metadata not found.")
        return meta_path, f"capture-{session_id}-metadata.json"

    def stream_session_tar(self, session_id):
        """Yield an uncompressed POSIX tar archive on-the-fly with zero temporary disk usage."""
        session_dir = _resolve_session_dir(session_id, self.capture_dir)
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise RuntimeError("Downloads are blocked while a capture session is running.")
        if not session_dir.exists():
            raise FileNotFoundError("Session not found.")

        segments = _list_segment_files(session_dir, session_id)
        items = []
        meta_path = _resolve_child_file(session_dir, "metadata.json")
        if meta_path.exists():
            items.append((meta_path, f"capture-{session_id}/metadata.json", meta_path.stat().st_size))
        for seg in segments:
            seg_path = _resolve_child_file(session_dir, seg["filename"])
            if seg_path.exists():
                items.append((seg_path, f"capture-{session_id}/{seg['download_name']}", seg["size_bytes"]))

        if not items:
            raise FileNotFoundError("No files found in session.")

        def _gen():
            for file_path, arc_name, file_size in items:
                ti = tarfile.TarInfo(name=arc_name)
                ti.size = file_size
                ti.mode = 0o600
                try:
                    ti.mtime = int(file_path.stat().st_mtime)
                except OSError:
                    ti.mtime = int(time.time())
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                header = ti.tobuf(tarfile.USTAR_FORMAT)
                yield header
                remaining = file_size
                with open(file_path, "rb") as f:
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk
                if remaining > 0:
                    yield b"\x00" * remaining
                pad = (-file_size) % 512
                if pad:
                    yield b"\x00" * pad
            yield b"\x00" * 1024

        archive_name = f"capture-{session_id}.tar"
        return archive_name, _gen()

    def delete_session(self, session_id):
        session_dir = _resolve_session_dir(session_id, self.capture_dir)
        with self._lock:
            if session_id == self._active_session_id and self._proc is not None and self._proc.poll() is None:
                return False, 409, "Cannot delete a running capture session. Stop it first."
            if not session_dir.exists():
                return False, 404, "Session not found."
            shutil.rmtree(session_dir)
            _fsync_dir(self.capture_dir)
        return True, 200, "Session deleted successfully."
