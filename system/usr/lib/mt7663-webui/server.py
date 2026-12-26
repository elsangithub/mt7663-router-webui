#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MediaTek MT7663 / MT7668 Router Web UI Manager
FiberHome HG680-FJ (Amlogic S905X2 / Meson G12A)
Lightweight HTTP API & Web Dashboard using Bottle.py

Copyright (C) 2026 Van der Decken <elsangithub@users.noreply.github.com>
Licensed under the GNU General Public License v2.0 (GPL-2.0).
"""

import os
import sys
import re
import json
import secrets
import subprocess
import platform
import time
import signal
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

try:
    from bottle import Bottle, request, response, static_file, ServerAdapter
except ImportError as e:
    print(f"[ERROR] Failed importing bottle in {BASE_DIR}: {e}", file=sys.stderr)
    sys.exit(1)

from urllib.parse import urlparse
from capture import CaptureManager

from wsgiref.simple_server import WSGIServer, make_server
from socketserver import ThreadingMixIn

app = Bottle()
capture_mgr = CaptureManager()

@app.post('/api/system/reboot')
def api_system_reboot():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    try:
        # Schedule reboot in 1 second to allow HTTP response to flush cleanly to browser
        subprocess.Popen(["sh", "-c", "sleep 1 && (systemctl reboot || reboot || /sbin/reboot)"])
        return {"status": "ok", "message": "STB is rebooting... (STB sedang mulai ulang)"}
    except Exception as e:
        response.status = 500
        return {"status": "error", "message": f"Failed to reboot: {e}"}


HOSTAPD_CONF = "/etc/hostapd/hostapd-mt7663.conf"
DEFAULT_CONF = "/etc/default/mt7663-hotspot"
HOSTAPD_PID = "/run/mt7663-hostapd.pid"
DNSMASQ_PID = "/run/mt7663-dnsmasq.pid"
DNSMASQ_LEASES = "/var/lib/misc/dnsmasq.leases"
HOTSPOT_SCRIPT = "/usr/sbin/mt7663-hotspot"

SESSION_FILE = "/var/lib/misc/mt7663-sessions.json"
SESSION_EXPIRY_SEC = 86400  # 24 hours

def load_sessions():
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_sessions(sessions):
    try:
        with open(SESSION_FILE, "w") as f:
            json.dump(sessions, f)
    except Exception:
        pass

# ----------------- Helper Functions -----------------

def run_cmd(cmd, timeout=15):
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)

def is_pid_running(pid_file):
    if not os.path.exists(pid_file):
        return False
    try:
        with open(pid_file, "r") as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return True
    except (ValueError, OSError):
        return False

def format_bytes(bytes_count):
    if bytes_count < 1024:
        return f"{bytes_count} B"
    elif bytes_count < 1024 * 1024:
        return f"{round(bytes_count / 1024, 1)} KB"
    elif bytes_count < 1024 * 1024 * 1024:
        return f"{round(bytes_count / (1024 * 1024), 1)} MB"
    else:
        return f"{round(bytes_count / (1024 * 1024 * 1024), 2)} GB"

# ----------------- Authentication Helpers -----------------

def get_auth_credentials():
    user = "admin"
    password = "admin"
    if os.path.exists(DEFAULT_CONF):
        with open(DEFAULT_CONF, "r") as f:
            for line in f:
                line = line.strip()
                if line.startswith("WEBUI_USER="):
                    user = line.split("=", 1)[1].strip().strip('"').strip("'")
                elif line.startswith("WEBUI_PASS="):
                    password = line.split("=", 1)[1].strip().strip('"').strip("'")
    return user, password

def _get_request_token():
    token = request.get_cookie("router_session")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
    return token

def _get_session_entry(sessions, token):
    raw = sessions.get(token)
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return {"created": float(raw), "csrf": None}
    if isinstance(raw, dict):
        return {"created": float(raw.get("created", 0)), "csrf": raw.get("csrf")}
    return None

def get_current_session():
    token = _get_request_token()
    if not token:
        return None, None
    sessions = load_sessions()
    entry = _get_session_entry(sessions, token)
    if not entry:
        return None, None
    if time.time() - entry["created"] > SESSION_EXPIRY_SEC:
        del sessions[token]
        save_sessions(sessions)
        return None, None
    if not entry.get("csrf"):
        entry["csrf"] = secrets.token_hex(24)
        sessions[token] = entry
        save_sessions(sessions)
    return token, entry

def is_authenticated():
    token, _ = get_current_session()
    return token is not None

def is_default_admin_credentials():
    user, password = get_auth_credentials()
    return (user == "admin" and password == "admin")

def is_default_hotspot_password():
    cfg = read_hostapd_config()
    if str(cfg.get("security", "")).upper() == "OPEN":
        return False
    return str(cfg.get("passphrase", "")) == "password123"

def is_open_hotspot():
    cfg = read_hostapd_config()
    return str(cfg.get("security", "")).upper() == "OPEN"

def _verify_same_origin():
    req_host = (request.headers.get("Host") or "").strip().lower()
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        parsed = urlparse(origin)
        if parsed.netloc.lower() != req_host:
            return False
        return True
    referer = (request.headers.get("Referer") or "").strip()
    if referer:
        parsed = urlparse(referer)
        if parsed.netloc.lower() != req_host:
            return False
        return True
    return True

def _verify_capture_mutation():
    _, entry = get_current_session()
    if not entry:
        response.status = 401
        return False, {"status": "error", "message": "Unauthorized. Please log in first."}
    if not _verify_same_origin():
        response.status = 403
        return False, {"status": "error", "message": "Cross-origin request rejected."}
    csrf_hdr = (request.headers.get("X-CSRF-Token") or "").strip()
    expected = str(entry.get("csrf") or "")
    if not expected or not csrf_hdr or not secrets.compare_digest(csrf_hdr, expected):
        response.status = 403
        return False, {"status": "error", "message": "Invalid or missing CSRF token."}
    return True, None

_LOGIN_FAILS = {}
LOGIN_MAX_FAILS = 5
LOGIN_LOCKOUT_SEC = 60

# ----------------- Metrics & Config Readers -----------------

def get_system_metrics():
    # Uptime
    uptime_sec = 0
    try:
        with open("/proc/uptime", "r") as f:
            uptime_sec = int(float(f.readline().split()[0]))
    except Exception:
        pass
    
    # Loadavg
    loadavg = [0.0, 0.0, 0.0]
    try:
        with open("/proc/loadavg", "r") as f:
            parts = f.readline().split()
            loadavg = [float(parts[0]), float(parts[1]), float(parts[2])]
    except Exception:
        pass

    # RAM
    ram_total = 0
    ram_avail = 0
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    ram_total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    ram_avail = int(line.split()[1]) * 1024
    except Exception:
        pass
    ram_used = ram_total - ram_avail
    ram_percent = round((ram_used / ram_total * 100), 1) if ram_total > 0 else 0

    # Temperature
    temp_c = 0.0
    for tz in ["/sys/class/thermal/thermal_zone0/temp", "/sys/class/thermal/thermal_zone1/temp"]:
        if os.path.exists(tz):
            try:
                with open(tz, "r") as f:
                    val = float(f.read().strip())
                    temp_c = round(val / 1000.0, 1) if val > 1000 else round(val, 1)
                    break
            except Exception:
                pass

    # Conntrack metrics (Request table capacity & usage)
    conntrack_count = 0
    conntrack_max = 65535
    try:
        with open("/proc/sys/net/netfilter/nf_conntrack_count", "r") as f:
            conntrack_count = int(f.read().strip())
    except Exception:
        pass
    try:
        with open("/proc/sys/net/netfilter/nf_conntrack_max", "r") as f:
            conntrack_max = int(f.read().strip())
    except Exception:
        pass
    conntrack_pct = round((conntrack_count / conntrack_max * 100), 1) if conntrack_max > 0 else 0.0

    # CPU Frequency (scaling_cur_freq in kHz)
    cpu_freq_mhz = 0
    for cpupath in ["/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", "/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq"]:
        if os.path.exists(cpupath):
            try:
                with open(cpupath, "r") as f:
                    khz = int(f.read().strip())
                    cpu_freq_mhz = int(round(khz / 1000.0))
                    break
            except Exception:
                pass

    return {
        "hostname": platform.node(),
        "kernel": platform.release(),
        "uptime_sec": uptime_sec,
        "loadavg": loadavg,
        "cpu_freq_mhz": cpu_freq_mhz,
        "ram_total_mb": round(ram_total / (1024 * 1024), 1),
        "ram_used_mb": round(ram_used / (1024 * 1024), 1),
        "ram_percent": ram_percent,
        "temperature_c": temp_c,
        "conntrack_count": conntrack_count,
        "conntrack_max": conntrack_max,
        "conntrack_percent": conntrack_pct
    }

def read_hostapd_config():
    # Load stored width and security from default config first
    d_cfg = read_default_config()
    config = {
        "ssid": "HG680_5G_VHT80",
        "channel": 36,
        "band": "5",
        "width": d_cfg.get("width", 80),
        "security": d_cfg.get("security", "WPA2-PSK"),
        "passphrase": "password123",
        "hw_mode": "a"
    }
    has_wpa = False
    key_mgmt = "WPA-PSK"
    vht_width = None
    has_ht40 = False

    if os.path.exists(HOSTAPD_CONF):
        with open(HOSTAPD_CONF, "r") as f:
            for line in f:
                line = line.strip()
                if line.startswith("ssid="):
                    config["ssid"] = line.split("=", 1)[1]
                elif line.startswith("channel="):
                    try:
                        config["channel"] = int(line.split("=", 1)[1])
                    except ValueError:
                        pass
                elif line.startswith("hw_mode="):
                    config["hw_mode"] = line.split("=", 1)[1]
                    config["band"] = "2.4" if config["hw_mode"] == "g" else "5"
                elif line.startswith("wpa_passphrase="):
                    config["passphrase"] = line.split("=", 1)[1]
                elif line.startswith("wpa="):
                    has_wpa = True
                elif line.startswith("wpa_key_mgmt="):
                    key_mgmt = line.split("=", 1)[1]
                elif line.startswith("vht_oper_chwidth="):
                    vht_width = line.split("=", 1)[1].strip()
                elif line.startswith("ht_capab="):
                    if "[HT40" in line:
                        has_ht40 = True

    # Accurately resolve bandwidth width
    if vht_width == "1":
        config["width"] = 80
    elif vht_width == "0":
        if has_ht40:
            config["width"] = 40
        else:
            config["width"] = 20

    if not has_wpa:
        config["security"] = "OPEN"
    elif "SAE" in key_mgmt and "WPA-PSK" in key_mgmt:
        config["security"] = "WPA2-WPA3"
    elif "SAE" in key_mgmt:
        config["security"] = "WPA3"
    else:
        config["security"] = "WPA2-PSK"

    return config

def read_default_config():
    config = {
        "gateway": "10.10.10.1",
        "netmask": "255.255.255.0",
        "cidr": "24",
        "dhcp_start": 10,
        "dhcp_end": 100,
        "dhcp_lease": "12h",
        "dhcp_alloc": "sequential",
        "dns_servers": "1.1.1.1,8.8.8.8",
        "mtu": 1408,
        "width": 80,
        "security": "WPA2-PSK",
        "webui_user": "admin"
    }
    if os.path.exists(DEFAULT_CONF):
        with open(DEFAULT_CONF, "r") as f:
            for line in f:
                line = line.strip()
                if line.startswith("#") or not line:
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                    v = v.strip().strip('"').strip("'")
                    if k == "AP_GATEWAY": config["gateway"] = v
                    elif k == "AP_NETMASK": config["netmask"] = v
                    elif k == "AP_CIDR": config["cidr"] = v
                    elif k == "DHCP_START":
                        try: config["dhcp_start"] = int(v)
                        except ValueError: pass
                    elif k == "DHCP_END":
                        try: config["dhcp_end"] = int(v)
                        except ValueError: pass
                    elif k == "DHCP_LEASE": config["dhcp_lease"] = v
                    elif k == "DHCP_ALLOCATION": config["dhcp_alloc"] = v.lower()
                    elif k == "DNS_SERVERS": config["dns_servers"] = v
                    elif k == "AP_MTU":
                        try: config["mtu"] = int(v)
                        except ValueError: pass
                    elif k == "AP_WIDTH":
                        try: config["width"] = int(v)
                        except ValueError: pass
                    elif k == "AP_SECURITY": config["security"] = v
                    elif k == "WEBUI_USER": config["webui_user"] = v
    return config

def save_default_config(updates=None):
    """
    Centralized, single source of truth for saving /etc/default/mt7663-hotspot.
    Guarantees that all configuration keys are strictly preserved and never dropped.
    """
    cfg = read_default_config()
    user_cred, pass_cred = get_auth_credentials()
    cfg["webui_user"] = user_cred
    cfg["webui_pass"] = pass_cred

    if updates:
        cfg.update(updates)

    content = f"""# MediaTek MT7663 Hotspot Network Configuration
# FiberHome HG680-FJ (Amlogic S905X2 / Meson G12A)

AP_GATEWAY="{cfg.get('gateway', '10.10.10.1')}"
AP_NETMASK="{cfg.get('netmask', '255.255.255.0')}"
AP_CIDR="{cfg.get('cidr', '24')}"
DHCP_START="{cfg.get('dhcp_start', 10)}"
DHCP_END="{cfg.get('dhcp_end', 100)}"
DHCP_LEASE="{cfg.get('dhcp_lease', '12h')}"
DHCP_ALLOCATION="{cfg.get('dhcp_alloc', 'sequential')}"
DNS_SERVERS="{cfg.get('dns_servers', '1.1.1.1,8.8.8.8')}"
AP_MTU="{cfg.get('mtu', 1408)}"
AP_WIDTH="{cfg.get('width', 80)}"
AP_SECURITY="{cfg.get('security', 'WPA2-PSK')}"

WEBUI_USER="{cfg.get('webui_user', 'admin')}"
WEBUI_PASS="{cfg.get('webui_pass', 'admin')}"
"""
    with open(DEFAULT_CONF, "w") as f:
        f.write(content)

def get_iptables_traffic():
    """Reads byte counts from iptables HOTSPOT_ACCT chain for per-client UP and DOWN stats"""
    traffic = {} # {ip: {"up_bytes": 0, "down_bytes": 0}}
    code, stdout, _ = run_cmd(["iptables", "-nvx", "-L", "HOTSPOT_ACCT"])
    if code != 0 or not stdout:
        return traffic

    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) >= 9 and parts[2] == "RETURN":
            try:
                byte_count = int(parts[1])
                src = parts[7]
                dst = parts[8]
                if src != "0.0.0.0/0":
                    traffic.setdefault(src, {"up_bytes": 0, "down_bytes": 0})
                    traffic[src]["up_bytes"] = byte_count
                elif dst != "0.0.0.0/0":
                    traffic.setdefault(dst, {"up_bytes": 0, "down_bytes": 0})
                    traffic[dst]["down_bytes"] = byte_count
            except (ValueError, IndexError):
                pass

    return traffic

def ensure_client_accounting(ip):
    """Ensures iptables rules exist in HOTSPOT_ACCT for this client IP"""
    run_cmd(["iptables", "-C", "HOTSPOT_ACCT", "-s", ip, "-j", "RETURN"])
    code_up, _, _ = run_cmd(["iptables", "-C", "HOTSPOT_ACCT", "-s", ip, "-j", "RETURN"])
    if code_up != 0:
        run_cmd(["iptables", "-A", "HOTSPOT_ACCT", "-s", ip, "-j", "RETURN"])
    
    code_down, _, _ = run_cmd(["iptables", "-C", "HOTSPOT_ACCT", "-d", ip, "-j", "RETURN"])
    if code_down != 0:
        run_cmd(["iptables", "-A", "HOTSPOT_ACCT", "-d", ip, "-j", "RETURN"])

DEVICE_CACHE_FILE = "/var/lib/misc/mt7663-devices.json"

def load_device_cache():
    cache = {"82:5e:a8:d0:da:a1": "Phantom"}
    if os.path.exists(DEVICE_CACHE_FILE):
        try:
            with open(DEVICE_CACHE_FILE, "r") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    cache.update(loaded)
        except Exception:
            pass
    else:
        save_device_cache(cache)
    return cache

def save_device_cache(cache):
    try:
        with open(DEVICE_CACHE_FILE, "w") as f:
            json.dump(cache, f, indent=2)
    except Exception:
        pass

def get_connected_clients():
    clients = []
    seen_macs = set()
    traffic_data = get_iptables_traffic()
    device_cache = load_device_cache()
    cache_dirty = False

    # Check real-time associated Wi-Fi stations on ap0 via hostapd_cli
    active_wifi_stas = set()
    code_sta, stdout_sta, _ = run_cmd(["hostapd_cli", "-i", "ap0", "all_sta"])
    if code_sta == 0 and stdout_sta:
        macs = re.findall(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})", stdout_sta.lower())
        for m in macs:
            active_wifi_stas.add(m)
    else:
        # Fallback to iw station dump if hostapd_cli is unavailable
        code_iw, stdout_iw, _ = run_cmd(["iw", "dev", "ap0", "station", "dump"])
        if code_iw == 0 and stdout_iw:
            for line in stdout_iw.splitlines():
                if line.strip().startswith("Station "):
                    parts = line.strip().split()
                    if len(parts) >= 2:
                        active_wifi_stas.add(parts[1].lower())

    # Check ARP state via ip neigh show dev ap0
    neigh_states = {}
    code_arp, stdout_arp, _ = run_cmd(["ip", "neigh", "show", "dev", "ap0"])
    if code_arp == 0 and stdout_arp:
        for line in stdout_arp.splitlines():
            parts = line.split()
            if len(parts) >= 4 and "lladdr" in parts:
                ip = parts[0]
                mac = parts[parts.index("lladdr") + 1].lower()
                state = parts[-1]
                neigh_states[mac] = (ip, state)

    # 1. Read dnsmasq leases
    if os.path.exists(DNSMASQ_LEASES):
        try:
            with open(DNSMASQ_LEASES, "r") as f:
                for line in f:
                    parts = line.strip().split()
                    if len(parts) >= 4:
                        mac = parts[1].lower()
                        ip = parts[2]
                        raw_name = parts[3]
                        
                        if raw_name not in ["*", "Unknown", "?"]:
                            device_cache[mac] = raw_name
                            cache_dirty = True
                            name = raw_name
                        else:
                            name = device_cache.get(mac, "Unknown")

                        if mac not in seen_macs:
                            seen_macs.add(mac)
                            ensure_client_accounting(ip)
                            c_traf = traffic_data.get(ip, {"up_bytes": 0, "down_bytes": 0})
                            
                            # Dual-verification: hostapd association OR reachable ARP
                            arp_state = neigh_states.get(mac, (None, "OFFLINE"))[1]
                            if mac in active_wifi_stas or arp_state in ["REACHABLE", "DELAY"]:
                                status = "CONNECTED"
                            else:
                                status = "OFFLINE"
                            
                            # Calculate remaining lease time from epoch timestamp
                            try:
                                lease_exp = int(parts[0])
                                rem_sec = max(0, lease_exp - int(time.time()))
                                if rem_sec <= 0:
                                    lease_str = "Expired"
                                else:
                                    hours = rem_sec // 3600
                                    mins = (rem_sec % 3600) // 60
                                    if hours >= 24:
                                        days = hours // 24
                                        rem_h = hours % 24
                                        lease_str = f"{days}d {rem_h}h"
                                    elif hours > 0:
                                        lease_str = f"{hours}h {mins}m"
                                    else:
                                        lease_str = f"{mins}m"
                            except Exception:
                                lease_exp = 0
                                rem_sec = 0
                                lease_str = "-"

                            clients.append({
                                "ip": ip,
                                "mac": mac,
                                "name": name,
                                "status": status,
                                "lease_exp": lease_exp,
                                "lease_sec": rem_sec,
                                "lease_str": lease_str,
                                "up_bytes": c_traf["up_bytes"],
                                "down_bytes": c_traf["down_bytes"],
                                "up_str": format_bytes(c_traf["up_bytes"]),
                                "down_str": format_bytes(c_traf["down_bytes"])
                            })
        except Exception:
            pass

    # 2. Add any active ARP entries not found in leases
    for mac, (ip, state) in neigh_states.items():
        if mac not in seen_macs and state in ["REACHABLE", "DELAY"]:
            seen_macs.add(mac)
            ensure_client_accounting(ip)
            c_traf = traffic_data.get(ip, {"up_bytes": 0, "down_bytes": 0})
            name = device_cache.get(mac, "Unknown")
            clients.append({
                "ip": ip,
                "mac": mac,
                "name": name,
                "status": "CONNECTED",
                "lease_exp": 0,
                "lease_sec": 0,
                "lease_str": "-",
                "up_bytes": c_traf["up_bytes"],
                "down_bytes": c_traf["down_bytes"],
                "up_str": format_bytes(c_traf["up_bytes"]),
                "down_str": format_bytes(c_traf["down_bytes"])
            })

    if cache_dirty:
        save_device_cache(device_cache)

    return clients

def get_interfaces_info():
    interfaces = {}
    for iface in ["eth0", "wlan0", "ap0"]:
        code, stdout, _ = run_cmd(["ip", "-4", "-o", "addr", "show", "dev", iface])
        ip_addr = None
        if code == 0 and stdout:
            m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", stdout)
            if m:
                ip_addr = m.group(1)
        
        # Link state
        code_link, stdout_link, _ = run_cmd(["ip", "link", "show", "dev", iface])
        is_up = ("state UP" in stdout_link) if code_link == 0 else False
        
        interfaces[iface] = {
            "ip": ip_addr,
            "up": is_up
        }
    
    # Get default gateway
    code, stdout, _ = run_cmd(["ip", "route", "show", "default"])
    default_route = None
    if code == 0 and stdout:
        default_route = stdout.splitlines()[0]
    
    return interfaces, default_route

def get_wifi_client_status():
    code, stdout, _ = run_cmd(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev", "status"])
    status = {
        "connected": False,
        "ssid": None,
        "connection": None,
        "ip": None,
        "signal": 0
    }
    if code == 0 and stdout:
        for line in stdout.splitlines():
            parts = line.split(":")
            if len(parts) >= 4 and parts[0] == "wlan0":
                state = parts[2]
                con_name = parts[3]
                if state == "connected":
                    status["connected"] = True
                    status["connection"] = con_name
                    # Query iw link for frequency and band
                    code_l, out_l, _ = run_cmd(["iw", "dev", "wlan0", "link"])
                    if code_l == 0 and out_l:
                        m_f = re.search(r"freq:\s+(\d+)", out_l)
                        if m_f:
                            f_val = int(m_f.group(1))
                            status["freq"] = f_val
                            status["band"] = "5" if f_val >= 5000 else "2.4"
                            status["channel"] = ((f_val - 5000) // 5) if f_val >= 5000 else ((f_val - 2407) // 5)
                    # Find active SSID
                    code_ap, stdout_ap, _ = run_cmd(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,BARS", "dev", "wifi", "list"])
                    if code_ap == 0 and stdout_ap:
                        for row in stdout_ap.splitlines():
                            cols = row.split(":")
                            if len(cols) >= 3 and cols[0] == "*":
                                status["ssid"] = cols[1]
                                try:
                                    status["signal"] = int(cols[2])
                                except ValueError:
                                    pass
                                break

    # IP of wlan0
    code_ip, stdout_ip, _ = run_cmd(["ip", "-4", "-o", "addr", "show", "dev", "wlan0"])
    if code_ip == 0 and stdout_ip:
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", stdout_ip)
        if m:
            status["ip"] = m.group(1)

    return status

# ----------------- REST API Endpoints -----------------

@app.hook('after_request')
def enable_cors():
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, DELETE, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-CSRF-Token'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'

# Auth Endpoints
@app.route('/api/auth/login', method=['POST'])
def api_auth_login():
    client_ip = (request.environ.get("REMOTE_ADDR") or "unknown").strip()
    now = time.time()
    rec = _LOGIN_FAILS.get(client_ip)
    if rec and rec.get("locked_until", 0) > now:
        wait_s = int(rec["locked_until"] - now)
        response.status = 429
        return {"status": "error", "message": f"Too many failed attempts. Try again in {wait_s}s."}

    data = request.json or {}
    user_input = str(data.get("username", "")).strip()
    pass_input = str(data.get("password", "")).strip()
    
    stored_user, stored_pass = get_auth_credentials()
    if secrets.compare_digest(user_input, stored_user) and secrets.compare_digest(pass_input, stored_pass):
        _LOGIN_FAILS.pop(client_ip, None)
        token = secrets.token_hex(24)
        csrf_token = secrets.token_hex(24)
        sessions = load_sessions()
        sessions[token] = {"created": now, "csrf": csrf_token}
        save_sessions(sessions)
        response.set_cookie(
            "router_session",
            token,
            path="/",
            max_age=SESSION_EXPIRY_SEC,
            httponly=True,
            samesite="Strict",
        )
        return {"status": "ok", "token": token, "csrf_token": csrf_token, "username": stored_user}
    else:
        fails = (rec.get("count", 0) if rec else 0) + 1
        locked_until = (now + LOGIN_LOCKOUT_SEC) if fails >= LOGIN_MAX_FAILS else 0
        _LOGIN_FAILS[client_ip] = {"count": 0 if locked_until else fails, "locked_until": locked_until}
        response.status = 401
        return {"status": "error", "message": "Invalid username or password (Username atau password salah)."}

@app.route('/api/auth/logout', method=['POST'])
def api_auth_logout():
    token = request.get_cookie("router_session")
    if token:
        sessions = load_sessions()
        if token in sessions:
            del sessions[token]
            save_sessions(sessions)
    response.delete_cookie("router_session", path="/")
    return {"status": "ok", "message": "Logged out successfully."}

@app.route('/api/auth/check', method=['GET'])
def api_auth_check():
    token, entry = get_current_session()
    auth_ok = token is not None
    user, _ = get_auth_credentials()
    return {
        "status": "ok",
        "authenticated": auth_ok,
        "username": user if auth_ok else None,
        "csrf_token": entry.get("csrf") if (auth_ok and entry) else None,
    }

@app.route('/api/auth/change_password', method=['POST'])
def api_auth_change_password():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}

    data = request.json or {}
    current_pass = str(data.get("current_password", "")).strip()
    new_user = str(data.get("new_username", "")).strip()
    new_pass = str(data.get("new_password", "")).strip()

    confirm_pass = str(data.get("confirm_password", "")).strip()
    if confirm_pass and new_pass != confirm_pass:
        response.status = 400
        return {"status": "error", "message": "New password and confirmation do not match (Konfirmasi kata sandi baru tidak cocok)."}

    stored_user, stored_pass = get_auth_credentials()
    if current_pass != stored_pass:
        response.status = 400
        return {"status": "error", "message": "Current password is incorrect (Password saat ini salah)."}

    if not new_user or len(new_user) < 3:
        response.status = 400
        return {"status": "error", "message": "Username must be at least 3 characters."}

    if not new_pass or len(new_pass) < 4:
        response.status = 400
        return {"status": "error", "message": "Password must be at least 4 characters."}

    try:
        save_default_config({"webui_user": new_user, "webui_pass": new_pass})
        return {"status": "ok", "message": "Username and password updated successfully (Kredensial berhasil diperbarui)."}
    except Exception as e:
        response.status = 500
        return {"status": "error", "message": f"Failed to save credentials: {e}"}

def get_wifi_chip_info():
    try:
        if os.path.exists("/proc/modules"):
            with open("/proc/modules", "r") as f:
                mods = f.read()
                if "wlan_mt7668" in mods:
                    return {"chip": "MT7668", "name": "MediaTek MT7668 (Dual-Band 2x2)", "module": "wlan_mt7668"}
                elif "wlan_mt7663" in mods:
                    return {"chip": "MT7663", "name": "MediaTek MT7663 (Dual-Band 2x2)", "module": "wlan_mt7663_sdio"}
        # Fallback: periksa ID hardware bus SDIO jika modul belum/sedang tidak terangkat
        import glob
        for dev_path in glob.glob("/sys/bus/sdio/devices/*/device"):
            try:
                with open(dev_path, "r") as df:
                    dev_id = df.read().strip().lower()
                    if dev_id in ["0x7608", "0x6602"]:
                        return {"chip": "MT7668", "name": "MediaTek MT7668 (Dual-Band 2x2)", "module": "wlan_mt7668"}
                    elif dev_id in ["0x7603", "0x7663"]:
                        return {"chip": "MT7663", "name": "MediaTek MT7663 (Dual-Band 2x2)", "module": "wlan_mt7663_sdio"}
            except Exception:
                pass
    except Exception:
        pass
    return {"chip": "MT766x", "name": "MediaTek Wi-Fi (ap0/wlan0)", "module": "unknown"}

# Main Status API
@app.route('/api/status', method=['GET'])
def api_status():
    hostapd_running = is_pid_running(HOSTAPD_PID)
    dnsmasq_running = is_pid_running(DNSMASQ_PID)
    hotspot_cfg = read_hostapd_config()
    net_cfg = read_default_config()
    clients = get_connected_clients() if (hostapd_running and dnsmasq_running) else []
    interfaces, default_route = get_interfaces_info()
    wifi_client = get_wifi_client_status()
    sys_metrics = get_system_metrics()

    # Parse Upstream WAN info
    upstream = {
        "connected": False,
        "type": "none",
        "interface": None,
        "name": "Tidak Ada Koneksi",
        "name_en": "No Connection",
        "ip": "-",
        "gateway": "-"
    }
    if default_route:
        m_dev = re.search(r"dev\s+(\w+)", default_route)
        m_gw = re.search(r"via\s+([\d\.]+)", default_route)
        m_src = re.search(r"src\s+([\d\.]+)", default_route)
        if m_dev:
            dev = m_dev.group(1)
            upstream["connected"] = True
            upstream["interface"] = dev
            upstream["gateway"] = m_gw.group(1) if m_gw else "-"
            dev_ip = interfaces.get(dev, {}).get("ip")
            upstream["ip"] = dev_ip if dev_ip else (m_src.group(1) if m_src else "-")
            if dev == "eth0":
                upstream["type"] = "ethernet"
                upstream["name"] = "Kabel LAN (eth0)"
                upstream["name_en"] = "Ethernet Cable (eth0)"
            elif dev == "wlan0":
                upstream["type"] = "wifi"
                ssid_name = wifi_client.get("ssid") or "Wi-Fi"
                upstream["name"] = f"Wi-Fi Rumah ({ssid_name})"
                upstream["name_en"] = f"Home Wi-Fi ({ssid_name})"
            else:
                upstream["type"] = "other"
                upstream["name"] = dev
                upstream["name_en"] = dev

    return {
        "status": "ok",
        "system": sys_metrics,
        "chip_info": get_wifi_chip_info(),
        "hotspot": {
            "active": hostapd_running and dnsmasq_running,
            "hostapd_running": hostapd_running,
            "dnsmasq_running": dnsmasq_running,
            "ssid": hotspot_cfg["ssid"],
            "channel": hotspot_cfg["channel"],
            "width": hotspot_cfg["width"],
            "security": hotspot_cfg["security"],
            "gateway": net_cfg["gateway"],
            "cidr": net_cfg["cidr"],
            "netmask": net_cfg["netmask"],
            "dhcp_start": net_cfg["dhcp_start"],
            "dhcp_end": net_cfg["dhcp_end"],
            "dhcp_lease": net_cfg.get("dhcp_lease", "12h"),
            "dhcp_alloc": net_cfg.get("dhcp_alloc", "sequential"),
            "dns_servers": net_cfg["dns_servers"],
            "clients": clients,
            "client_count": sum(1 for c in clients if c.get("status") == "CONNECTED")
        },
        "wifi_client": wifi_client,
        "upstream": upstream,
        "interfaces": interfaces,
        "default_route": default_route
    }

@app.route('/api/hotspot/config', method=['GET'])
def api_get_hotspot_config():
    h_cfg = read_hostapd_config()
    d_cfg = read_default_config()
    wifi_client = get_wifi_client_status()
    interfaces, _ = get_interfaces_info()
    eth_conn = (interfaces.get("eth0", {}).get("carrier") == 1) or (interfaces.get("eth0", {}).get("ip") is not None)
    return {
        "ssid": h_cfg["ssid"],
        "band": h_cfg.get("band", "5"),
        "passphrase": h_cfg["passphrase"],
        "channel": h_cfg["channel"],
        "width": h_cfg.get("width", 80),
        "security": h_cfg.get("security", "WPA2-PSK"),
        "gateway": d_cfg["gateway"],
        "netmask": d_cfg["netmask"],
        "cidr": d_cfg["cidr"],
        "dhcp_start": d_cfg["dhcp_start"],
        "dhcp_end": d_cfg["dhcp_end"],
        "dhcp_lease": d_cfg.get("dhcp_lease", "12h"),
        "dhcp_alloc": d_cfg.get("dhcp_alloc", "sequential"),
        "dns_servers": d_cfg["dns_servers"],
        "mtu": d_cfg["mtu"],
        "wlan_connected": wifi_client.get("connected", False),
        "wlan_band": wifi_client.get("band", "none"),
        "wlan_freq": wifi_client.get("freq", 0),
        "eth_connected": eth_conn
    }

@app.route('/api/hotspot/config', method=['POST'])
def api_save_hotspot_config():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}

    data = request.json or {}
    
    ssid = str(data.get("ssid", "")).strip()
    security = str(data.get("security", "WPA2-PSK")).strip().upper()
    passphrase = str(data.get("passphrase", "")).strip()
    band = str(data.get("band", "5")).strip()
    if band not in ["2.4", "5"]:
        band = "5"

    try:
        channel = int(data.get("channel", 6 if band == "2.4" else 36))
    except ValueError:
        channel = 6 if band == "2.4" else 36
    try:
        width = int(data.get("width", 40 if band == "2.4" else 80))
    except ValueError:
        width = 40 if band == "2.4" else 80
    gateway = str(data.get("gateway", "10.10.10.1")).strip()
    try:
        dhcp_start = int(data.get("dhcp_start", 10))
        dhcp_end = int(data.get("dhcp_end", 100))
    except ValueError:
        dhcp_start, dhcp_end = 10, 100
    dhcp_lease = str(data.get("dhcp_lease", "12h")).strip()
    if not dhcp_lease:
        dhcp_lease = "12h"
    dhcp_alloc = str(data.get("dhcp_alloc", "sequential")).strip().lower()
    if dhcp_alloc not in ["sequential", "random"]:
        dhcp_alloc = "sequential"
    dns_servers = str(data.get("dns_servers", "1.1.1.1,8.8.8.8")).strip()

    # Validation
    if not (1 <= len(ssid) <= 32):
        response.status = 400
        return {"status": "error", "message": "SSID length must be between 1 and 32 characters."}
    
    if security != "OPEN" and not (8 <= len(passphrase) <= 63):
        response.status = 400
        return {"status": "error", "message": "WPA Passphrase must be between 8 and 63 characters."}

    if band == "2.4":
        if channel not in list(range(1, 12)):
            response.status = 400
            return {"status": "error", "message": "Invalid 2.4 GHz channel selected (1-11)."}
        if width not in [20, 40]:
            width = 40
        hw_mode = "g"
        ieee80211ac_line = "ieee80211ac=0\n"
        ht_capab = "[HT40+]" if channel in list(range(1, 8)) else "[HT40-]"
        ht_line = f"ht_capab={ht_capab}\n" if width == 40 else ""
        vht_lines = ""
    else:
        if channel not in [36, 40, 44, 48, 149, 153, 157, 161]:
            response.status = 400
            return {"status": "error", "message": "Invalid 5 GHz channel selected."}
        if width not in [20, 40, 80]:
            width = 80
        hw_mode = "a"
        ieee80211ac_line = "ieee80211ac=1\n"
        if width == 80:
            vht_oper_chwidth = 1
            seg0 = 42 if channel in [36, 40, 44, 48] else 155
            ht_capab = "[HT40+]" if channel in [36, 44, 149, 157] else "[HT40-]"
            vht_capab = "[RXLDPC][SHORT-GI-80]"
        elif width == 40:
            vht_oper_chwidth = 0
            seg0 = (channel + 2) if channel in [36, 44, 149, 157] else (channel - 2)
            ht_capab = "[HT40+]" if channel in [36, 44, 149, 157] else "[HT40-]"
            vht_capab = "[RXLDPC]"
        else:
            vht_oper_chwidth = 0
            seg0 = channel
            ht_capab = ""
            vht_capab = "[RXLDPC]"
        ht_line = f"ht_capab={ht_capab}\n" if ht_capab else ""
        vht_lines = f"""vht_oper_chwidth={vht_oper_chwidth}
vht_oper_centr_freq_seg0_idx={seg0}
vht_capab={vht_capab}\n"""

    ip_pattern = r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$"
    m = re.match(ip_pattern, gateway)
    if not m or not all(0 <= int(x) <= 255 for x in m.groups()):
        response.status = 400
        return {"status": "error", "message": "Invalid IPv4 Gateway address."}
    
    if not (1 <= dhcp_start < dhcp_end <= 254):
        response.status = 400
        return {"status": "error", "message": "Invalid DHCP range (Start must be less than End, 1-254)."}

    # Security configuration blocks
    if security == "OPEN":
        sec_block = "auth_algs=1"
    elif security == "WPA3":
        sec_block = f"""wpa=2
wpa_passphrase={passphrase}
wpa_key_mgmt=SAE
rsn_pairwise=CCMP
ieee80211w=2
sae_require_mfp=2"""
    elif security == "WPA2-WPA3":
        sec_block = f"""wpa=2
wpa_passphrase={passphrase}
wpa_key_mgmt=WPA-PSK SAE
rsn_pairwise=CCMP
ieee80211w=1
sae_require_mfp=1"""
    else:  # WPA2-PSK
        sec_block = f"""auth_algs=1
wpa=2
wpa_passphrase={passphrase}
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP"""

    hostapd_content = f"""# MT7663 SoftAP Configuration
# FiberHome HG680-FJ (Amlogic S905X2 / Meson G12A)
interface=ap0
ctrl_interface=/var/run/hostapd
driver=nl80211
ssid={ssid}
hw_mode={hw_mode}
channel={channel}
wmm_enabled=1
uapsd_advertisement_enabled=0
dtim_period=1
ieee80211n=1
{ieee80211ac_line}{ht_line}{vht_lines}{sec_block}
"""
    try:
        with open(HOSTAPD_CONF, "w") as f:
            f.write(hostapd_content)
        # Remove stale hostapd.conf to prevent MOTD dual-SSID ghost displays
        if os.path.exists("/etc/hostapd/hostapd.conf"):
            try:
                os.remove("/etc/hostapd/hostapd.conf")
            except Exception:
                pass
    except Exception as e:
        response.status = 500
        return {"status": "error", "message": f"Failed writing {HOSTAPD_CONF}: {e}"}

    # Write DEFAULT_CONF preserving credentials
    try:
        save_default_config({
            "gateway": gateway,
            "dhcp_start": dhcp_start,
            "dhcp_end": dhcp_end,
            "dhcp_lease": dhcp_lease,
            "dhcp_alloc": dhcp_alloc,
            "dns_servers": dns_servers,
            "width": width,
            "security": security
        })
    except Exception as e:
        response.status = 500
        return {"status": "error", "message": f"Failed writing {DEFAULT_CONF}: {e}"}

    # Enable and restart hotspot service
    run_cmd(["systemctl", "enable", "mt7663-hotspot"], timeout=10)
    subprocess.Popen(["systemctl", "restart", "mt7663-hotspot"])

    return {"status": "ok", "message": "Configuration saved! Hotspot is restarting..."}

@app.route('/api/hotspot/action', method=['POST'])
def api_hotspot_action():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}

    data = request.json or {}
    action = data.get("action", "")
    if action not in ["start", "stop", "restart"]:
        response.status = 400
        return {"status": "error", "message": "Invalid action (choose: start, stop, restart)."}

    # Persist state across reboots: disable on stop, enable on start/restart
    if action == "stop":
        run_cmd(["systemctl", "disable", "mt7663-hotspot"], timeout=10)
        code, stdout, stderr = run_cmd(["systemctl", "stop", "mt7663-hotspot"], timeout=20)
    elif action == "start":
        run_cmd(["systemctl", "enable", "mt7663-hotspot"], timeout=10)
        code, stdout, stderr = run_cmd(["systemctl", "start", "mt7663-hotspot"], timeout=20)
    else:  # restart
        run_cmd(["systemctl", "enable", "mt7663-hotspot"], timeout=10)
        code, stdout, stderr = run_cmd(["systemctl", "restart", "mt7663-hotspot"], timeout=20)

    if code == 0:
        return {"status": "ok", "message": f"Action '{action}' executed successfully."}
    else:
        response.status = 500
        return {"status": "error", "message": f"Failed executing '{action}': {stderr or stdout}"}

def get_saved_wifi_profiles():
    saved = set()
    code, stdout, _ = run_cmd(["nmcli", "-t", "-f", "NAME,TYPE", "con", "show"], timeout=5)
    if code == 0:
        for line in stdout.splitlines():
            parts = line.split(":")
            if len(parts) >= 2:
                ctype = parts[1].strip()
                if "wireless" in ctype or "wifi" in ctype:
                    saved.add(parts[0].strip())
    return saved

@app.route('/api/wifi/scan', method=['GET'])
def api_wifi_scan():
    saved_profiles = get_saved_wifi_profiles()
    code, stdout, stderr = run_cmd([
        "nmcli", "-t", "-f", "IN-USE,SSID,CHAN,SIGNAL,SECURITY",
        "dev", "wifi", "list", "--rescan", "yes"
    ], timeout=15)
    
    if code != 0:
        return {"status": "error", "message": stderr or "Failed scanning Wi-Fi.", "networks": []}

    networks = []
    seen = set()
    for line in stdout.splitlines():
        parts = re.split(r'(?<!\\):', line)
        if len(parts) >= 5:
            in_use = ("*" in parts[0])
            ssid = parts[1].replace(r"\:", ":").strip()
            chan_str = parts[2].strip()
            try:
                chan = int(chan_str)
            except ValueError:
                chan = 0
            try:
                signal = int(parts[3].strip())
            except ValueError:
                signal = 0
            security = parts[4].replace(r"\:", ":").strip() if parts[4] else "Open"
            
            if not ssid:
                continue
                
            freq = "5 GHz" if chan >= 36 else "2.4 GHz"
            is_saved = (ssid in saved_profiles)

            if ssid not in seen:
                seen.add(ssid)
                networks.append({
                    "in_use": in_use,
                    "ssid": ssid,
                    "channel": chan,
                    "freq": freq,
                    "signal": signal,
                    "security": security,
                    "saved": is_saved
                })

    # Sort: In-use first, then Saved, then strongest signal
    networks.sort(key=lambda x: (not x["in_use"], not x["saved"], -x["signal"]))
    return {"status": "ok", "networks": networks}

@app.route('/api/wifi/connect', method=['POST'])
def api_wifi_connect():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}

    data = request.json or {}
    ssid = data.get("ssid", "").strip()
    password = data.get("password", "").strip()

    if not ssid:
        response.status = 400
        return {"status": "error", "message": "SSID cannot be empty."}

    saved_profiles = get_saved_wifi_profiles()

    # If saved and no password supplied, attempt seamless reconnect with saved profile
    if not password and ssid in saved_profiles:
        code, stdout, stderr = run_cmd(["nmcli", "con", "up", "id", ssid, "ifname", "wlan0"], timeout=30)
        if code == 0:
            run_cmd(["nmcli", "con", "modify", "id", ssid, "connection.autoconnect", "yes"], timeout=5)
            return {"status": "ok", "message": f"Successfully connected to saved Wi-Fi '{ssid}'!"}
        else:
            err_msg = stderr or stdout or ""
            # Password may have changed on router -> trigger prompt in Web UI
            return {
                "status": "error",
                "need_password": True,
                "message": f"Sandi tersimpan tidak cocok atau telah diubah di router. Silakan masukkan sandi baru untuk '{ssid}'."
            }

    # If new password supplied or new network:
    # Update existing profile or create new one cleanly
    if ssid in saved_profiles:
        run_cmd(["nmcli", "con", "delete", "id", ssid], timeout=5)

    # Explicitly target wlan0 and allow 60s for handshake + DHCP
    cmd = ["nmcli", "dev", "wifi", "connect", ssid, "ifname", "wlan0"]
    if password:
        cmd.extend(["password", password])

    code, stdout, stderr = run_cmd(cmd, timeout=60)
    if code == 0:
        run_cmd(["nmcli", "con", "modify", "id", ssid, "connection.autoconnect", "yes"], timeout=5)
        return {"status": "ok", "message": f"Successfully connected to Wi-Fi '{ssid}'!"}
    else:
        err_msg = stderr or stdout or "Connection timed out or failed"
        response.status = 500
        return {"status": "error", "message": f"Failed connecting to '{ssid}': {err_msg}"}

@app.route('/api/wifi/forget', method=['POST'])
def api_wifi_forget():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}

    data = request.json or {}
    ssid = data.get("ssid", "").strip()
    if not ssid:
        response.status = 400
        return {"status": "error", "message": "SSID cannot be empty."}

    code, stdout, stderr = run_cmd(["nmcli", "con", "delete", "id", ssid], timeout=10)
    if code == 0:
        return {"status": "ok", "message": f"Profile '{ssid}' has been forgotten."}
    else:
        response.status = 500
        return {"status": "error", "message": f"Failed forgetting '{ssid}': {stderr or stdout}"}

@app.route('/api/wifi/disconnect', method=['POST'])
def api_wifi_disconnect():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}

    # Find active Wi-Fi profile on wlan0 and set autoconnect=no so it stays disconnected on reboot
    c_code, c_out, _ = run_cmd(["nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"], timeout=5)
    if c_code == 0:
        for line in c_out.splitlines():
            parts = line.split(":")
            if len(parts) >= 2 and parts[1].strip() == "wlan0":
                act_name = parts[0].strip()
                if act_name:
                    run_cmd(["nmcli", "con", "modify", "id", act_name, "connection.autoconnect", "no"], timeout=5)

    code, stdout, stderr = run_cmd(["nmcli", "dev", "disconnect", "wlan0"], timeout=15)
    if code == 0:
        return {"status": "ok", "message": "Wi-Fi wlan0 disconnected (autoconnect disabled on reboot)."}
    else:
        response.status = 500
        return {"status": "error", "message": f"Failed disconnecting: {stderr or stdout}"}

@app.post('/api/devices/rename')
def api_rename_device():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    try:
        data = request.json or {}
        mac = str(data.get("mac", "")).lower().strip()
        name = str(data.get("name", "")).strip()
        if not mac or not name:
            response.status = 400
            return {"status": "error", "message": "MAC and Name are required"}
        
        cache = load_device_cache()
        cache[mac] = name
        save_device_cache(cache)
        return {"status": "ok", "message": f"Device {mac} renamed to {name}"}
    except Exception as e:
        response.status = 500
        return {"status": "error", "message": str(e)}

@app.post('/api/devices/delete')
def api_delete_device():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    try:
        data = request.json or {}
        mac = str(data.get("mac", "")).lower().strip()
        if not mac:
            response.status = 400
            return {"status": "error", "message": "MAC is required"}
        
        # 1. Remove from device_cache
        cache = load_device_cache()
        if mac in cache:
            del cache[mac]
            save_device_cache(cache)

        # 2. Remove from dnsmasq.leases if present
        if os.path.exists(DNSMASQ_LEASES):
            try:
                new_lines = []
                with open(DNSMASQ_LEASES, "r") as f:
                    for line in f:
                        parts = line.strip().split()
                        if len(parts) >= 2 and parts[1].lower() == mac:
                            continue
                        new_lines.append(line)
                with open(DNSMASQ_LEASES, "w") as f:
                    f.writelines(new_lines)
            except Exception:
                pass

        # 3. Flush ARP for ap0
        run_cmd(["ip", "neigh", "flush", "dev", "ap0"])

        return {"status": "ok", "message": f"Device {mac} removed from history."}
    except Exception as e:
        response.status = 500
        return {"status": "error", "message": str(e)}

@app.post('/api/dhcp/release')
def api_dhcp_release():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    try:
        # 1. Truncate leases file
        if os.path.exists(DNSMASQ_LEASES):
            with open(DNSMASQ_LEASES, "w") as f:
                f.truncate(0)
        
        # 2. Flush ARP cache on ap0
        run_cmd(["ip", "neigh", "flush", "dev", "ap0"])

        # 3. Restart dnsmasq cleanly so in-memory leases are cleared
        d_cfg = read_default_config()
        gw = d_cfg.get("gateway", "10.10.10.1")
        netmask = d_cfg.get("netmask", "255.255.255.0")
        subnet_base = ".".join(gw.split(".")[:3])
        dhcp_start = d_cfg.get("dhcp_start", 10)
        dhcp_end = d_cfg.get("dhcp_end", 100)
        dhcp_lease = d_cfg.get("dhcp_lease", "12h")
        dns_servers = d_cfg.get("dns_servers", "1.1.1.1,8.8.8.8")
        ap_mtu = d_cfg.get("mtu", 1408)
        dhcp_range = f"{subnet_base}.{dhcp_start},{subnet_base}.{dhcp_end},{netmask},{dhcp_lease}"

        # Terminate running dnsmasq
        if os.path.exists(DNSMASQ_PID):
            try:
                with open(DNSMASQ_PID, "r") as f:
                    old_pid = int(f.read().strip())
                os.kill(old_pid, signal.SIGKILL)
            except Exception:
                pass
        run_cmd(["pkill", "-9", "-f", "dnsmasq.*ap0"])
        time.sleep(0.3)

        # Start fresh dnsmasq with Turbo DNS, authoritative mode, and sequential option
        dhcp_alloc = d_cfg.get("dhcp_alloc", "sequential")
        dns_cmd = [
            "dnsmasq",
            "-C", "/dev/null",
            "-i", "ap0",
            "--bind-interfaces",
            f"--listen-address={gw}",
            "--dhcp-authoritative",
        ]
        if dhcp_alloc == "sequential":
            dns_cmd.append("--dhcp-sequential-ip")
        dns_cmd.extend([
            f"--dhcp-range={dhcp_range}",
            f"--dhcp-option=3,{gw}",
            f"--dhcp-option=6,{gw}",
            f"--dhcp-option=26,{ap_mtu}",
            "--cache-size=10000",
            "--all-servers",
            "--domain-needed",
            "--bogus-priv",
            "--no-resolv",
        ])
        for srv in dns_servers.split(','):
            srv = srv.strip()
            if srv:
                dns_cmd.append(f"--server={srv}")
        dns_cmd.append(f"--pid-file={DNSMASQ_PID}")
        subprocess.Popen(dns_cmd)

        return {"status": "ok", "message": "DHCP leases flushed and service refreshed successfully (Sewa DHCP berhasil dirilis)."}
    except Exception as e:
        response.status = 500
        return {"status": "error", "message": f"Failed releasing DHCP leases: {e}"}

# ----------------- PCAP Capture API Endpoints -----------------

@app.route('/api/capture/status', method=['GET'])
def api_capture_status():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    hotspot_running = is_pid_running(HOSTAPD_PID)
    dnsmasq_running = is_pid_running(DNSMASQ_PID)
    clients = get_connected_clients() if (hotspot_running and dnsmasq_running) else []
    d_cfg = read_default_config()
    st = capture_mgr.get_status(
        client_count=len(clients),
        hotspot_running=hotspot_running,
        is_default_admin_pass=is_default_admin_credentials(),
        is_default_hotspot_pass=is_default_hotspot_password(),
    )
    if is_open_hotspot():
        st["warnings"].append("Hotspot is OPEN (no password). Nearby devices may join and pollute the capture.")
        st.setdefault("warning_codes", []).append({"code": "open_hotspot"})
    st["gateway_ip"] = d_cfg.get("gateway", "10.10.10.1")
    return {"status": "ok", "capture": st}

@app.route('/api/capture/start', method=['POST'])
def api_capture_start():
    ok_auth, err = _verify_capture_mutation()
    if not ok_auth:
        return err
    data = request.json or {}
    max_duration_minutes = data.get("max_duration_minutes")
    hotspot_running = is_pid_running(HOSTAPD_PID)
    dnsmasq_running = is_pid_running(DNSMASQ_PID)
    clients = get_connected_clients() if (hotspot_running and dnsmasq_running) else []
    ok, code, result = capture_mgr.start(
        hotspot_running=hotspot_running,
        is_default_admin_pass=is_default_admin_credentials(),
        is_default_hotspot_pass=is_default_hotspot_password(),
        client_count=len(clients),
        max_duration_minutes=max_duration_minutes,
    )
    response.status = code
    if not ok:
        return {"status": "error", "message": result}
    if is_open_hotspot():
        result.setdefault("warnings", []).append(
            "Hotspot is OPEN (no password). Nearby devices may join and pollute the capture."
        )
    return {"status": "ok", **result}

@app.route('/api/capture/stop', method=['POST'])
def api_capture_stop():
    ok_auth, err = _verify_capture_mutation()
    if not ok_auth:
        return err
    ok, code, result = capture_mgr.stop(reason="manual")
    response.status = code
    if not ok:
        return {"status": "error", "message": result}
    return {"status": "ok", "metadata": result}

@app.route('/api/capture/sessions', method=['GET'])
def api_capture_sessions():
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    return {"status": "ok", "sessions": capture_mgr.list_sessions()}

@app.route('/api/capture/download/<session_id>/<segment>', method=['GET'])
def api_capture_download(session_id, segment):
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    try:
        path, download_name, file_size = capture_mgr.get_segment_file(session_id, segment)
    except ValueError as e:
        response.status = 400
        return {"status": "error", "message": str(e)}
    except RuntimeError as e:
        response.status = 409
        return {"status": "error", "message": str(e)}
    except FileNotFoundError as e:
        response.status = 404
        return {"status": "error", "message": str(e)}
    response.content_type = "application/vnd.tcpdump.pcap"
    response.set_header("Content-Disposition", f'attachment; filename="{download_name}"')
    response.set_header("Cache-Control", "no-store")
    response.set_header("Content-Length", str(file_size))
    def _stream():
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                yield chunk
    return _stream()

@app.route('/api/capture/archive/<session_id>', method=['GET'])
def api_capture_archive(session_id):
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    try:
        archive_name, gen = capture_mgr.stream_session_tar(session_id)
    except ValueError as e:
        response.status = 400
        return {"status": "error", "message": str(e)}
    except RuntimeError as e:
        response.status = 409
        return {"status": "error", "message": str(e)}
    except FileNotFoundError as e:
        response.status = 404
        return {"status": "error", "message": str(e)}
    response.content_type = "application/x-tar"
    response.set_header("Content-Disposition", f'attachment; filename="{archive_name}"')
    response.set_header("Cache-Control", "no-store")
    return gen

@app.route('/api/capture/metadata/<session_id>', method=['GET'])
def api_capture_metadata(session_id):
    if not is_authenticated():
        response.status = 401
        return {"status": "error", "message": "Unauthorized. Please log in first."}
    try:
        meta_path, download_name = capture_mgr.get_metadata_file(session_id)
    except ValueError as e:
        response.status = 400
        return {"status": "error", "message": str(e)}
    except FileNotFoundError as e:
        response.status = 404
        return {"status": "error", "message": str(e)}
    response.content_type = "application/json; charset=utf-8"
    response.set_header("Content-Disposition", f'attachment; filename="{download_name}"')
    response.set_header("Cache-Control", "no-store")
    return meta_path.read_bytes()

@app.route('/api/capture/sessions/<session_id>', method=['DELETE'])
def api_capture_delete(session_id):
    ok_auth, err = _verify_capture_mutation()
    if not ok_auth:
        return err
    try:
        ok, code, msg = capture_mgr.delete_session(session_id)
    except ValueError as e:
        response.status = 400
        return {"status": "error", "message": str(e)}
    response.status = code
    return {"status": "ok" if ok else "error", "message": msg}

# ----------------- Static Frontend -----------------

STATIC_ROOT = str(BASE_DIR / "static")

@app.route('/')
def serve_index():
    res = static_file("index.html", root=STATIC_ROOT)
    res.set_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
    res.set_header("Pragma", "no-cache")
    res.set_header("Expires", "0")
    return res

@app.route('/static/<filepath:path>')
def serve_static(filepath):
    res = static_file(filepath, root=STATIC_ROOT)
    res.set_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
    res.set_header("Pragma", "no-cache")
    res.set_header("Expires", "0")
    return res

class ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True

class ThreadedServer(ServerAdapter):
    def run(self, handler):
        server = make_server(self.host, self.port, handler, server_class=ThreadedWSGIServer)
        server.serve_forever()

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 8080))
    print(f"[*] Starting MT7663 Router Web UI on port {port} (Multi-threaded)...")
    app.run(host='0.0.0.0', port=port, server=ThreadedServer, quiet=True)
