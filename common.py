"""
Shared protocol layer for the Adaptive Real-Time Remote Desktop prototype.

Wire format (TCP, one connection per session):
    +--------+-------------+----------------+
    | type 1B| length 4B   | payload (len)  |      big-endian
    +--------+-------------+----------------+
Screen frames, input events, ping/pong, status and file chunks are all
multiplexed over this single connection.
"""
import collections
import ctypes
import hashlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

DEFAULT_PORT = 5000

# ---- message types ---------------------------------------------------------
(HELLO, AUTH, AUTH_OK, AUTH_FAIL, FRAME, ACK, INPUT, PING, PONG, STATUS,
 FILE_START, FILE_CHUNK, FILE_END, FILE_ERR, BYE, CONFIG,
 PERM_NOTICE) = range(1, 18)          # v2: host -> client permission/approval notices

# v4: region-based transmission (Implementation 1)
TILE_UPDATE      = 18  # host -> client: encoded region payload (JSON header + JPEG)
KEYFRAME_REQUEST = 19  # client -> host: request an immediate full keyframe

# Group 19: predictive network-adaptive & input-aware communication
INPUT_ACK        = 20  # host -> client: sequence ID of executed input event
INPUT_STATS      = 21  # client -> host: client-side input queue/coalescing telemetry

# v5: Intelligent Packet Recovery & Fault-Tolerant Session Continuity
REGION_ACK        = 22  # client -> host: application-level ack of received frame/region seqs
RECOVERY_REQ      = 23  # client -> host: selective retransmission request for missing regions
SESSION_INIT      = 24  # host -> client: session_id, resume_token, epoch
SESSION_RESUME    = 25  # client -> host: automatic reconnect request with token HMAC
SESSION_RESUMED   = 26  # host -> client: session resume confirmed with new epoch & state
SESSION_SYNC_DONE = 27  # client -> host: client completed post-reconnection screen sync

# ---- Connection States (Feature 2) ------------------------------------------
STATE_CONNECTED     = "Connected"
STATE_UNSTABLE      = "Unstable"
STATE_RECONNECTING  = "Reconnecting"
STATE_SYNCHRONIZING = "Synchronizing"
STATE_DISCONNECTED  = "Disconnected"

VALID_CONN_STATES = (
    STATE_CONNECTED,
    STATE_UNSTABLE,
    STATE_RECONNECTING,
    STATE_SYNCHRONIZING,
    STATE_DISCONNECTED,
)

# ---- Resource Optimization Profiles (Feature 3) -----------------------------
PROFILE_HIGH_PERF       = "High Performance"
PROFILE_BALANCED        = "Balanced"
PROFILE_RESOURCE_SAVING = "Resource Saving"
PROFILE_RECOVERY        = "Recovery Mode"

VALID_PROFILES = (
    PROFILE_HIGH_PERF,
    PROFILE_BALANCED,
    PROFILE_RESOURCE_SAVING,
    PROFILE_RECOVERY,
)

HEADER = struct.Struct(">BI")
MAX_MSG = 64 * 1024 * 1024          # sanity limit for one message
CHUNK = 32 * 1024                   # file chunk size
MAX_FILE = 4 * 1024 ** 3            # 4 GB receive limit

# Optional bandwidth limiter to demo adaptation on one machine / loopback.
#   Windows:  set RD_SIM_KBPS=800        Linux/mac: export RD_SIM_KBPS=800
SIM_KBPS = int(os.environ.get("RD_SIM_KBPS", "0") or 0)


def format_bytes(b: int) -> str:
    """Format byte count into human-readable B, KB, or MB."""
    if b < 1024:
        return f"{b} B"
    if b < 1024 * 1024:
        return f"{b / 1024:.2f} KB"
    return f"{b / (1024 * 1024):.2f} MB"

# ---- v2: permission strategy -------------------------------------------------
MODE_OFF = "off"                    # view only
MODE_FULL = "full"                  # Mode A: session-wide full control
MODE_PER_ACTION = "per_action"      # Mode B: app launches need live host approval
MODE_LABELS = {MODE_OFF: "View only",
               MODE_FULL: "Session-wide (Full Control)",
               MODE_PER_ACTION: "Per-Action (App Openings Only)"}

APPROVAL_TIMEOUT = 5.0      # seconds the host has to answer a launch prompt
APPROVAL_GRACE = 8.0        # after a launch is APPROVED, follow-up input (e.g. clicking an
                            # item in the Start menu) is trusted this long; 0 disables
DENY_COOLDOWN = 2.0         # after a denial, further launch attempts are dropped silently
HOLD_MAX = 200              # max input events buffered while a prompt is open

# Host-side "app opening" heuristics (normalised 0..1 screen coordinates).
# Each region is (name, (x0, y0, x1, y1)).  Edit to match the host's taskbar/dock.
LAUNCH_REGIONS = [("taskbar / start area", (0.0, 0.94, 1.0, 1.0))]
DOUBLE_CLICK_S = 0.5        # two left-presses this close in time ...
DOUBLE_CLICK_DIST = 0.012   # ... and this close in space = double-click (opens shortcuts)
LAUNCH_KEYS = {"super", "meta", "win"}                       # Start menu / Spotlight / launcher
LAUNCH_COMBOS = [{"control", "alt", "t"},                    # Linux terminal
                 {"alt", "f2"},                              # Linux "run" dialog
                 {"control", "escape"}]                      # Start menu (Windows)


def _norm_key(keysym):
    k = (keysym or "").lower()
    for suf in ("_l", "_r"):
        if k.endswith(suf):
            k = k[:-2]
    return k


class LaunchDetector:
    """Decides whether a client input event is an attempt to open an application.

    Pure logic (no GUI / OS calls) so it can be unit-tested.  It is a HEURISTIC
    running on the host: it sees only mouse/keyboard events, not what the OS does
    with them.  An event is flagged when
      * the client tagged it:            ev["launch"] is true
      * left button pressed in a LAUNCH_REGION (taskbar / dock / start button)
      * left button pressed twice quickly at the same spot (double-click on a shortcut)
      * a launcher key (Win/Super/Cmd) or a LAUNCH_COMBOS shortcut is pressed
    check() must be called for EVERY input event so its state stays current.
    """

    def __init__(self, regions=None):
        self.regions = LAUNCH_REGIONS if regions is None else regions
        self.last_click = None          # (time, x, y) of the previous left press
        self.down = set()               # normalised keys the client currently holds

    def check(self, ev, now=None):
        now = time.time() if now is None else now
        t = ev.get("t")
        reason = "client flagged this action as an application launch" if ev.get("launch") else None
        if t == "md" and ev.get("b", 1) == 1:
            x, y = float(ev.get("x", 0)), float(ev.get("y", 0))
            for name, (x0, y0, x1, y1) in self.regions:
                if x0 <= x <= x1 and y0 <= y <= y1 and reason is None:
                    reason = f"click in {name}"
            lc = self.last_click
            if (lc and now - lc[0] <= DOUBLE_CLICK_S and abs(x - lc[1]) <= DOUBLE_CLICK_DIST
                    and abs(y - lc[2]) <= DOUBLE_CLICK_DIST):
                reason = reason or "double-click (opens a shortcut / file)"
                self.last_click = None
            else:
                self.last_click = (now, x, y)
        elif t == "kd":
            k = _norm_key(ev.get("k"))
            self.down.add(k)
            if k in LAUNCH_KEYS:
                reason = reason or "launcher key (Start menu / Spotlight)"
            else:
                for combo in LAUNCH_COMBOS:
                    if k in combo and combo <= self.down:
                        reason = reason or "launch shortcut (" + "+".join(sorted(combo)) + ")"
        elif t == "ku":
            self.down.discard(_norm_key(ev.get("k")))
        return reason


class Connection:
    """Thread-safe framed connection on top of a TCP socket."""

    def __init__(self, sock):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.sock = sock
        self._lock = threading.Lock()
        self.tx_bytes = 0
        self.rx_bytes = 0
        self.closed = False

    def send(self, mtype, payload=b""):
        data = HEADER.pack(mtype, len(payload)) + payload
        with self._lock:
            if SIM_KBPS:
                time.sleep(len(data) * 8 / (SIM_KBPS * 1000.0))
            self.sock.sendall(data)
            self.tx_bytes += len(data)

    def _read(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("peer closed the connection")
            buf += chunk
        return bytes(buf)

    def recv(self):
        mtype, length = HEADER.unpack(self._read(HEADER.size))
        if length > MAX_MSG:
            raise ConnectionError("message too large")
        payload = self._read(length) if length else b""
        self.rx_bytes += HEADER.size + length
        return mtype, payload

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ---- Group 19: Predictive Network Monitor & Adaptation -----------------------
class NetworkMonitor:
    """Predictive network condition monitor and trend predictor.

    Tracks:
      - RTT (round-trip time in ms) via high-resolution heartbeats
      - Jitter (RFC 3550 style EWMA variance in ms)
      - Available throughput (rolling bits per second)
      - Screen transmission delay (time spent in capture/encode/send in ms)
      - Packet loss: 'N/A' (reliable byte stream over TCP has no application-level loss)

    Predicts short-term condition (0.5 - 1.0s horizon):
      - 'Stable', 'Deteriorating', or 'Recovering'
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.rtt_samples = collections.deque(maxlen=40)  # (perf_counter, rtt_ms)
        self.fast_rtt = None      # EWMA alpha = 0.35
        self.slow_rtt = None      # EWMA alpha = 0.10
        self.current_rtt = None   # EWMA alpha = 0.25 (for smooth Lag display)
        self.last_rtt_sample = None
        self.jitter_ms = None     # RFC 3550 jitter
        
        self.tx_history = collections.deque(maxlen=120)  # (perf_counter, bytes)
        self.screen_delay_ms = None
        self.last_prediction = "Stable"
        self.last_status = "Stable"
        self.app_loss_pct = None  # None -> "N/A", float -> measured app-level loss %

    def record_packet_loss(self, loss_pct: Optional[float]):
        with self._lock:
            self.app_loss_pct = loss_pct

    def record_heartbeat_rtt(self, rtt_ms: float):
        with self._lock:
            if rtt_ms < 0:
                return
            now = time.perf_counter()
            self.rtt_samples.append((now, rtt_ms))
            
            # Update EWMAs
            if self.fast_rtt is None:
                self.fast_rtt = rtt_ms
                self.slow_rtt = rtt_ms
                self.current_rtt = rtt_ms
            else:
                self.fast_rtt = 0.35 * rtt_ms + 0.65 * self.fast_rtt
                self.slow_rtt = 0.10 * rtt_ms + 0.90 * self.slow_rtt
                self.current_rtt = 0.25 * rtt_ms + 0.75 * self.current_rtt
                
            # Jitter calculation RFC 3550: J = J + (|D| - J) / 16
            if self.last_rtt_sample is not None:
                d = abs(rtt_ms - self.last_rtt_sample)
                if self.jitter_ms is None:
                    self.jitter_ms = d
                else:
                    self.jitter_ms += (d - self.jitter_ms) / 16.0
            self.last_rtt_sample = rtt_ms

    def record_bytes_sent(self, nbytes: int):
        with self._lock:
            self.tx_history.append((time.perf_counter(), nbytes))

    def record_screen_delay(self, delay_ms: float):
        with self._lock:
            if self.screen_delay_ms is None:
                self.screen_delay_ms = delay_ms
            else:
                self.screen_delay_ms = 0.3 * delay_ms + 0.7 * self.screen_delay_ms

    def get_bandwidth_bps(self) -> float:
        with self._lock:
            now = time.perf_counter()
            while self.tx_history and now - self.tx_history[0][0] > 2.0:
                self.tx_history.popleft()
            if len(self.tx_history) < 2:
                return 0.0
            dt = self.tx_history[-1][0] - self.tx_history[0][0]
            if dt < 0.05:
                return 0.0
            total_b = sum(b for _, b in self.tx_history)
            return (total_b * 8.0) / dt

    def predict(self):
        with self._lock:
            if self.fast_rtt is None or self.slow_rtt is None:
                return "Stable", "Stable"
            
            now = time.perf_counter()
            while self.rtt_samples and now - self.rtt_samples[0][0] > 5.0:
                self.rtt_samples.popleft()
                
            diff = self.fast_rtt - self.slow_rtt
            recent_1s = [val for ts, val in self.rtt_samples if now - ts <= 1.0]
            slope = (recent_1s[-1] - recent_1s[0]) if len(recent_1s) >= 2 else 0.0
            
            # Deterioration criteria:
            # 1. Fast EWMA climbs notably above slow EWMA
            # 2. Or slope climbs > 15ms in 1 second
            # 3. Or screen transmission delay spikes > 150ms
            if ((diff > 6.0 and self.fast_rtt > 1.15 * self.slow_rtt) or
                slope > 15.0 or
                (self.screen_delay_ms and self.screen_delay_ms > 150.0)):
                pred = "Deteriorating"
                status = "Degraded" if self.fast_rtt > 150.0 else "Fair"
            # Recovery criteria:
            # Fast EWMA drops notably below slow EWMA
            # Or negative slope and slow RTT was elevated
            elif ((diff < -5.0 and self.fast_rtt < 0.88 * self.slow_rtt) or
                  (slope < -10.0 and self.slow_rtt > 30.0)):
                pred = "Recovering"
                status = "Fair" if self.fast_rtt > 80.0 else "Stable"
            else:
                pred = "Stable"
                if self.fast_rtt < 80.0:
                    status = "Stable"
                elif self.fast_rtt < 200.0:
                    status = "Fair"
                else:
                    status = "Degraded"
                    
            self.last_status, self.last_prediction = status, pred
            return status, pred

    def get_summary(self) -> dict:
        status, pred = self.predict()
        bw_bps = self.get_bandwidth_bps()
        if bw_bps >= 1_000_000:
            bw_str = f"{bw_bps / 1_000_000:.1f} Mbps"
        elif bw_bps >= 1_000:
            bw_str = f"{bw_bps / 1_000:.1f} Kbps"
        else:
            bw_str = f"{bw_bps:.0f} bps"
        with self._lock:
            loss_str = f"{self.app_loss_pct:.1f}%" if self.app_loss_pct is not None else "N/A"
            
        return {
            "rtt_ms": round(self.current_rtt, 1) if self.current_rtt is not None else None,
            "jitter_ms": round(self.jitter_ms, 1) if self.jitter_ms is not None else None,
            "bandwidth_bps": bw_bps,
            "bandwidth_str": bw_str,
            "packet_loss": loss_str,
            "status": status,
            "prediction": pred,
            "screen_delay_ms": round(self.screen_delay_ms, 1) if self.screen_delay_ms is not None else None,
        }


# ---- Feature 3: Host Resource Monitor & Adaptive Optimization Engine ---------
class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_ulong),
        ("dwHighDateTime", ctypes.c_ulong),
    ]


class ResourceMonitor:
    """Lightweight host CPU and memory monitor using psutil or native Windows OS APIs."""

    def __init__(self, min_interval: float = 0.8, min_interval_s: Optional[float] = None):
        self._lock = threading.Lock()
        self.min_interval = float(min_interval_s) if min_interval_s is not None else float(min_interval)
        self._last_check = 0.0
        self.cpu_percent = 0.0
        self.mem_percent = 0.0
        self.mem_avail_mb = 4096.0
        self.mem_total_mb = 8192.0
        self.measured = False
        self._sim_override = None  # Optional dict for deterministic testing
        self._prev_cpu_times: Optional[Tuple[int, int, int]] = None

        if HAS_PSUTIL:
            try:
                psutil.cpu_percent(interval=None)
            except Exception:
                pass
        elif sys.platform == "win32":
            self._prev_cpu_times = self._read_win32_cpu_times()

    @staticmethod
    def _read_win32_cpu_times() -> Optional[Tuple[int, int, int]]:
        try:
            idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
            if ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            ):
                i_val = (idle.dwHighDateTime << 32) | idle.dwLowDateTime
                k_val = (kernel.dwHighDateTime << 32) | kernel.dwLowDateTime
                u_val = (user.dwHighDateTime << 32) | user.dwLowDateTime
                return (i_val, k_val, u_val)
        except Exception:
            pass
        return None

    def _sample_win32_fallback(self) -> bool:
        ok = False
        try:
            ms = _MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                self.mem_percent = float(ms.dwMemoryLoad)
                self.mem_avail_mb = float(ms.ullAvailPhys) / (1024.0 * 1024.0)
                self.mem_total_mb = float(ms.ullTotalPhys) / (1024.0 * 1024.0)
                ok = True
        except Exception:
            pass

        cur = self._read_win32_cpu_times()
        if cur is not None:
            if self._prev_cpu_times is None:
                self._prev_cpu_times = cur
                time.sleep(0.015)
                cur = self._read_win32_cpu_times() or cur
            prev = self._prev_cpu_times
            self._prev_cpu_times = cur
            d_idle = cur[0] - prev[0]
            d_total = (cur[1] - prev[1]) + (cur[2] - prev[2])
            if d_total > 0:
                busy = max(0, d_total - d_idle)
                self.cpu_percent = min(100.0, max(0.0, (busy / float(d_total)) * 100.0))
            ok = True
        return ok

    def set_simulated_resources(self, cpu_percent=None, mem_percent=None, mem_avail_mb=None):
        """Allow deterministic unit tests to inject simulated host resource pressure."""
        with self._lock:
            if cpu_percent is None and mem_percent is None and mem_avail_mb is None:
                self._sim_override = None
            else:
                self._sim_override = {
                    "cpu_percent": float(cpu_percent if cpu_percent is not None else 15.0),
                    "mem_percent": float(mem_percent if mem_percent is not None else 45.0),
                    "mem_avail_mb": float(mem_avail_mb if mem_avail_mb is not None else 4096.0),
                }
                self.cpu_percent = self._sim_override["cpu_percent"]
                self.mem_percent = self._sim_override["mem_percent"]
                self.mem_avail_mb = self._sim_override["mem_avail_mb"]
                self.measured = True

    def sample(self, force: bool = False) -> dict:
        with self._lock:
            if self._sim_override is not None:
                return {
                    "cpu_percent": round(self.cpu_percent, 1),
                    "mem_percent": round(self.mem_percent, 1),
                    "memory_percent": round(self.mem_percent, 1),
                    "mem_avail_mb": round(self.mem_avail_mb, 0),
                    "memory_avail_mb": round(self.mem_avail_mb, 0),
                    "measured": True,
                }
            now = time.perf_counter()
            if force or not self.measured or (now - self._last_check >= self.min_interval):
                self._last_check = now
                if HAS_PSUTIL:
                    try:
                        self.cpu_percent = float(psutil.cpu_percent(interval=None))
                        vm = psutil.virtual_memory()
                        self.mem_percent = float(vm.percent)
                        self.mem_avail_mb = float(vm.available) / (1024.0 * 1024.0)
                        self.mem_total_mb = float(vm.total) / (1024.0 * 1024.0)
                        self.measured = True
                    except Exception:
                        pass
                elif sys.platform == "win32":
                    if self._sample_win32_fallback():
                        self.measured = True
            mem_p = round(self.mem_percent, 1) if self.measured else None
            mem_a = round(self.mem_avail_mb, 0) if self.measured else None
            return {
                "cpu_percent": round(self.cpu_percent, 1) if self.measured else None,
                "mem_percent": mem_p,
                "memory_percent": mem_p,
                "mem_avail_mb": mem_a,
                "memory_avail_mb": mem_a,
                "measured": self.measured,
            }


class ResourceOptimizationEngine:
    """Resource-aware remote desktop optimization engine.

    Combines host CPU/memory utilization with network RTT, jitter, bandwidth,
    and packet recovery loss to select an operational profile and adaptation
    parameters with hysteresis to avoid oscillation.
    """

    # Adaptation ladder: (JPEG quality, scale factor, max FPS)
    DEFAULT_LEVELS = [
        (30, 0.40, 8),   # Level 0: Recovery Mode (minimum bandwidth/CPU)
        (40, 0.50, 10),  # Level 1: Recovery / Heavy Resource Saving
        (50, 0.60, 12),  # Level 2: Resource Saving
        (60, 0.75, 15),  # Level 3: Balanced
        (75, 0.90, 20),  # Level 4: High Performance
        (85, 1.00, 25),  # Level 5: High Performance (maximum quality)
    ]

    def __init__(self, levels=None):
        self._lock = threading.Lock()
        self.levels = list(levels) if levels else list(self.DEFAULT_LEVELS)
        self.profile = PROFILE_HIGH_PERF
        self.level = len(self.levels) - 2  # Start at Level 4
        self.last_adjustment_time = 0.0
        self.stable_cycles = 0
        self.adaptation_events = 0
        self.unchanged_streak = 0
        self.change_threshold = 8
        self.bandwidth_saved_bytes = 0

    def evaluate(self,
                 cpu_pct: Optional[float],
                 mem_pct: Optional[float],
                 mem_avail_mb: Optional[float],
                 rtt_ms: Optional[float],
                 net_status: str,
                 net_pred: str,
                 screen_delay_ms: Optional[float] = None,
                 loss_pct: float = 0.0,
                 conn_state: str = STATE_CONNECTED,
                 mode: str = "auto",
                 now: Optional[float] = None) -> dict:
        with self._lock:
            now = time.time() if now is None else now
            cpu = cpu_pct if cpu_pct is not None else 20.0
            mem = mem_pct if mem_pct is not None else 50.0
            avail = mem_avail_mb if mem_avail_mb is not None else 2048.0
            rtt = rtt_ms if rtt_ms is not None else 20.0
            delay = screen_delay_ms if screen_delay_ms is not None else 20.0

            # 1. Determine target operational profile based on combined conditions
            if (conn_state in (STATE_UNSTABLE, STATE_RECONNECTING, STATE_SYNCHRONIZING) or
                    loss_pct >= 3.0 or rtt >= 220.0 or
                    (net_pred == "Deteriorating" and (rtt >= 140.0 or delay >= 180.0))):
                target_profile = PROFILE_RECOVERY
                max_allowed_level = 1
                min_allowed_level = 0
                target_threshold = 14
            elif (cpu >= 82.0 or mem >= 90.0 or avail < 350.0 or
                    (delay >= 160.0 and cpu >= 70.0)):
                target_profile = PROFILE_RESOURCE_SAVING
                max_allowed_level = 2
                min_allowed_level = 1
                target_threshold = 12
            elif (cpu >= 65.0 or mem >= 80.0 or avail < 600.0 or
                    rtt >= 75.0 or loss_pct >= 1.0 or net_status == "Fair" or
                    net_pred == "Deteriorating"):
                target_profile = PROFILE_BALANCED
                max_allowed_level = 3
                min_allowed_level = 2
                target_threshold = 10
            else:
                target_profile = PROFILE_HIGH_PERF
                max_allowed_level = len(self.levels) - 1
                min_allowed_level = 4
                target_threshold = 8

            if mode != "auto":
                fixed_lvl = max(0, min(len(self.levels) - 1, int(mode)))
                self.level = fixed_lvl
                self.profile = target_profile
                self.change_threshold = target_threshold
                q, sc, fps = self.levels[self.level]
                return {
                    "profile": self.profile,
                    "level": self.level,
                    "quality": q,
                    "scale": sc,
                    "fps": fps,
                    "change_threshold": self.change_threshold,
                    "adaptation_events": self.adaptation_events,
                    "changed": False,
                }

            old_level = self.level
            old_profile = self.profile
            changed = False

            # Need to downgrade?
            need_downgrade = (
                self.level > max_allowed_level or
                target_profile == PROFILE_RECOVERY or
                net_pred == "Deteriorating" or
                cpu >= 85.0 or
                rtt > 250.0 or
                delay > 200.0
            )
            # Can upgrade?
            can_upgrade = (
                self.level < max_allowed_level and
                net_pred in ("Stable", "Recovering") and
                conn_state == STATE_CONNECTED and
                cpu < 72.0 and
                mem < 85.0 and
                rtt < 120.0 and
                delay < 100.0 and
                loss_pct < 1.5
            )

            if need_downgrade:
                self.stable_cycles = 0
                if now - self.last_adjustment_time >= 1.0:
                    if self.level > max_allowed_level:
                        self.level = min(max_allowed_level, max(0, self.level - 1))
                    elif self.level > min_allowed_level and (net_pred == "Deteriorating" or cpu >= 85.0 or rtt > 250.0):
                        self.level = max(0, self.level - 1)
                    self.profile = target_profile
                    self.change_threshold = target_threshold
                    if self.level != old_level or self.profile != old_profile:
                        self.last_adjustment_time = now
                        self.adaptation_events += 1
                        changed = True
            elif can_upgrade:
                self.stable_cycles += 1
                if self.stable_cycles >= 3 and (now - self.last_adjustment_time >= 2.5):
                    self.level = min(max_allowed_level, self.level + 1)
                    self.profile = target_profile
                    self.change_threshold = target_threshold
                    self.stable_cycles = 0
                    if self.level != old_level or self.profile != old_profile:
                        self.last_adjustment_time = now
                        self.adaptation_events += 1
                        changed = True
            else:
                self.stable_cycles = 0
                if self.profile != target_profile and (now - self.last_adjustment_time >= 1.5):
                    self.profile = target_profile
                    self.change_threshold = target_threshold
                    self.last_adjustment_time = now
                    self.adaptation_events += 1
                    changed = True

            q, sc, fps = self.levels[self.level]
            # Static screen frame-rate backoff in Resource Saving or idle desktop
            effective_fps = fps
            if self.unchanged_streak >= 10:
                effective_fps = max(4, fps // 2)
            elif self.unchanged_streak >= 5 and self.profile == PROFILE_RESOURCE_SAVING:
                effective_fps = max(5, int(fps * 0.6))

            return {
                "profile": self.profile,
                "level": self.level,
                "quality": q,
                "scale": sc,
                "fps": fps,
                "effective_fps": effective_fps,
                "change_threshold": self.change_threshold,
                "adaptation_events": self.adaptation_events,
                "changed": changed,
            }

    def record_frame_activity(self, changed_tiles: int, saved_bytes: int = 0):
        with self._lock:
            if changed_tiles == 0:
                self.unchanged_streak += 1
            else:
                self.unchanged_streak = 0
            if saved_bytes > 0:
                self.bandwidth_saved_bytes += saved_bytes


# ---- Feature 2: Fault-Tolerant Session Continuity Manager -------------------
class SessionContinuityManager:
    """Manages session identity, epochs, connection states, resume tokens,
    exponential backoff, and input deduplication across reconnections.
    """

    def __init__(self, session_id: Optional[str] = None, resume_token: Optional[str] = None,
                 is_host: bool = True, max_retries: int = 8):
        self._lock = threading.Lock()
        self.is_host = is_host
        self.session_id = session_id if session_id is not None else (secrets.token_hex(8) if is_host else "")
        self.resume_token = resume_token if resume_token is not None else (secrets.token_hex(16) if is_host else "")
        self.epoch = 1
        self.state = STATE_DISCONNECTED
        self.session_start_ts = time.time()
        self.last_heartbeat_ts = time.time()
        self.disconnect_start_ts: Optional[float] = None
        self.sync_start_ts: Optional[float] = None
        self.max_retries = max_retries
        self.reconnect_attempts = 0

        # Reconnection & continuity telemetry
        self.total_disconnections = 0
        self.successful_reconnections = 0
        self.reconnect_durations_ms = collections.deque(maxlen=50)
        self.avg_reconnection_duration_ms: Optional[float] = None
        self.last_reconnection_duration_ms: Optional[float] = None
        self.sync_completion_time_ms: Optional[float] = None

        # Input deduplication & epoch safety (Host side)
        self.last_executed_input_id = 0
        self.last_executed_high_id = 0
        self.last_executed_mm_id = 0
        self._executed_ids = set()
        self._executed_order = collections.deque(maxlen=1000)
        self.duplicate_inputs_prevented = 0
        self.stale_inputs_discarded = 0
        self.old_epoch_inputs_rejected = 0

    def init_from_host(self, session_id: str, resume_token: str, epoch: int = 1):
        with self._lock:
            self.session_id = str(session_id)
            self.resume_token = str(resume_token)
            self.epoch = int(epoch)
            self.state = STATE_CONNECTED
            self.reconnect_attempts = 0
            self.last_heartbeat_ts = time.time()
            if self.sync_completion_time_ms is None and self.sync_start_ts is None:
                self.sync_start_ts = time.perf_counter()

    def can_attempt_reconnect(self) -> bool:
        with self._lock:
            return bool(self.session_id) and (self.reconnect_attempts < self.max_retries)

    def on_disconnect_detected(self):
        self.set_state(STATE_RECONNECTING)

    def next_backoff_delay(self) -> float:
        with self._lock:
            delay = self.get_backoff_delay(self.reconnect_attempts)
            self.reconnect_attempts += 1
            return delay

    def on_reconnect_success(self, new_epoch: int):
        with self._lock:
            self.epoch = int(new_epoch)
            self.reconnect_attempts = 0
            self.last_heartbeat_ts = time.time()
        self.set_state(STATE_SYNCHRONIZING)

    def on_sync_completed(self):
        with self._lock:
            if self.sync_start_ts is not None:
                self.sync_completion_time_ms = (time.perf_counter() - self.sync_start_ts) * 1000.0
                self.sync_start_ts = None
        self.set_state(STATE_CONNECTED)

    def mark_disconnected(self):
        self.set_state(STATE_DISCONNECTED)

    def record_heartbeat(self):
        with self._lock:
            self.last_heartbeat_ts = time.time()
            if self.state == STATE_UNSTABLE:
                self.state = STATE_CONNECTED

    def evaluate_health(self, unstable_after_s: float = 2.0) -> str:
        with self._lock:
            if self.state in (STATE_CONNECTED, STATE_UNSTABLE):
                idle = time.time() - self.last_heartbeat_ts
                if idle >= unstable_after_s:
                    self.state = STATE_UNSTABLE
                else:
                    self.state = STATE_CONNECTED
            return self.state

    def set_state(self, new_state: str):
        with self._lock:
            if new_state not in VALID_CONN_STATES:
                return
            now = time.perf_counter()
            prev_state = self.state
            if new_state == STATE_RECONNECTING and prev_state != STATE_RECONNECTING:
                self.total_disconnections += 1
                self.disconnect_start_ts = now
            elif new_state == STATE_SYNCHRONIZING:
                self.sync_start_ts = now
                if self.disconnect_start_ts is not None:
                    dur_ms = (now - self.disconnect_start_ts) * 1000.0
                    self.last_reconnection_duration_ms = dur_ms
                    self.reconnect_durations_ms.append(dur_ms)
                    self.avg_reconnection_duration_ms = (
                        sum(self.reconnect_durations_ms) / len(self.reconnect_durations_ms)
                    )
                    self.successful_reconnections += 1
                    self.disconnect_start_ts = None
            elif new_state == STATE_CONNECTED:
                if prev_state == STATE_DISCONNECTED and self.sync_completion_time_ms is None:
                    if self.sync_start_ts is None:
                        self.sync_start_ts = now
                elif self.sync_start_ts is not None:
                    self.sync_completion_time_ms = (now - self.sync_start_ts) * 1000.0
                    self.sync_start_ts = None
                if self.disconnect_start_ts is not None:
                    dur_ms = (now - self.disconnect_start_ts) * 1000.0
                    self.last_reconnection_duration_ms = dur_ms
                    self.reconnect_durations_ms.append(dur_ms)
                    self.avg_reconnection_duration_ms = (
                        sum(self.reconnect_durations_ms) / len(self.reconnect_durations_ms)
                    )
                    self.successful_reconnections += 1
                    self.disconnect_start_ts = None
            self.state = new_state

    def advance_epoch(self) -> int:
        with self._lock:
            self.epoch += 1
            return self.epoch

    def create_resume_token_digest(self, nonce: bytes) -> str:
        return hmac.new(self.resume_token.encode("utf-8"), nonce, hashlib.sha256).hexdigest()

    def verify_resume_request(self, req: dict, nonce: bytes) -> bool:
        if not isinstance(req, dict):
            return False
        if req.get("session_id") != self.session_id or not self.session_id:
            return False
        if "token_hmac" in req:
            expected = self.create_resume_token_digest(nonce)
            provided = str(req.get("token_hmac", ""))
            return hmac.compare_digest(expected, provided)
        if "token" in req:
            return hmac.compare_digest(self.resume_token, str(req.get("token", "")))
        return False

    @staticmethod
    def get_backoff_delay(attempt: int, base: float = 0.25, factor: float = 1.8, max_delay: float = 4.0) -> float:
        return min(max_delay, base * (factor ** max(0, attempt)))

    def check_and_record_input(self, ev: dict, max_age_s: float = 5.0) -> Tuple[bool, str]:
        """Validate input operation epoch, sequence ID deduplication, and staleness.

        Returns (accepted: bool, reason: str).
        """
        with self._lock:
            ev_epoch = ev.get("epoch")
            if ev_epoch is not None and int(ev_epoch) < self.epoch:
                self.old_epoch_inputs_rejected += 1
                self.stale_inputs_discarded += 1
                return False, "old_epoch"

            t = ev.get("t")
            ev_id = ev.get("id")
            if ev_id is not None:
                ev_id = int(ev_id)
                if ev_id in self._executed_ids:
                    self.duplicate_inputs_prevented += 1
                    return False, "duplicate"
                if t == "mm" and ev_id <= self.last_executed_mm_id:
                    self.duplicate_inputs_prevented += 1
                    return False, "duplicate"
                if t != "mm" and ev_id <= self.last_executed_high_id:
                    self.duplicate_inputs_prevented += 1
                    return False, "duplicate"

            # Check staleness if event carries a client timestamp and is a non-release event
            ev_ts = ev.get("client_ts")
            if ev_ts is not None and t not in ("ku", "mu"):
                age = time.time() - float(ev_ts)
                if age > max_age_s:
                    self.stale_inputs_discarded += 1
                    return False, "stale"

            if ev_id is not None:
                if len(self._executed_order) >= self._executed_order.maxlen:
                    oldest = self._executed_order.popleft()
                    self._executed_ids.discard(oldest)
                self._executed_order.append(ev_id)
                self._executed_ids.add(ev_id)
                if ev_id > self.last_executed_input_id:
                    self.last_executed_input_id = ev_id
                if t == "mm":
                    if ev_id > self.last_executed_mm_id:
                        self.last_executed_mm_id = ev_id
                else:
                    if ev_id > self.last_executed_high_id:
                        self.last_executed_high_id = ev_id

            return True, "ok"

    def get_uptime_s(self) -> float:
        return max(0.0, time.time() - self.session_start_ts)

    def get_summary(self) -> dict:
        with self._lock:
            avg_rec = round(self.avg_reconnection_duration_ms, 1) if self.avg_reconnection_duration_ms is not None else 0.0
            sync_ms = round(self.sync_completion_time_ms, 1) if self.sync_completion_time_ms is not None else 0.0
            return {
                "session_id": self.session_id,
                "epoch": self.epoch,
                "connection_state": self.state,
                "total_disconnections": self.total_disconnections,
                "successful_reconnections": self.successful_reconnections,
                "avg_reconnection_duration_ms": (
                    round(self.avg_reconnection_duration_ms, 1)
                    if self.avg_reconnection_duration_ms is not None else None
                ),
                "avg_reconnect_ms": avg_rec,
                "last_reconnection_duration_ms": (
                    round(self.last_reconnection_duration_ms, 1)
                    if self.last_reconnection_duration_ms is not None else None
                ),
                "sync_completion_time_ms": (
                    round(self.sync_completion_time_ms, 1)
                    if self.sync_completion_time_ms is not None else None
                ),
                "sync_completion_ms": sync_ms,
                "session_uptime_s": round(self.get_uptime_s(), 1),
                "duplicate_inputs_prevented": self.duplicate_inputs_prevented,
                "stale_inputs_discarded": self.stale_inputs_discarded,
                "old_epoch_inputs_rejected": self.old_epoch_inputs_rejected,
            }

    def get_stats(self) -> dict:
        return self.get_summary()


# ---- Group 19 & Feature 4: Priority-Based Input Scheduler & Coalescer --------
class InputPriorityQueue:
    """Bounded, priority-aware input queue with context-aware mouse move coalescing.

    Priority levels:
      - High: Keyboard press/release (kd, ku), Mouse button press/release (md, mu),
              and active drag/drawing mouse movements (ordered between md and mu)
      - Medium: Mouse scrolling (ms)
      - Low: Normal mouse movement (mm) - coalesced into the latest position
    """

    def __init__(self, maxsize: int = 500, drag_waypoint_threshold: float = 0.008,
                 stale_timeout_s: float = 3.0, move_coalesce_interval_s: float = 0.025):
        self.maxsize = maxsize
        self.drag_waypoint_threshold = drag_waypoint_threshold
        self.stale_timeout_s = stale_timeout_s
        self.move_coalesce_interval_s = move_coalesce_interval_s
        self._last_move_tx_ns = 0
        self._lock = threading.Lock()
        self._not_empty = threading.Condition(self._lock)
        
        # High priority: (ev, enq_ns) for kd, ku, md, mu, and drag mm
        self._high_q = collections.deque()
        # Medium priority: (ev, enq_ns) for mouse scroll (ms)
        self._med_q = collections.deque()
        # Low priority: (ev, enq_ns) for pending latest normal mouse move (mm)
        self._pending_move = None
        # Urgent commands: config, keyframe request, etc.
        self._cmd_q = collections.deque()
        # Background telemetry/recovery commands (never block interactive input)
        self._bg_cmd_q = collections.deque()

        # Context tracking for intelligent drag/click-aware coalescing
        self._buttons_down = set()
        self._keys_down = set()
        self._seen_ids = set()
        self._seen_ids_order = collections.deque(maxlen=1000)
        self.current_epoch = 1

        # Counters & live metrics
        self.mouse_moves_received = 0
        self.mouse_moves_transmitted = 0
        self.mouse_moves_coalesced = 0
        self.events_processed = 0
        self.duplicate_events_prevented = 0
        self.stale_events_discarded = 0
        self.queue_overflow_incidents = 0
        self.max_queue_depth = 0
        self.avg_queue_wait_ms = 0.0
        self.max_queue_wait_ms = 0.0
        self._wait_samples = 0
        self.closed = False

    def set_epoch(self, epoch: int):
        with self._lock:
            self.current_epoch = int(epoch)

    def _input_depth_unlocked(self) -> int:
        return (len(self._high_q) + len(self._med_q) +
                (1 if self._pending_move is not None else 0))

    def _evict_one_high_unlocked(self):
        """Evict one lower-importance item from _high_q without ever dropping ku or mu."""
        # 1. Prefer evicting an older intermediate drag movement (mm) first
        for i, (item, _) in enumerate(self._high_q):
            if item.get("t") == "mm":
                del self._high_q[i]
                return True
        # 2. Otherwise evict an older press (kd, md), never a release (ku, mu)
        for i, (item, _) in enumerate(self._high_q):
            if item.get("t") not in ("ku", "mu"):
                del self._high_q[i]
                return True
        return False

    def put_input(self, ev: dict):
        with self._lock:
            if self.closed:
                return
            now_ns = time.perf_counter_ns()

            # Reject events from an older session epoch
            ev_epoch = ev.get("epoch")
            if ev_epoch is not None and int(ev_epoch) < self.current_epoch:
                self.stale_events_discarded += 1
                return

            # Deduplicate if event already carries an assigned sequence ID
            ev_id = ev.get("id")
            if ev_id is not None:
                if ev_id in self._seen_ids:
                    self.duplicate_events_prevented += 1
                    return
                if len(self._seen_ids_order) >= self._seen_ids_order.maxlen:
                    oldest = self._seen_ids_order.popleft()
                    self._seen_ids.discard(oldest)
                self._seen_ids_order.append(ev_id)
                self._seen_ids.add(ev_id)

            t = ev.get("t")
            if t in ("kd", "ku", "md", "mu"):
                if t == "md":
                    self._buttons_down.add(ev.get("b", 1))
                    # Synchronize any pre-existing normal pending move so it cannot
                    # pull the cursor back to an obsolete pre-click location later.
                    if self._pending_move is not None and "x" in ev and "y" in ev:
                        pm_ev, pm_ts = self._pending_move
                        pm_copy = dict(pm_ev)
                        pm_copy["x"] = ev["x"]
                        pm_copy["y"] = ev["y"]
                        self._pending_move = (pm_copy, pm_ts)
                elif t == "mu":
                    self._buttons_down.discard(ev.get("b", 1))
                    if self._pending_move is not None and "x" in ev and "y" in ev:
                        pm_ev, pm_ts = self._pending_move
                        pm_copy = dict(pm_ev)
                        pm_copy["x"] = ev["x"]
                        pm_copy["y"] = ev["y"]
                        self._pending_move = (pm_copy, pm_ts)
                elif t == "kd":
                    k = ev.get("k")
                    if k:
                        self._keys_down.add(k)
                elif t == "ku":
                    k = ev.get("k")
                    if k:
                        self._keys_down.discard(k)

                # Bound queue but never drop releases (ku, mu)
                if len(self._high_q) >= self.maxsize:
                    self.queue_overflow_incidents += 1
                    self._evict_one_high_unlocked()
                self._high_q.append((ev, now_ns))

            elif t == "ms":
                if len(self._med_q) >= 100:
                    self.queue_overflow_incidents += 1
                    self._med_q.popleft()
                self._med_q.append((ev, now_ns))

            elif t == "mm":
                self.mouse_moves_received += 1
                is_dragging = bool(self._buttons_down) or bool(ev.get("drag"))
                if is_dragging:
                    if self._pending_move is not None:
                        self._pending_move = None
                        self.mouse_moves_coalesced += 1
                    # Context-aware drag/drawing handling:
                    # Keep drag moves strictly ordered in _high_q between md and mu!
                    # Coalesce consecutive drag moves only if the step is tiny
                    # (< drag_waypoint_threshold) or queue is congested, preserving
                    # drawing waypoints while always keeping the final position exact.
                    thresh = (self.drag_waypoint_threshold * 0.5
                              if ev.get("drawing") else self.drag_waypoint_threshold)
                    coalesced_in_drag = False
                    if self._high_q and self._high_q[-1][0].get("t") == "mm":
                        prev_ev, _ = self._high_q[-1]
                        dx = float(ev.get("x", 0.0)) - float(prev_ev.get("x", 0.0))
                        dy = float(ev.get("y", 0.0)) - float(prev_ev.get("y", 0.0))
                        dist = math.hypot(dx, dy)
                        if dist < thresh or len(self._high_q) >= max(4, self.maxsize // 2):
                            self._high_q[-1] = (ev, now_ns)
                            self.mouse_moves_coalesced += 1
                            coalesced_in_drag = True
                    if not coalesced_in_drag:
                        if len(self._high_q) >= self.maxsize:
                            self.queue_overflow_incidents += 1
                            self._evict_one_high_unlocked()
                        self._high_q.append((ev, now_ns))
                else:
                    # Normal pointer movement: coalesce consecutive moves into latest position
                    if self._pending_move is not None:
                        self.mouse_moves_coalesced += 1
                    self._pending_move = (ev, now_ns)

            depth = self._input_depth_unlocked()
            if depth > self.max_queue_depth:
                self.max_queue_depth = depth
            self._not_empty.notify()

    def put_cmd(self, mtype: int, payload: bytes, background: bool = False, urgent: Optional[bool] = None):
        if urgent is not None:
            background = not urgent
        with self._lock:
            if not self.closed:
                if background or (urgent is None and mtype in (INPUT_STATS, REGION_ACK, RECOVERY_REQ)):
                    if len(self._bg_cmd_q) >= 128:
                        self._bg_cmd_q.popleft()
                    self._bg_cmd_q.append((mtype, payload))
                else:
                    self._cmd_q.append((mtype, payload))
                self._not_empty.notify()

    def _record_wait_unlocked(self, enq_ns: int):
        wait_ms = max(0.0, (time.perf_counter_ns() - enq_ns) / 1_000_000.0)
        if wait_ms > self.max_queue_wait_ms:
            self.max_queue_wait_ms = wait_ms
        self._wait_samples += 1
        if self._wait_samples == 1:
            self.avg_queue_wait_ms = wait_ms
        else:
            self.avg_queue_wait_ms = 0.85 * self.avg_queue_wait_ms + 0.15 * wait_ms

    def get(self, timeout: float = 0.5):
        with self._lock:
            endtime = time.time() + timeout
            while not self.closed:
                if self._cmd_q:
                    return self._cmd_q.popleft()
                while self._high_q:
                    ev, enq_ns = self._high_q.popleft()
                    age_s = (time.perf_counter_ns() - enq_ns) / 1_000_000_000.0
                    # Discard stale intermediate drag moves if queued past stale_timeout_s
                    if ev.get("t") == "mm" and age_s > self.stale_timeout_s and self._high_q:
                        self.stale_events_discarded += 1
                        continue
                    self._record_wait_unlocked(enq_ns)
                    self.events_processed += 1
                    if ev.get("t") == "mm":
                        self.mouse_moves_transmitted += 1
                    return (INPUT, json.dumps(ev).encode())
                while self._med_q:
                    ev, enq_ns = self._med_q.popleft()
                    age_s = (time.perf_counter_ns() - enq_ns) / 1_000_000_000.0
                    if age_s > self.stale_timeout_s:
                        self.stale_events_discarded += 1
                        continue
                    self._record_wait_unlocked(enq_ns)
                    self.events_processed += 1
                    return (INPUT, json.dumps(ev).encode())
                if self._pending_move is not None:
                    if self.move_coalesce_interval_s > 0.0 and timeout >= 0.1 and self._last_move_tx_ns > 0:
                        elapsed_s = (time.perf_counter_ns() - self._last_move_tx_ns) / 1_000_000_000.0
                        if elapsed_s < self.move_coalesce_interval_s:
                            wait_s = min(endtime - time.time(), self.move_coalesce_interval_s - elapsed_s)
                            if wait_s > 0.001:
                                self._not_empty.wait(wait_s)
                                continue
                    ev, enq_ns = self._pending_move
                    self._pending_move = None
                    self._last_move_tx_ns = time.perf_counter_ns()
                    self._record_wait_unlocked(enq_ns)
                    self.events_processed += 1
                    self.mouse_moves_transmitted += 1
                    return (INPUT, json.dumps(ev).encode())
                if self._bg_cmd_q:
                    return self._bg_cmd_q.popleft()
                    
                remaining = endtime - time.time()
                if remaining <= 0:
                    raise queue.Empty
                self._not_empty.wait(remaining)
            raise queue.Empty

    def reconcile_on_reconnect(self, new_epoch: int) -> List[dict]:
        """Safely drain stale unexecuted input events across a reconnection boundary.

        Never blindly replays an old queue; instead discards stale movements,
        scrolls, and old presses while generating clean release events for any
        keys or mouse buttons that were logically held down.
        """
        with self._lock:
            self.current_epoch = new_epoch
            discarded = 0
            while self._high_q:
                ev, _ = self._high_q.popleft()
                discarded += 1
            while self._med_q:
                self._med_q.popleft()
                discarded += 1
            if self._pending_move is not None:
                self._pending_move = None
                discarded += 1
            self._bg_cmd_q.clear()
            self.stale_events_discarded += discarded

            reconcile_releases = []
            for b in sorted(self._buttons_down):
                reconcile_releases.append({"t": "mu", "x": 0.5, "y": 0.5, "b": b, "epoch": new_epoch})
            for k in sorted(self._keys_down):
                reconcile_releases.append({"t": "ku", "k": k, "c": "", "epoch": new_epoch})
            self._buttons_down.clear()
            self._keys_down.clear()
            return reconcile_releases

    def reconcile_for_reconnect(self, new_epoch: int) -> List[dict]:
        return self.reconcile_on_reconnect(new_epoch)

    @property
    def qsize(self) -> int:
        with self._lock:
            return (len(self._high_q) + len(self._med_q) + 
                    (1 if self._pending_move is not None else 0) +
                    len(self._cmd_q) + len(self._bg_cmd_q))

    @property
    def mouse_queue_depth(self) -> int:
        with self._lock:
            high_mouse = sum(1 for ev, _ in self._high_q if ev.get("t") in ("md", "mu", "mm"))
            return high_mouse + len(self._med_q) + (1 if self._pending_move is not None else 0)

    @property
    def keyboard_queue_depth(self) -> int:
        with self._lock:
            return sum(1 for ev, _ in self._high_q if ev.get("t") in ("kd", "ku"))

    @property
    def coalescing_efficiency_pct(self) -> float:
        with self._lock:
            if self.mouse_moves_received <= 0:
                return 0.0
            return round((self.mouse_moves_coalesced / self.mouse_moves_received) * 100.0, 1)

    def get_stats(self) -> dict:
        with self._lock:
            high_mouse = sum(1 for ev, _ in self._high_q if ev.get("t") in ("md", "mu", "mm"))
            m_depth = high_mouse + len(self._med_q) + (1 if self._pending_move is not None else 0)
            k_depth = sum(1 for ev, _ in self._high_q if ev.get("t") in ("kd", "ku"))
            eff = (
                round((self.mouse_moves_coalesced / self.mouse_moves_received) * 100.0, 1)
                if self.mouse_moves_received > 0 else 0.0
            )
            return {
                "mouse_moves_generated": self.mouse_moves_received,
                "mouse_moves_transmitted": self.mouse_moves_transmitted,
                "mouse_moves_sent": self.mouse_moves_transmitted,
                "mouse_moves_coalesced": self.mouse_moves_coalesced,
                "coalescing_efficiency_pct": eff,
                "coalescing_reduction_pct": eff,
                "mouse_queue_depth": m_depth,
                "keyboard_queue_depth": k_depth,
                "qsize": m_depth + k_depth + len(self._cmd_q) + len(self._bg_cmd_q),
                "avg_queue_wait_ms": round(self.avg_queue_wait_ms, 2),
                "avg_queue_latency_ms": round(self.avg_queue_wait_ms, 2),
                "max_queue_latency_ms": round(self.max_queue_wait_ms, 2),
                "max_queue_depth": self.max_queue_depth,
                "events_processed": self.events_processed,
                "duplicate_events_prevented": self.duplicate_events_prevented,
                "stale_events_discarded": self.stale_events_discarded,
                "dropped_stale_events": self.stale_events_discarded,
                "queue_overflow_incidents": self.queue_overflow_incidents,
            }

    def close(self):
        with self._lock:
            self.closed = True
            self._not_empty.notify_all()


# ---- Group 19: Input Tracking and Latency Measurement -----------------------
class ClientInputTracker:
    """Tracks unique sequence IDs, session epochs, client send timestamps,
    execution ACKs, and calculates Input ACK latency and Input-to-Display response time.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._next_id = 0
        self.epoch = 1
        self._inflight = {}           # id -> {"id": id, "t": t, "t_send": perf_counter_ns(), "epoch": epoch}
        self._inflight_order = collections.deque()
        
        self.input_ack_ms = None        # EWMA of execution ACK latency
        self.input_to_display_ms = None # EWMA of input-associated display response time
        self.total_acked = 0
        self.total_displayed = 0

    def set_epoch(self, epoch: int):
        with self._lock:
            self.epoch = int(epoch)
            # Clear unacknowledged inflight timings from older epoch
            self._inflight.clear()
            self._inflight_order.clear()

    def record_send(self, ev: dict) -> int:
        with self._lock:
            self._next_id += 1
            ev_id = self._next_id
            ev["id"] = ev_id
            ev.setdefault("epoch", self.epoch)
            ev.setdefault("client_ts", time.time())
            now_ns = time.perf_counter_ns()
            self._inflight[ev_id] = {
                "id": ev_id,
                "t": ev.get("t"),
                "t_send": now_ns,
                "epoch": ev["epoch"],
            }
            self._inflight_order.append(ev_id)
            while len(self._inflight_order) > 500:
                old_id = self._inflight_order.popleft()
                self._inflight.pop(old_id, None)
            return ev_id

    def on_ack(self, ack_id: int, epoch: Optional[int] = None):
        with self._lock:
            if epoch is not None and int(epoch) < self.epoch:
                return None
            entry = self._inflight.get(ack_id)
            if entry:
                now_ns = time.perf_counter_ns()
                rtt_ms = (now_ns - entry["t_send"]) / 1_000_000.0
                if self.input_ack_ms is None:
                    self.input_ack_ms = rtt_ms
                else:
                    self.input_ack_ms = 0.8 * self.input_ack_ms + 0.2 * rtt_ms
                self.total_acked += 1
                return rtt_ms
            return None

    def on_frame_displayed(self, last_input_id: int):
        with self._lock:
            if not last_input_id or not self._inflight:
                return None
            entry = self._inflight.get(last_input_id)
            if entry:
                now_ns = time.perf_counter_ns()
                disp_ms = (now_ns - entry["t_send"]) / 1_000_000.0
                if self.input_to_display_ms is None:
                    self.input_to_display_ms = disp_ms
                else:
                    self.input_to_display_ms = 0.8 * self.input_to_display_ms + 0.2 * disp_ms
                self.total_displayed += 1
                
                # Clean up acknowledged inflight events up to last_input_id
                while self._inflight_order and self._inflight_order[0] <= last_input_id:
                    old_id = self._inflight_order.popleft()
                    self._inflight.pop(old_id, None)
                return disp_ms
            return None

    def get_stats(self) -> dict:
        with self._lock:
            return {
                "input_ack_ms": round(self.input_ack_ms, 1) if self.input_ack_ms is not None else None,
                "input_to_display_ms": round(self.input_to_display_ms, 1) if self.input_to_display_ms is not None else None,
                "total_acked": self.total_acked,
                "total_displayed": self.total_displayed,
            }


# ---- authentication (challenge / response, password never sent) ------------
def auth_digest(password, nonce):
    return hmac.new(password.encode("utf-8"), nonce, hashlib.sha256).digest()


# ---- file transfer ----------------------------------------------------------
CANCELLED = set()   # ids of outgoing transfers the receiver refused


def send_file(conn, path, file_id, progress=None):
    """Stream a file in chunks (interleaved with screen frames)."""
    size = os.path.getsize(path)
    name = os.path.basename(path)
    conn.send(FILE_START, json.dumps({"id": file_id, "name": name, "size": size}).encode())
    sha, done = hashlib.sha256(), 0
    with open(path, "rb") as f:
        while True:
            if file_id in CANCELLED:
                CANCELLED.discard(file_id)
                raise RuntimeError("receiver rejected the file")
            data = f.read(CHUNK)
            if not data:
                break
            sha.update(data)
            conn.send(FILE_CHUNK, struct.pack(">I", file_id) + data)
            done += len(data)
            if progress:
                progress(name, done, size)
    conn.send(FILE_END, json.dumps({"id": file_id, "sha256": sha.hexdigest()}).encode())


# ---- v3: per-session folders, partial files, transfer summary ----------------
SUMMARY_NAME = "transfer_summary.txt"
INCOMPLETE_EXT = ".incomplete"


def session_folder_name(peer=None):
    """'session_<peer>_<YYYYMMDD_HHMMSS>', or 'session_<YYYYMMDD_HHMMSS>' when peer is None."""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if peer:
        peer = re.sub(r"[^0-9A-Za-z.\-]", "-", str(peer))     # ':' (IPv6) is illegal in Windows paths
        return f"session_{peer}_{stamp}"
    return f"session_{stamp}"


class FileReceiver:
    """Receives incoming files into a folder, verifying SHA-256 on completion."""

    def __init__(self, folder, progress, log, enabled=lambda: True):
        self.base = folder              # v3: parent folder; files go to self.folder (the session folder)
        self.folder, self.progress, self.log, self.enabled = folder, progress, log, enabled
        self.active = {}
        self.session_dir = None         # v3: set by start_session()
        self.peer, self.started = "", None
        self.received = []              # v3: finished files {"name","path","size","ok"}
        self.incomplete = []            # v3: partial files kept on abort {"name","size","expected"}

    def start_session(self, name, peer=""):
        """v3: create a dedicated sub-folder under the receive folder; all files of this
        session are routed into it. A numeric suffix keeps two same-second sessions apart."""
        os.makedirs(self.base, exist_ok=True)
        path, i = os.path.join(self.base, name), 1
        while os.path.exists(path):
            path = os.path.join(self.base, f"{name}_{i}")
            i += 1
        os.makedirs(path)
        self.folder = self.session_dir = path
        self.peer, self.started = peer, time.time()
        self.received.clear()
        self.incomplete.clear()
        return path

    def _unique_path(self, name):
        os.makedirs(self.folder, exist_ok=True)
        name = os.path.basename(name.replace("\\", "/")) or "file"   # no path traversal
        base, ext = os.path.splitext(name)
        path, i = os.path.join(self.folder, name), 1
        while os.path.exists(path) or os.path.basename(path) == SUMMARY_NAME:
            path = os.path.join(self.folder, f"{base}_{i}{ext}")
            i += 1
        return path

    def on_start(self, conn, payload):
        meta = json.loads(payload)
        fid, size = int(meta["id"]), int(meta["size"])
        reason = None
        if not self.enabled():
            reason = "file transfer is disabled on the receiving side"
        elif size > MAX_FILE:
            reason = "file too large"
        if reason:
            conn.send(FILE_ERR, json.dumps({"id": fid, "reason": reason}).encode())
            self.log(f"Rejected incoming file '{meta.get('name')}': {reason}")
            return
        path = self._unique_path(str(meta["name"]))
        self.active[fid] = {"f": open(path, "wb"), "path": path, "size": size,
                            "done": 0, "sha": hashlib.sha256(), "name": os.path.basename(path)}
        self.log(f"Receiving '{os.path.basename(path)}' ({size:,} bytes)")

    def on_chunk(self, payload):
        fid = struct.unpack(">I", payload[:4])[0]
        e = self.active.get(fid)
        if not e:
            return
        data = payload[4:]
        e["f"].write(data)
        e["sha"].update(data)
        e["done"] += len(data)
        self.progress("Receiving " + e["name"], e["done"], e["size"])

    def on_end(self, payload):
        meta = json.loads(payload)
        e = self.active.pop(int(meta["id"]), None)
        if not e:
            return
        e["f"].close()
        ok = e["sha"].hexdigest() == meta.get("sha256")
        if ok:
            self.log(f"Saved '{e['name']}' -> {e['path']} (checksum OK)")
        else:
            self.log(f"WARNING: checksum mismatch for '{e['name']}'; file may be corrupt")
        try:
            size = os.path.getsize(e["path"])
        except OSError:
            size = e["done"]
        self.received.append({"name": e["name"], "path": e["path"], "size": size, "ok": ok})
        self.progress("Receiving " + e["name"], e["size"], e["size"])

    def abort_all(self):
        """Session dropped mid-transfer: keep every partial file, renamed '<name>.incomplete'."""
        for e in self.active.values():
            try:
                e["f"].close()
            except OSError:
                pass
            new, i = e["path"] + INCOMPLETE_EXT, 1
            while os.path.exists(new):
                new = f"{e['path']}_{i}{INCOMPLETE_EXT}"
                i += 1
            try:
                os.rename(e["path"], new)
            except OSError:
                new = e["path"]                      # rename failed: the partial file is still kept
            self.incomplete.append({"name": os.path.basename(new), "size": e["done"],
                                    "expected": e["size"]})
            self.log(f"Kept partial file '{os.path.basename(new)}' "
                     f"({e['done']:,} of {e['size']:,} bytes)")
        self.active.clear()

    def write_summary(self):
        """v3: write transfer_summary.txt into the session folder. Returns its path or None."""
        if not self.session_dir:
            return None
        fmt = "%Y-%m-%d %H:%M:%S"
        rows = ["Transfer summary", "================",
                f"Session folder : {self.session_dir}",
                f"Peer           : {self.peer or '-'}",
                f"Started        : {time.strftime(fmt, time.localtime(self.started))}",
                f"Ended          : {time.strftime(fmt)}",
                "", f"Received files ({len(self.received)})", "-" * 40]
        if self.received:
            for n, r in enumerate(self.received, 1):
                rows.append(f"{n:>3}. {r['name']} | {r['size']:,} bytes | "
                            f"{'checksum OK' if r['ok'] else 'mismatch'}")
            rows.append(f"Total: {sum(r['size'] for r in self.received):,} bytes")
        else:
            rows.append("(no files received)")
        if self.incomplete:
            rows += ["", f"Incomplete files kept ({len(self.incomplete)})", "-" * 40]
            for n, r in enumerate(self.incomplete, 1):
                rows.append(f"{n:>3}. {r['name']} | {r['size']:,} of {r['expected']:,} bytes")
        path = os.path.join(self.session_dir, SUMMARY_NAME)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(rows) + "\n")
        except OSError as ex:
            self.log(f"Could not write {SUMMARY_NAME}: {ex}")
            return None
        return path

    def close_session(self):
        """v3: call once when the session ends (clean or dropped): keep partials, write summary."""
        self.abort_all()
        path = self.write_summary()
        if path:
            self.log(f"Transfer summary written: {path}")
        return path


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        ips.add(socket.gethostbyname(socket.gethostname()))
    except OSError:
        pass
    return sorted(ips) or ["127.0.0.1"]


def open_folder(path):
    os.makedirs(path, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(path)                       # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass
