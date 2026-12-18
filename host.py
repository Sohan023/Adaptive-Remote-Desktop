"""
HOST application - shares this computer's desktop and (optionally) lets the
client control it.   Run:  python host.py
"""
import hmac
import numpy as np
import io
import json
import os
import queue
import random
import re
import secrets
import socket
import struct
import sys
import threading
import time
import tkinter as tk
import zlib
from tkinter import filedialog, messagebox, ttk

import common as C
import mss
from PIL import Image
from pynput.keyboard import Controller as Keyboard, Key
from pynput.mouse import Button, Controller as Mouse
import region_coder as RC

if sys.platform == "win32":                      # correct mouse coordinates on scaled displays
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

# Adaptation ladder: (JPEG quality, scale factor, max FPS). Level 5 = best.
LEVELS = [(30, 0.40, 8), (40, 0.50, 10), (50, 0.60, 12),
          (60, 0.75, 15), (75, 0.90, 20), (85, 1.00, 25)]
MAX_INFLIGHT = 2            # frames sent but not yet acknowledged (back-pressure)
RECV_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "received_from_client")

# v4: region-based transmission defaults
REGION_MODE_DEFAULT = True   # set False to fall back to full-frame FRAME messages
DEFAULT_TILE_SIZE   = 128    # pixels; 64, 128, 256 are valid
KEYFRAME_INTERVAL   = 300    # send a full keyframe every N captured frames
REGION_MAX_QUEUE    = 64     # max pending TILE_UPDATE payloads before dropping old ones

BUTTONS = {1: Button.left, 2: Button.middle, 3: Button.right}
SPECIAL = {
    "Return": Key.enter, "BackSpace": Key.backspace, "Tab": Key.tab, "Escape": Key.esc,
    "space": Key.space, "Delete": Key.delete, "Insert": Key.insert, "Left": Key.left,
    "Right": Key.right, "Up": Key.up, "Down": Key.down, "Home": Key.home, "End": Key.end,
    "Prior": Key.page_up, "Next": Key.page_down, "Caps_Lock": Key.caps_lock,
    "Shift_L": Key.shift, "Shift_R": Key.shift, "Control_L": Key.ctrl, "Control_R": Key.ctrl,
    "Alt_L": Key.alt, "Alt_R": Key.alt, "Super_L": Key.cmd, "Super_R": Key.cmd,
    "Meta_L": Key.cmd, "Meta_R": Key.cmd,
}


def map_key(keysym, char):
    if keysym in SPECIAL:
        return SPECIAL[keysym]
    if re.fullmatch(r"F\d{1,2}", keysym or ""):
        return getattr(Key, keysym.lower(), None)
    if len(char) == 1 and char.isprintable():
        return char
    if len(keysym) == 1:
        return keysym
    return None


class Session:
    """State of the one active client session."""

    def __init__(self):
        self.alive = True
        self.lock = threading.Lock()
        self.seq = 0
        self.inflight = 0
        self.sent = {}                  # seq -> send time
        self.lag = 0.0                  # EWMA of frame delivery+decode delay (s)
        self.rtt = 0.0                  # last ping round trip (s)
        self.level = len(LEVELS) - 2
        self.mode = "auto"              # "auto" or a fixed level index
        self.frames = 0
        self.last_rx = time.time()
        self.mon = None
        self.keys, self.buttons = set(), set()
        # ---- v2: per-action permission state --------------------------------
        self.detector = C.LaunchDetector()     # app-opening heuristics (Mode B)
        self.plock = threading.Lock()          # guards .pending
        self.input_lock = threading.RLock()    # serialises pynput injection across threads
        self.pending = None                    # {"ev","held","reason","box"} while a prompt is open
        self.grace_until = 0.0                 # after an approval, input is trusted until then
        self.deny_until = 0.0                  # after a denial, launch attempts are dropped until then
        self.last_cd_log = 0.0
        self.notices = queue.Queue()           # ordered host -> client PERM_NOTICE messages
        # ---- v4: region-based transmission stats ----------------------------
        self.region_frames   = 0               # frames processed by region loop
        self.regions_sent    = 0               # total TILE_UPDATE messages sent
        self.region_bytes    = 0               # bytes sent via TILE_UPDATE
        self.unchanged_frames = 0              # frames with zero changed tiles
        self.force_keyframe  = False           # set True to request immediate keyframe
        # Live statistics: Changed Tiles and Data Saved Till Now
        self.changed_tiles = 0
        self.total_tiles = 0
        self.data_saved = 0
        self.total_full_frame_bytes = 0
        self.total_region_bytes = 0
        self.last_full_frame_size = 0
        self.last_measured_quality = -1
        self.last_measured_res = (0, 0)
        # ---- Group 19: Network Monitor, Prediction & Input Priority ----------
        self.monitor = C.NetworkMonitor()
        self.hb_id = 0
        self.hb_sent = {}                      # hb_id -> send_ns
        self.hb_lock = threading.Lock()
        self.rtt_measured = False
        self.last_adjustment_time = time.time()
        self.recovery_cycles = 0
        self.last_executed_input_id = 0
        self.last_applied_input_id = 0
        self.processed_inputs = 0
        self.client_input_stats = {}
        # ---- v5: Packet Recovery, Continuity, Resource Optimization ----------
        self.continuity = C.SessionContinuityManager()
        self.res_monitor = C.ResourceMonitor()
        self.opt_engine = C.ResourceOptimizationEngine(levels=LEVELS)
        self.recovery_sched = RC.PacketRecoveryScheduler()
        self.tx = None                         # RC.RegionTransmitter instance
        self.receiver = None                   # C.FileReceiver instance
        self.peer_addr = ""
        self.clean_bye = False                 # True when session ended intentionally
        self.allow_reconnect = True            # True to preserve session across network drops
        self.reconnect_grace_s = 30.0          # Seconds to hold session state while Reconnecting
        self.heartbeat_timeout_s = 10.0        # Seconds without data before triggering reconnect
        self.unstable_threshold_s = 1.8        # Seconds without data before marking Unstable
        self.optimization_profile = C.PROFILE_HIGH_PERF


class HostServer:
    def __init__(self, ui):
        self.ui = ui
        self.password = ""
        self.mode = C.MODE_OFF                 # v2: MODE_OFF / MODE_FULL (A) / MODE_PER_ACTION (B)
        self.routine_input = True              # Mode B: allow ordinary input between prompts
        self.allow_files = True
        self.require_approval = True
        self.region_mode = REGION_MODE_DEFAULT # v4: True=tile-based, False=legacy full-frame
        self.srv = None
        self.conn = None
        self.sess = None
        self.running = False
        self.busy = False
        self.mouse, self.kb = Mouse(), Keyboard()
        self._fid = 0
        # Optional simulation hooks for automated testing of Feature 1 & 2
        self.sim_loss_rate = 0.0               # 0.0..1.0 simulated TILE_UPDATE loss rate
        self.sim_corrupt_rate = 0.0            # 0.0..1.0 simulated payload corruption rate
        self.sim_loss_burst = 0                # On-demand burst of corrupted/dropped region updates
        self.sim_delay_ms = 0.0                # simulated extra send delay in ms
        self.inject_os_input = True            # set False in headless stress tests if needed

    def log(self, msg):
        self.ui.put(("log", msg))

    # ---- lifecycle -----------------------------------------------------
    def start(self, port, password):
        self.password = password
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("0.0.0.0", port))
        self.srv.listen(5)
        self.running = True
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def stop(self):
        self.running = False
        self.disconnect()
        if self.srv:
            try:
                self.srv.close()
            except OSError:
                pass

    def disconnect(self):
        s = self.sess
        if s:
            s.clean_bye = True
            s.alive = False
        c = self.conn
        if c:
            try:
                c.send(C.BYE)
            except OSError:
                pass
            c.close()
        if s:
            self._terminate_session(s)

    def simulate_network_drop(self):
        """Forcefully drop the active TCP socket without sending BYE to test reconnection."""
        c = self.conn
        if c:
            c.close()

    def _terminate_session(self, sess):
        if not sess:
            return
        sess.alive = False
        sess.continuity.set_state(C.STATE_DISCONNECTED)
        self._release_all(sess)
        if sess.receiver:
            try:
                sess.receiver.close_session()
            except Exception:
                pass
            sess.receiver = None
        if self.sess is sess:
            self.conn = None
            self.sess = None
            self.busy = False
            self.ui.put(("disconnected",))

    def _accept_loop(self):
        while self.running:
            try:
                sock, addr = self.srv.accept()
            except OSError:
                break
            threading.Thread(target=self._session, args=(sock, addr), daemon=True).start()

    # ---- one session (supports initial AUTH and fault-tolerant SESSION_RESUME) ----
    def _session(self, sock, addr):
        conn = C.Connection(sock)
        sess = None
        conn_epoch = 1
        try:
            sock.settimeout(10)
            nonce = secrets.token_bytes(16)
            conn.send(C.HELLO, nonce)
            mtype, payload = conn.recv()

            # ---- Case 1: Reconnecting client resuming existing session ----
            if mtype == C.SESSION_RESUME:
                try:
                    req = json.loads(payload.decode("utf-8"))
                except Exception:
                    req = {}
                cur_sess = self.sess
                if (cur_sess is not None and cur_sess.alive and not cur_sess.clean_bye and
                        cur_sess.continuity.verify_resume_request(req, nonce)):
                    sess = cur_sess
                    old_conn = self.conn
                    if old_conn and old_conn is not conn:
                        old_conn.close()
                    self._release_all(sess)
                    conn_epoch = sess.continuity.advance_epoch()
                    sess.continuity.set_state(C.STATE_SYNCHRONIZING)
                    sess.recovery_sched.on_new_epoch(conn_epoch)
                    sess.force_keyframe = True
                    sess.last_rx = time.time()
                    self.conn = conn
                    self.busy = True
                    sock.settimeout(None)

                    resumed_meta = {
                        "session_id": sess.continuity.session_id,
                        "epoch": conn_epoch,
                        "perm": self.mode,
                        "routine": self.routine_input,
                        "last_executed_input_id": sess.last_executed_input_id,
                    }
                    conn.send(C.SESSION_RESUMED, json.dumps(resumed_meta).encode())
                    self.log(f"Client {addr[0]} reconnected (session {sess.continuity.session_id}, epoch {conn_epoch})")
                    self.ui.put(("connected", f"{addr[0]} (reconnected, epoch {conn_epoch})"))
                    self._notify("mode", f"Session resumed - Permissions: {C.MODE_LABELS[self.mode]}")
                    self._run_session_workers(conn, sess, conn_epoch)
                    return
                else:
                    conn.send(C.AUTH_FAIL, b"Session resume token invalid or expired")
                    conn.close()
                    return

            # ---- Case 2: New session authentication ----
            if (self.busy and self.sess is not None and self.sess.alive and
                    self.sess.continuity.state in (C.STATE_CONNECTED, C.STATE_UNSTABLE, C.STATE_SYNCHRONIZING)):
                conn.send(C.AUTH_FAIL, b"Host is busy with another session")
                conn.close()
                return

            if mtype != C.AUTH or not hmac.compare_digest(payload, C.auth_digest(self.password, nonce)):
                conn.send(C.AUTH_FAIL, b"Wrong password")
                self.log(f"Rejected {addr[0]}: wrong password")
                conn.close()
                return

            if self.require_approval:
                box = {"ev": threading.Event(), "ok": False}
                self.ui.put(("approve", addr[0], box))
                if not box["ev"].wait(30) or not box["ok"]:
                    conn.send(C.AUTH_FAIL, b"Host denied the connection")
                    self.log(f"Denied {addr[0]}")
                    conn.close()
                    return

            # Clean up any previous unresumed session before starting the new one
            if self.sess is not None:
                self._terminate_session(self.sess)

            self.busy = True
            sock.settimeout(None)
            conn.send(C.AUTH_OK)

            sess = Session()
            sess.peer_addr = addr[0]
            sess.continuity.set_state(C.STATE_CONNECTED)
            conn_epoch = sess.continuity.epoch
            with mss.MSS() as s:
                sess.mon = dict(s.monitors[1])
            self.conn, self.sess = conn, sess

            # Send session initialization metadata for fault-tolerant continuity
            init_meta = {
                "session_id": sess.continuity.session_id,
                "resume_token": sess.continuity.resume_token,
                "epoch": conn_epoch,
                "perm": self.mode,
                "routine": self.routine_input,
            }
            conn.send(C.SESSION_INIT, json.dumps(init_meta).encode())

            self.ui.put(("connected", addr[0]))
            self.log(f"Client {addr[0]} connected (session {sess.continuity.session_id})")
            self._notify("mode", f"Permissions: {C.MODE_LABELS[self.mode]}")

            receiver = C.FileReceiver(
                RECV_DIR, lambda n, d, t: self.ui.put(("progress", n, d, t)), self.log,
                enabled=lambda: self.allow_files)
            folder = receiver.start_session(C.session_folder_name(addr[0]), peer=addr[0])   # v3
            sess.receiver = receiver
            self.log(f"Files from this client go to {folder}")

            self._run_session_workers(conn, sess, conn_epoch)
        except (OSError, ConnectionError, ValueError, KeyError) as e:
            self.log(f"Connection interrupted: {e}")
        finally:
            conn.close()
            if sess is not None:
                self._release_all(sess)
                if sess.clean_bye or not self.running or not sess.allow_reconnect:
                    self._terminate_session(sess)
                elif sess.alive and sess.continuity.epoch == conn_epoch:
                    # Temporary interruption: preserve session state and wait for reconnection
                    sess.continuity.set_state(C.STATE_RECONNECTING)
                    self.log(f"Waiting up to {sess.reconnect_grace_s:.0f}s for client reconnection...")
                    self.ui.put(("reconnecting", sess.continuity.get_summary()))
                    threading.Thread(
                        target=self._reconnect_expiry_watcher,
                        args=(sess, conn_epoch),
                        daemon=True,
                    ).start()

    def _reconnect_expiry_watcher(self, sess, disconnected_epoch):
        deadline = time.time() + sess.reconnect_grace_s
        while time.time() < deadline:
            if not sess.alive or sess.clean_bye or not self.running:
                return
            if sess.continuity.epoch != disconnected_epoch or sess.continuity.state != C.STATE_RECONNECTING:
                return  # Successfully reconnected!
            time.sleep(0.1)
        if sess.alive and sess.continuity.epoch == disconnected_epoch and sess.continuity.state == C.STATE_RECONNECTING:
            self.log("Reconnection grace window expired; closing session")
            self._terminate_session(sess)

    def _run_session_workers(self, conn, sess, conn_epoch):
        threading.Thread(target=self._notice_loop, args=(conn, sess, conn_epoch), daemon=True).start()
        if self.region_mode:
            fl_target = self._region_frame_loop
        else:
            fl_target = self._frame_loop
        threading.Thread(target=fl_target, args=(conn, sess, conn_epoch), daemon=True).start()
        threading.Thread(target=self._stats_loop, args=(conn, sess, conn_epoch), daemon=True).start()
        self._recv_loop(conn, sess, sess.receiver, conn_epoch)

    def _recv_loop(self, conn, sess, receiver, conn_epoch=1):
        while sess.alive and not conn.closed and sess.continuity.epoch == conn_epoch:
            mtype, p = conn.recv()
            sess.last_rx = time.time()
            if sess.continuity.state == C.STATE_UNSTABLE:
                sess.continuity.set_state(C.STATE_CONNECTED)
            if mtype == C.ACK:
                seq = struct.unpack(">I", p)[0]
                with sess.lock:
                    t0 = sess.sent.pop(seq, None)
                    sess.inflight = max(0, sess.inflight - 1)
                if t0:
                    d = time.time() - t0
                    sess.lag = d if sess.lag == 0 else 0.8 * sess.lag + 0.2 * d
                if sess.continuity.state == C.STATE_SYNCHRONIZING:
                    sess.continuity.set_state(C.STATE_CONNECTED)
            elif mtype == C.PONG:
                if len(p) >= 8:
                    hb_id = struct.unpack(">Q", p[:8])[0]
                    with sess.hb_lock:
                        t0_ns = sess.hb_sent.pop(hb_id, None)
                    if t0_ns is not None:
                        now_ns = time.perf_counter_ns()
                        rtt_ms = (now_ns - t0_ns) / 1_000_000.0
                        sess.rtt = rtt_ms / 1000.0
                        sess.lag = rtt_ms / 1000.0
                        sess.rtt_measured = True
                        sess.monitor.record_heartbeat_rtt(rtt_ms)
                elif len(p) == 8:
                    sess.rtt = time.time() - struct.unpack(">d", p)[0]
            elif mtype == C.PING:
                conn.send(C.PONG, p)
            elif mtype == C.INPUT_STATS:
                try:
                    sess.client_input_stats = json.loads(p.decode("utf-8"))
                except Exception:
                    pass
            elif mtype == C.REGION_ACK:
                try:
                    ack_data = json.loads(p.decode("utf-8"))
                    sess.recovery_sched.on_region_ack(ack_data, sess.continuity.epoch)
                    rec_sum = sess.recovery_sched.get_summary()
                    if rec_sum["missing_updates_detected"] > 0 or self.sim_loss_rate > 0:
                        sess.monitor.record_packet_loss(rec_sum["app_loss_pct"])
                    if sess.continuity.state == C.STATE_SYNCHRONIZING:
                        sess.continuity.set_state(C.STATE_CONNECTED)
                except Exception:
                    pass
            elif mtype == C.RECOVERY_REQ:
                try:
                    req_data = json.loads(p.decode("utf-8"))
                    if sess.tx is not None:
                        need_kf = sess.recovery_sched.on_recovery_request(
                            req_data, sess.tx, sess.continuity.epoch)
                        if need_kf:
                            sess.force_keyframe = True
                except Exception:
                    pass
            elif mtype == C.SESSION_SYNC_DONE:
                sess.continuity.set_state(C.STATE_CONNECTED)
            elif mtype == C.INPUT:
                self._handle_input(sess, json.loads(p))
            elif mtype == C.CONFIG:
                cfg = json.loads(p)
                if "sim_loss_burst" in cfg:
                    self.sim_loss_burst = max(0, int(cfg["sim_loss_burst"]))
                    self.log(f"Triggered simulated packet recovery test ({self.sim_loss_burst} updates)")
                if "mode" in cfg:
                    m = cfg.get("mode", "auto")
                    sess.mode = "auto" if m == "auto" else max(0, min(len(LEVELS) - 1, int(m)))
                    self.log(f"Client set quality mode: {sess.mode}")
            elif mtype == C.KEYFRAME_REQUEST:            # v4: client requests forced keyframe
                sess.force_keyframe = True
                self.log("Client requested keyframe")
            elif mtype == C.FILE_START:
                if receiver:
                    receiver.on_start(conn, p)
            elif mtype == C.FILE_CHUNK:
                if receiver:
                    receiver.on_chunk(p)
            elif mtype == C.FILE_END:
                if receiver:
                    receiver.on_end(p)
            elif mtype == C.FILE_ERR:
                meta = json.loads(p)
                C.CANCELLED.add(int(meta["id"]))
                self.log(f"Client refused file: {meta.get('reason')}")
            elif mtype == C.BYE:
                sess.clean_bye = True
                self.log("Client ended the session")
                break

    # ---- screen streaming (adaptive) -----------------------------------
    def _frame_loop(self, conn, sess, conn_epoch=1):
        """Legacy full-frame streaming. Used when region mode is disabled."""
        try:
            with mss.MSS() as sct:
                last_crc, last_sent = None, 0.0
                while sess.alive and not conn.closed and sess.continuity.epoch == conn_epoch:
                    t_frame_start = time.perf_counter()
                    quality, scale, fps = LEVELS[sess.level]
                    t0 = time.time()
                    if sess.inflight >= MAX_INFLIGHT:          # client/network is behind
                        time.sleep(0.004)
                        continue
                    try:
                        shot = sct.grab(sct.monitors[1])
                        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                    except Exception:
                        # Fallback synthetic desktop frame if headless/GDI capture is restricted
                        img = Image.new("RGB", (640, 480), (30, 35, 45))
                    if scale < 1.0:
                        img = img.resize((int(img.width * scale), int(img.height * scale)),
                                         Image.Resampling.BILINEAR)
                    buf = io.BytesIO()
                    img.save(buf, "JPEG", quality=quality)
                    data = buf.getvalue()
                    crc = zlib.crc32(data)
                    if not sess.force_keyframe and crc == last_crc and t0 - last_sent < 2.0:
                        time.sleep(1.0 / fps)
                        continue
                    sess.force_keyframe = False
                    with sess.lock:
                        sess.seq += 1
                        seq = sess.seq
                        sess.sent[seq] = time.time()
                        sess.inflight += 1
                    conn.send(C.FRAME, struct.pack(">II", seq, sess.last_applied_input_id) + data)
                    sess.frames += 1
                    sess.recovery_sched.record_normal_transmission(1, 5 + 8 + len(data))
                    if sess.continuity.state == C.STATE_SYNCHRONIZING or sess.continuity.sync_completion_time_ms is None:
                        sess.continuity.on_sync_completed()
                    last_crc, last_sent = crc, time.time()
                    delay_ms = (time.perf_counter() - t_frame_start) * 1000.0
                    sess.monitor.record_screen_delay(delay_ms)
                    spare = 1.0 / fps - (time.time() - t0)
                    if spare > 0:
                        time.sleep(spare)
        except (OSError, ConnectionError):
            pass
        finally:
            conn.close()

    def _region_frame_loop(self, conn, sess, conn_epoch=1):
        """v4/v5: Region-based screen streaming with selective packet recovery
        and resource-aware adaptation.
        """
        try:
            with mss.MSS() as sct:
                mon = sct.monitors[1]
                sw, sh = mon["width"], mon["height"]
                if sess.tx is None:
                    tx = RC.RegionTransmitter(
                        screen_w=sw, screen_h=sh,
                        tile_size=DEFAULT_TILE_SIZE,
                        kf_interval=KEYFRAME_INTERVAL,
                        session_id=sess.continuity.session_id,
                        epoch=conn_epoch,
                    )
                    sess.tx = tx
                    self.log(f"Region mode: {sw}x{sh}, {tx.grid.cols}x{tx.grid.rows} tiles "
                             f"({len(tx.grid)} total, {DEFAULT_TILE_SIZE}px each)")
                else:
                    tx = sess.tx
                    tx.set_session_context(sess.continuity.session_id, conn_epoch)
                    tx.force_keyframe()

                pending_q: list = []      # (payload,) ready to send but not yet on wire

                while sess.alive and not conn.closed and sess.continuity.epoch == conn_epoch:
                    t_frame_start = time.perf_counter()
                    quality, scale, fps = LEVELS[sess.level]
                    # Apply static screen FPS reduction when idle in Resource Saving mode
                    eff_fps = fps
                    if sess.opt_engine.unchanged_streak >= 10:
                        eff_fps = max(4, fps // 2)
                    t0 = time.time()

                    tx.set_session_context(sess.continuity.session_id, conn_epoch)
                    tx.set_change_threshold(sess.opt_engine.change_threshold)

                    # --- honour keyframe request from client or reconnection sync ---
                    was_sync_kf = False
                    if sess.force_keyframe:
                        sess.force_keyframe = False
                        was_sync_kf = (sess.continuity.state == C.STATE_SYNCHRONIZING)
                        tx.force_keyframe()

                    # --- capture ---
                    mon_w, mon_h = mon["width"], mon["height"]
                    cur_w = max(128, int(mon_w * scale))
                    cur_h = max(128, int(mon_h * scale))
                    try:
                        shot = sct.grab(mon)
                        # Raw BGRA -> numpy RGB (fast path)
                        np_bgra = np.frombuffer(shot.bgra, dtype=np.uint8).reshape((mon_h, mon_w, 4))
                        np_rgb = np_bgra[:, :, 2::-1]   # BGRA -> RGB slice
                        # Scale frame dynamically if required by adaptation
                        if (cur_w, cur_h) != (mon_w, mon_h):
                            img_s = Image.fromarray(np_rgb).resize((cur_w, cur_h), Image.Resampling.BILINEAR)
                            np_rgb = np.asarray(img_s)
                    except Exception:
                        # Fallback synthetic frame when running in a headless/sandboxed environment
                        np_rgb = np.full((cur_h, cur_w, 3), 35, dtype=np.uint8)
                        step_x = (sess.region_frames * 64) % max(1, cur_w - 64)
                        step_y = ((sess.region_frames // 4) * 64) % max(1, cur_h - 64)
                        np_rgb[step_y:step_y + 64, step_x:step_x + 64] = (200, 90, 40)

                    # Dynamic resolution adaptation check (use tx.grid for dimensions)
                    if tx.grid.screen_w != cur_w or tx.grid.screen_h != cur_h:
                        sw, sh = cur_w, cur_h
                        tx.resize(sw, sh)
                        tx.force_keyframe()
                        self.log(f"Adapted screen resolution: {sw}x{sh} (scale {scale:.2f}x)")

                    # --- detect changed regions ---
                    with sess.lock:
                        sess.seq += 1
                        frame_id = sess.seq

                    # Determine hypothetical full-frame size for this frame
                    if (sess.last_full_frame_size == 0 or
                        quality != sess.last_measured_quality or
                        (sw, sh) != sess.last_measured_res):
                        buf = io.BytesIO()
                        Image.fromarray(np_rgb).save(buf, "JPEG", quality=quality)
                        sess.last_full_frame_size = 5 + 4 + len(buf.getvalue())
                        sess.last_measured_quality = quality
                        sess.last_measured_res = (sw, sh)

                    # Apply current adaptation quality as global cap
                    tx.set_global_cap(quality)

                    extra_meta = {
                        "data_saved": sess.data_saved,
                        "last_input_id": sess.last_applied_input_id,
                    }
                    if self.sim_loss_burst > 0 and tx.grid.tiles:
                        t_idx = ((self.sim_loss_burst - 1) * 2) % len(tx.grid.tiles)
                        tid = tx.grid.tiles[t_idx].id
                        tx.detector._ref_hash.pop(tid, None)
                        tx.detector._ref_arr.pop(tid, None)
                    results = tx.process_frame(np_rgb, frame_id, extra_meta=extra_meta)

                    sess.region_frames += 1
                    sess.changed_tiles = tx.last_changed_count
                    sess.total_tiles = tx.total_tile_count

                    # Check for any prioritized selective recovery payloads to dispatch
                    rec_payloads = sess.recovery_sched.pop_recovery_payloads(
                        tx, frame_id=frame_id, current_epoch=conn_epoch,
                        max_regions=4, extra_meta=extra_meta
                    )

                    if not results and not rec_payloads:
                        sess.unchanged_frames += 1
                        sess.opt_engine.record_frame_activity(0, 0)
                        delay_ms = (time.perf_counter() - t_frame_start) * 1000.0
                        sess.monitor.record_screen_delay(delay_ms)
                        spare = 1.0 / eff_fps - (time.time() - t0)
                        if spare > 0:
                            time.sleep(spare)
                        continue

                    if results:
                        # Count actual bytes sent for these modified tiles/regions
                        frame_region_bytes = sum(5 + len(p) for _, p in results)
                        changed_tile_ids = [t.id for s, _ in results for t in s.tiles]
                        sess.recovery_sched.record_normal_transmission(
                            len(results), frame_region_bytes, changed_tile_ids)

                        # Update cumulative data saved:
                        is_kf = any(s.tiles and len(s.tiles) == tx.total_tile_count for s, _ in results)
                        if is_kf:
                            hypothetical_full = frame_region_bytes
                        else:
                            hypothetical_full = max(frame_region_bytes, sess.last_full_frame_size)

                        sess.total_full_frame_bytes += hypothetical_full
                        sess.total_region_bytes += frame_region_bytes
                        prev_saved = sess.data_saved
                        sess.data_saved = max(0, sess.total_full_frame_bytes - sess.total_region_bytes)
                        sess.opt_engine.record_frame_activity(
                            tx.last_changed_count, max(0, sess.data_saved - prev_saved))

                        # Queue normal region spans
                        for span, payload in results:
                            if not sess.alive or conn.closed:
                                break
                            # Optional test simulation: loss or corruption
                            if self.sim_loss_rate > 0.0 and not was_sync_kf and random.random() < self.sim_loss_rate:
                                continue
                            if self.sim_loss_burst > 0 and not was_sync_kf:
                                self.sim_loss_burst -= 1
                                barr = bytearray(payload)
                                if len(barr) > 16:
                                    barr[-8] ^= 0xFF
                                    barr[-4] ^= 0xAA
                                payload = bytes(barr)
                            elif self.sim_corrupt_rate > 0.0 and not was_sync_kf and random.random() < self.sim_corrupt_rate:
                                barr = bytearray(payload)
                                if len(barr) > 16:
                                    barr[-8] ^= 0xFF
                                    barr[-4] ^= 0xAA
                                payload = bytes(barr)
                            if len(pending_q) >= REGION_MAX_QUEUE:
                                pending_q.pop(0)
                            pending_q.append(payload)

                    # Queue selective recovery payloads (never dropped by sim_loss so recovery converges)
                    for rp in rec_payloads:
                        pending_q.append(rp)

                    while pending_q and sess.alive and not conn.closed and sess.continuity.epoch == conn_epoch:
                        p = pending_q.pop(0)
                        if self.sim_delay_ms > 0.0:
                            time.sleep(self.sim_delay_ms / 1000.0)
                        conn.send(C.TILE_UPDATE, p)
                        sess.regions_sent += 1
                        sess.region_bytes += len(p)
                        sess.frames += 1

                    if sess.continuity.state == C.STATE_SYNCHRONIZING:
                        sess.continuity.on_sync_completed()
                        try:
                            conn.send(C.SESSION_SYNC_DONE, json.dumps({"epoch": conn_epoch}).encode())
                        except OSError:
                            pass
                    elif sess.continuity.sync_completion_time_ms is None:
                        sess.continuity.on_sync_completed()

                    delay_ms = (time.perf_counter() - t_frame_start) * 1000.0
                    sess.monitor.record_screen_delay(delay_ms)
                    spare = 1.0 / eff_fps - (time.time() - t0)
                    if spare > 0:
                        time.sleep(spare)

        except (OSError, ConnectionError):
            pass
        finally:
            conn.close()

    # ---- ping, adaptation, status ----------------------------------------
    def _stats_loop(self, conn, sess, conn_epoch=1):
        last_tx, last_frames = conn.tx_bytes, sess.frames
        last_status_time = time.time()
        try:
            while sess.alive and not conn.closed and sess.continuity.epoch == conn_epoch:
                time.sleep(0.25)
                now_ns = time.perf_counter_ns()
                with sess.hb_lock:
                    sess.hb_id += 1
                    hb_id = sess.hb_id
                    sess.hb_sent[hb_id] = now_ns
                    # Purge stale unreturned heartbeats older than 5s
                    cutoff = now_ns - 5_000_000_000
                    sess.hb_sent = {k: v for k, v in sess.hb_sent.items() if v > cutoff}
                try:
                    conn.send(C.PING, struct.pack(">Q", hb_id))
                except Exception:
                    break

                now = time.time()
                silence_s = now - sess.last_rx
                if silence_s > sess.heartbeat_timeout_s:
                    self.log(f"Client timed out (no data for {sess.heartbeat_timeout_s:.1f} s)")
                    break
                elif silence_s > sess.unstable_threshold_s and sess.continuity.state == C.STATE_CONNECTED:
                    sess.continuity.set_state(C.STATE_UNSTABLE)

                new_tx = conn.tx_bytes
                delta_tx = new_tx - last_tx
                last_tx = new_tx
                if delta_tx > 0:
                    sess.monitor.record_bytes_sent(delta_tx)

                # Predict & adapt and emit status every 0.5s
                if now - last_status_time >= 0.5:
                    status, pred = sess.monitor.predict()
                    net_sum = sess.monitor.get_summary()
                    rtt_ms = net_sum["rtt_ms"]
                    screen_delay = net_sum["screen_delay_ms"]

                    if rtt_ms is not None and rtt_ms > 250.0 and sess.continuity.state == C.STATE_CONNECTED:
                        sess.continuity.set_state(C.STATE_UNSTABLE)
                    elif (sess.continuity.state == C.STATE_UNSTABLE and
                          silence_s <= sess.unstable_threshold_s and
                          (rtt_ms is None or rtt_ms <= 200.0)):
                        sess.continuity.set_state(C.STATE_CONNECTED)

                    # Sample host CPU & memory resources and run ResourceOptimizationEngine
                    res_sample = sess.res_monitor.sample()
                    rec_summary = sess.recovery_sched.get_summary()
                    opt_res = sess.opt_engine.evaluate(
                        cpu_pct=res_sample["cpu_percent"],
                        mem_pct=res_sample["mem_percent"],
                        mem_avail_mb=res_sample["mem_avail_mb"],
                        rtt_ms=rtt_ms,
                        net_status=status,
                        net_pred=pred,
                        screen_delay_ms=screen_delay,
                        loss_pct=rec_summary["app_loss_pct"],
                        conn_state=sess.continuity.state,
                        mode=sess.mode,
                        now=now,
                    )

                    if sess.mode == "auto":
                        if opt_res["changed"]:
                            sess.level = opt_res["level"]
                            sess.optimization_profile = opt_res["profile"]
                            sess.last_adjustment_time = now
                            sess.recovery_cycles = sess.opt_engine.stable_cycles
                            self.log(
                                f"Resource/Network adaptation -> Profile '{sess.optimization_profile}', "
                                f"Level {sess.level} (JPEG {opt_res['quality']}, "
                                f"scale {opt_res['scale']}, {opt_res['fps']} FPS)"
                            )
                        else:
                            sess.level = opt_res["level"]
                            sess.optimization_profile = opt_res["profile"]
                    else:
                        sess.level = sess.mode
                        sess.optimization_profile = opt_res["profile"]

                    if self.mode == C.MODE_OFF:
                        self._release_all(sess)

                    q, sc, fps = LEVELS[sess.level]
                    dt = now - last_status_time
                    last_status_time = now
                    measured_fps = round((sess.frames - last_frames) / max(0.1, dt))
                    last_frames = sess.frames

                    cont_summary = sess.continuity.get_summary()
                    frames_tx = max(
                        sess.frames,
                        sess.region_frames,
                        rec_summary.get("frames_transmitted", 0),
                    )
                    rec_summary["frames_transmitted"] = frames_tx

                    stats = {
                        "rtt": rtt_ms,
                        "lag": rtt_ms,
                        "jitter": net_sum["jitter_ms"],
                        "bandwidth_bps": net_sum["bandwidth_bps"],
                        "bandwidth_str": net_sum["bandwidth_str"],
                        "packet_loss": net_sum["packet_loss"],
                        "net_status": status,
                        "net_pred": pred,
                        "screen_delay": screen_delay,
                        "level": sess.level,
                        "quality": q,
                        "scale": sc,
                        "fps": measured_fps,
                        "kbps": round(delta_tx * 8 / 1000 / max(0.1, dt)),
                        "control": self.allow_control,
                        "files": self.allow_files,
                        "mode": sess.mode,
                        "perm": self.mode,
                        "routine": self.routine_input,
                        "pending": sess.pending is not None,
                        "region_mode": self.region_mode,
                        "regions_sent": sess.regions_sent,
                        "unchanged_frames": sess.unchanged_frames,
                        "region_frames": sess.region_frames,
                        "changed_tiles": sess.changed_tiles,
                        "total_tiles": sess.total_tiles,
                        "data_saved": sess.data_saved,
                        "data_saved_str": C.format_bytes(sess.data_saved),
                        "processed_inputs": sess.processed_inputs,
                        "client_input_stats": sess.client_input_stats,
                        # Flat top-level keys for Client UI
                        "opt_profile": sess.optimization_profile,
                        "cpu_percent": res_sample["cpu_percent"] if res_sample["cpu_percent"] is not None else 0.0,
                        "mem_percent": res_sample["mem_percent"] if res_sample["mem_percent"] is not None else 0.0,
                        "mem_avail_mb": res_sample["mem_avail_mb"] if res_sample["mem_avail_mb"] is not None else 0.0,
                        "bw_saved_adapt": sess.data_saved,
                        "adaptation_events": opt_res["adaptation_events"],
                        "frames_tx": frames_tx,
                        "missing_updates": rec_summary["missing_updates_detected"],
                        "recovered_updates": rec_summary["recovered_updates"],
                        "recovery_success_rate": rec_summary["recovery_success_rate"],
                        "retransmit_bytes": rec_summary["retransmission_bytes"],
                        "recovery_overhead_pct": rec_summary["retransmission_overhead_pct"],
                        "avg_recovery_ms": rec_summary["avg_recovery_time_ms"] or 0.0,
                        "outdated_discarded": rec_summary["outdated_updates_discarded"],
                        "duplicate_inputs_prevented": cont_summary["duplicate_inputs_prevented"],
                        "stale_inputs_discarded": cont_summary["stale_inputs_discarded"],
                        "sync_completion_ms": cont_summary["sync_completion_ms"],
                        # v5 Feature 1-4 structured dashboard sections
                        "recovery": rec_summary,
                        "continuity": cont_summary,
                        "resources": {
                            "profile": sess.optimization_profile,
                            "cpu_percent": res_sample["cpu_percent"],
                            "mem_percent": res_sample["mem_percent"],
                            "mem_avail_mb": res_sample["mem_avail_mb"],
                            "adaptation_events": opt_res["adaptation_events"],
                            "bandwidth_saved": sess.data_saved,
                            "bandwidth_saved_str": C.format_bytes(sess.data_saved),
                        },
                    }
                    conn.send(C.STATUS, json.dumps(stats).encode())
                    self.ui.put(("stats", stats))
        except (OSError, ConnectionError):
            pass
        finally:
            conn.close()

    # ---- permissions + remote input (v2/v5) -------------------------------
    @property
    def allow_control(self):
        return self.mode != C.MODE_OFF

    def set_mode(self, mode, routine_input=None):
        """Called from the GUI thread. Never blocks (only flips fields / queues a notice)."""
        changed = mode != self.mode
        self.mode = mode
        if routine_input is not None:
            self.routine_input = routine_input
        sess = self.sess
        if changed:
            self.log(f"Permission mode: {C.MODE_LABELS[mode]}")
            if sess:
                if mode == C.MODE_OFF:
                    self._release_all(sess)
                self._notify("mode", f"Host changed permissions: {C.MODE_LABELS[mode]}")

    def _notify(self, kind, text):
        """Queue a PERM_NOTICE for the client. Sent in order by _notice_loop (own thread)."""
        sess = self.sess
        if sess:
            sess.notices.put({"kind": kind, "text": text, "perm": self.mode,
                              "pending": sess.pending is not None})

    def _notice_loop(self, conn, sess, conn_epoch=1):
        try:
            while sess.alive and not conn.closed and sess.continuity.epoch == conn_epoch:
                try:
                    msg = sess.notices.get(timeout=0.5)
                except queue.Empty:
                    continue
                conn.send(C.PERM_NOTICE, json.dumps(msg).encode())
        except (OSError, ConnectionError):
            pass

    def _handle_input(self, sess, ev):
        """Runs on the TCP receive thread, so it must NEVER block (no dialogs, no waiting)."""
        # Feature 2 & 4: Validate epoch, sequence ID deduplication, and staleness
        accepted, reason_code = sess.continuity.check_and_record_input(ev)
        if not accepted:
            if reason_code == "duplicate":
                # Acknowledge already-executed input so client tracker resolves it cleanly
                ev_id = ev.get("id")
                if ev_id is not None and self.conn and sess.alive:
                    try:
                        self.conn.send(C.INPUT_ACK, struct.pack(">I", int(ev_id)))
                    except Exception:
                        pass
            return

        mode = self.mode
        if mode == C.MODE_OFF or not sess.mon:
            self._ack_input_only(sess, ev)           # permission gate (FR-05): ACK telemetry, no OS inject
            return
        if mode == C.MODE_FULL:
            self._apply(sess, ev)                    # Mode A: behaves exactly like v1
            return

        # ------------------------- Mode B: per-action ------------------------
        now = time.time()
        reason = sess.detector.check(ev, now)        # always called: keeps detector state current
        with sess.plock:
            p = sess.pending
            if p is not None:                        # a prompt is open: hold follow-up events
                t = ev.get("t")
                held = p["held"]
                if t == "mm":
                    if held and held[-1].get("t") == "mm":
                        held[-1] = ev                # coalesce pointer moves
                    elif len(held) < C.HOLD_MAX:
                        held.append(ev)
                elif t in ("mu", "ku", "ms") and len(held) < C.HOLD_MAX:
                    held.append(ev)
                # presses (md / kd) are dropped while waiting: nothing new can launch meanwhile
                return
        if now < sess.grace_until:                   # recently approved: trust the follow-up clicks
            self._apply(sess, ev)
        elif reason:
            if now < sess.deny_until:                # recently denied: don't nag the host
                if now - sess.last_cd_log > 1.0:
                    sess.last_cd_log = now
                    self.log(f"Dropped app-launch attempt ({reason}): cooling down after a denial")
                self._ack_input_only(sess, ev)
            else:
                self._begin_approval(sess, ev, reason)
        elif self.routine_input:
            self._apply(sess, ev)
        else:
            self._ack_input_only(sess, ev)

    def _begin_approval(self, sess, ev, reason):
        box = {"ev": threading.Event(), "ok": False, "timeout": False,
               "deadline": time.time() + C.APPROVAL_TIMEOUT, "reason": reason}
        with sess.plock:
            sess.pending = {"ev": ev, "held": [], "reason": reason, "box": box}
        self.log(f"App-launch attempt held for approval: {reason}")
        self._notify("pending", f"Waiting for host approval ({reason})")
        threading.Thread(target=self._approval_worker, args=(sess, box), daemon=True).start()

    def _approval_worker(self, sess, box):
        """Own thread per prompt: waits for the GUI answer, then executes or drops the held event."""
        p = sess.pending
        try:
            self.ui.put(("launch_prompt", box["reason"], box))
            box["ev"].wait(C.APPROVAL_TIMEOUT + 1.0)     # the UI enforces 5 s; +1 s if the UI is stuck
            ok = bool(box["ok"]) and self.mode != C.MODE_OFF and sess.alive
            if ok:
                sess.grace_until = time.time() + C.APPROVAL_GRACE
                self._apply(sess, p["ev"])
                self.log(f"APPROVED app launch: {box['reason']}")
                self._notify("approved", "Host approved the app launch")
                while True:                              # replay held events in order; 'pending' stays
                    with sess.plock:                     # set until drained so new events queue behind
                        if not p["held"]:
                            sess.pending = None
                            break
                        e2 = p["held"].pop(0)
                    self._apply(sess, e2)
            else:
                timed_out = not box["ev"].is_set() or box["timeout"]
                with sess.plock:
                    sess.pending = None
                sess.deny_until = time.time() + C.DENY_COOLDOWN
                self._release_all(sess)                  # drop held input, reset key/button state
                why = "timed out (no answer in 5 s)" if timed_out else "denied by host"
                self.log(f"REJECTED app launch ({box['reason']}): {why}")
                self._notify("timeout" if timed_out else "denied", f"App launch {why}")
        except Exception as e:                           # never leave the session stuck in 'pending'
            self.log(f"Approval error: {e}")
        finally:
            with sess.plock:
                if sess.pending is p:
                    sess.pending = None

    def _ack_input_only(self, sess, ev):
        """Acknowledge receipt of input packet for telemetry without injecting OS actions."""
        with sess.input_lock:
            ev_id = ev.get("id")
            if ev_id is not None:
                sess.last_applied_input_id = int(ev_id)
                sess.processed_inputs += 1
                try:
                    if self.conn and sess.alive:
                        self.conn.send(C.INPUT_ACK, struct.pack(">I", int(ev_id)))
                except Exception:
                    pass
            else:
                sess.processed_inputs += 1

    def _apply(self, sess, ev):
        with sess.input_lock:
            self._inject(sess, ev)
            ev_id = ev.get("id")
            if ev_id is not None:
                sess.last_executed_input_id = max(sess.last_executed_input_id, int(ev_id))
                sess.last_applied_input_id = int(ev_id)
                sess.processed_inputs += 1
                try:
                    if self.conn and sess.alive:
                        self.conn.send(C.INPUT_ACK, struct.pack(">I", int(ev_id)))
                except Exception:
                    pass
            else:
                sess.processed_inputs += 1

    def _inject(self, sess, ev):
        if not sess.mon:
            return
        t = ev.get("t")
        if t in ("mm", "md", "mu"):
            x = min(max(float(ev["x"]), 0.0), 1.0)
            y = min(max(float(ev["y"]), 0.0), 1.0)
            sess.last_mouse_norm = (x, y)
            m = sess.mon
            if self.inject_os_input:
                self.mouse.position = (m["left"] + int(x * (m["width"] - 1)),
                                       m["top"] + int(y * (m["height"] - 1)))
            btn = BUTTONS.get(ev.get("b", 1), Button.left)
            if t == "md":
                if self.inject_os_input:
                    self.mouse.press(btn)
                sess.buttons.add(btn)
            elif t == "mu":
                if self.inject_os_input:
                    self.mouse.release(btn)
                sess.buttons.discard(btn)
        elif t == "ms":
            if self.inject_os_input:
                self.mouse.scroll(0, int(ev.get("dy", 0)))
        elif t in ("kd", "ku"):
            key = map_key(ev.get("k", ""), ev.get("c", ""))
            if key is None:
                return
            if t == "kd":
                if self.inject_os_input:
                    self.kb.press(key)
                sess.keys.add(key)
            else:
                if self.inject_os_input:
                    self.kb.release(key)
                sess.keys.discard(key)

    def _release_all(self, sess):
        with sess.input_lock:
            self._release_all_locked(sess)

    def _release_all_locked(self, sess):
        for k in list(sess.keys):
            try:
                if self.inject_os_input:
                    self.kb.release(k)
            except Exception:
                pass
        for b in list(sess.buttons):
            try:
                if self.inject_os_input:
                    self.mouse.release(b)
            except Exception:
                pass
        sess.keys.clear()
        sess.buttons.clear()

    # ---- host -> client file ---------------------------------------------
    def send_file(self, path):
        conn = self.conn
        if not conn:
            return
        self._fid += 1
        fid = self._fid

        def run():
            try:
                C.send_file(conn, path, fid,
                            lambda n, d, t: self.ui.put(("progress", "Sending " + n, d, t)))
                self.log(f"Sent '{os.path.basename(path)}' to client")
            except (OSError, RuntimeError) as e:
                self.log(f"File send failed: {e}")
        threading.Thread(target=run, daemon=True).start()


# =============================== GUI ======================================
class HostApp:
    def __init__(self):
        self.ui = queue.Queue()
        self.server = HostServer(self.ui)
        self.root = tk.Tk()
        self.root.title("Remote Desktop - HOST")
        self.root.geometry("760x980")
        self.root.minsize(640, 820)
        r = self.root

        top = ttk.LabelFrame(r, text="Session")
        top.pack(fill="x", padx=8, pady=3)
        ttk.Label(top, text="Your LAN IP:").grid(row=0, column=0, sticky="w", padx=6, pady=2)
        ttk.Label(top, text=", ".join(C.lan_ips()), font=("TkDefaultFont", 10, "bold")).grid(
            row=0, column=1, sticky="w")
        ttk.Label(top, text="Port:").grid(row=1, column=0, sticky="w", padx=6)
        self.v_port = tk.StringVar(value=str(C.DEFAULT_PORT))
        ttk.Entry(top, textvariable=self.v_port, width=8).grid(row=1, column=1, sticky="w")
        ttk.Label(top, text="Password:").grid(row=2, column=0, sticky="w", padx=6, pady=2)
        self.v_pw = tk.StringVar(value=str(secrets.randbelow(900000) + 100000))
        ttk.Entry(top, textvariable=self.v_pw, width=16).grid(row=2, column=1, sticky="w")
        self.btn_start = ttk.Button(top, text="Start hosting", command=self.toggle_host)
        self.btn_start.grid(row=0, column=2, rowspan=3, padx=12)

        perm = ttk.LabelFrame(r, text="Permissions (can be changed live)")
        perm.pack(fill="x", padx=8, pady=2)
        self.v_mode = tk.StringVar(value=C.MODE_OFF)
        self.v_routine = tk.BooleanVar(value=True)
        self.v_files = tk.BooleanVar(value=True)
        self.v_appr = tk.BooleanVar(value=True)
        for val, txt in ((C.MODE_OFF, "No remote control (view only)"),
                         (C.MODE_FULL, "Mode A - Session-wide (Full Control)"),
                         (C.MODE_PER_ACTION, "Mode B - Per-Action (App Openings Only)")):
            ttk.Radiobutton(perm, text=txt, value=val, variable=self.v_mode,
                            command=self.sync).pack(anchor="w", padx=6)
        ttk.Checkbutton(perm, text="Mode B: allow routine mouse/keyboard between prompts",
                        variable=self.v_routine, command=self.sync).pack(anchor="w", padx=28)
        ttk.Checkbutton(perm, text="Allow file transfer", variable=self.v_files,
                        command=self.sync).pack(anchor="w", padx=6)
        ttk.Checkbutton(perm, text="Ask me before accepting a client", variable=self.v_appr,
                        command=self.sync).pack(anchor="w", padx=6)

        # v4: region-based transmission toggle
        trans = ttk.LabelFrame(r, text="Transmission mode")
        trans.pack(fill="x", padx=8, pady=2)
        self.v_region = tk.BooleanVar(value=REGION_MODE_DEFAULT)
        ttk.Checkbutton(trans,
                        text="Region-based transmission (Implementation 1) - only transmit changed tiles",
                        variable=self.v_region, command=self.sync).pack(anchor="w", padx=6, pady=1)
        self.v_tile_size = tk.StringVar(value=str(DEFAULT_TILE_SIZE))
        tsz_row = ttk.Frame(trans)
        tsz_row.pack(anchor="w", padx=6, pady=1)
        ttk.Label(tsz_row, text="Tile size:").pack(side="left")
        for ts in ("64", "128", "256"):
            ttk.Radiobutton(tsz_row, text=f"{ts}px", value=ts, variable=self.v_tile_size,
                            command=self.sync).pack(side="left", padx=4)

        st = ttk.LabelFrame(r, text="Live Performance Dashboard & Connection Status")
        st.pack(fill="x", padx=8, pady=2)
        self.v_state = tk.StringVar(value="Not hosting")
        self.v_stats = tk.StringVar(value="-")
        self.lbl_state = ttk.Label(st, textvariable=self.v_state, font=("TkDefaultFont", 10, "bold"))
        self.lbl_state.pack(anchor="w", padx=6, pady=1)

        # Three live statistics in one row: Lag | Changed Tiles | Data Saved Till Now
        stat_bar = ttk.LabelFrame(st, text="Live Statistics")
        stat_bar.pack(fill="x", padx=6, pady=(1, 1))
        self.v_lag_val = tk.StringVar(value="Measuring...")
        self.v_tiles_val = tk.StringVar(value="-")
        self.v_saved_val = tk.StringVar(value="0.00 KB")

        f_lag = ttk.Frame(stat_bar)
        f_lag.pack(side="left", padx=(8, 12), pady=1)
        ttk.Label(f_lag, text="Lag: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(f_lag, textvariable=self.v_lag_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        ttk.Separator(stat_bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=1)

        f_tiles = ttk.Frame(stat_bar)
        f_tiles.pack(side="left", padx=(8, 12), pady=1)
        ttk.Label(f_tiles, text="Changed Tiles: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(f_tiles, textvariable=self.v_tiles_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        ttk.Separator(stat_bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=1)

        f_saved = ttk.Frame(stat_bar)
        f_saved.pack(side="left", padx=(8, 12), pady=1)
        ttk.Label(f_saved, text="Data Saved Till Now: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(f_saved, textvariable=self.v_saved_val, font=("TkDefaultFont", 8, "bold"),
                  foreground="#007700").pack(side="left")

        # Section A: Packet Recovery
        rec_bar = ttk.LabelFrame(st, text="A. Packet Recovery")
        rec_bar.pack(fill="x", padx=6, pady=(1, 1))
        self.v_rec_rate_val = tk.StringVar(value="100.0%")
        self.v_rec_miss_val = tk.StringVar(value="0 missed / 0 rec")
        self.v_rec_ovh_val = tk.StringVar(value="0 B (0.0%)")
        self.v_rec_time_val = tk.StringVar(value="N/A")
        self.v_rec_out_val = tk.StringVar(value="0")

        row_rec = ttk.Frame(rec_bar)
        row_rec.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_rec, text="Success Rate: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_rate_val, font=("TkDefaultFont", 8, "bold"), foreground="#007700").pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_rec, text="Updates: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_miss_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_rec, text="Retransmit Overhead: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_ovh_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_rec, text="Avg Recovery: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_time_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_rec, text="Outdated Discarded: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_out_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        # Section B: Session Reliability
        sess_bar = ttk.LabelFrame(st, text="B. Session Reliability")
        sess_bar.pack(fill="x", padx=6, pady=(1, 1))
        self.v_sess_state_val = tk.StringVar(value=C.STATE_DISCONNECTED)
        self.v_sess_recon_val = tk.StringVar(value="0 / 0")
        self.v_sess_dur_val = tk.StringVar(value="N/A")
        self.v_sess_sync_val = tk.StringVar(value="N/A")
        self.v_sess_up_val = tk.StringVar(value="0.0 s")
        self.v_sess_dup_val = tk.StringVar(value="0 dup / 0 stale")

        row_sess = ttk.Frame(sess_bar)
        row_sess.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_sess, text="State: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_sess_state_val, font=("TkDefaultFont", 8, "bold"), foreground="#0055bb").pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_sess, text="Reconnects (OK/Drops): ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_sess_recon_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_sess, text="Reconnect Time: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_sess_dur_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_sess, text="Sync Time: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_sess_sync_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_sess, text="Uptime: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_sess_up_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_sess, text="Guarded Inputs: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_sess_dup_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        # Section C: Resource Optimization & Network Adaptation
        net_bar = ttk.LabelFrame(st, text="C. Resource Optimization & Network Adaptation")
        net_bar.pack(fill="x", padx=6, pady=(1, 1))

        self.v_opt_prof_val = tk.StringVar(value=C.PROFILE_HIGH_PERF)
        self.v_cpu_mem_val = tk.StringVar(value="Measuring...")
        self.v_adapt_ev_val = tk.StringVar(value="0")
        self.v_jitter_val = tk.StringVar(value="Measuring...")
        self.v_bw_val = tk.StringVar(value="-")
        self.v_loss_val = tk.StringVar(value="N/A")
        self.v_net_status_val = tk.StringVar(value="Stable")
        self.v_net_pred_val = tk.StringVar(value="Stable")
        self.v_jpeg_q_val = tk.StringVar(value="-")
        self.v_cur_fps_val = tk.StringVar(value="-")
        self.v_scale_val = tk.StringVar(value="-")

        row_net1 = ttk.Frame(net_bar)
        row_net1.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_net1, text="Profile: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_opt_prof_val, font=("TkDefaultFont", 8, "bold"), foreground="#0055bb").pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_net1, text="Host CPU/RAM: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_cpu_mem_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_net1, text="Jitter: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_jitter_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_net1, text="BW: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_bw_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_net1, text="Loss: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_loss_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        row_net2 = ttk.Frame(net_bar)
        row_net2.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_net2, text="Status/Trend: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_net_status_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Label(row_net2, text="/", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_net_pred_val, font=("TkDefaultFont", 8, "bold"), foreground="#0055bb").pack(side="left")
        ttk.Separator(row_net2, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_net2, text="JPEG: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_jpeg_q_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net2, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_net2, text="FPS: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_cur_fps_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net2, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_net2, text="Scale: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_scale_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net2, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_net2, text="Adaptations: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_adapt_ev_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        # Section D: Input Queue and Mouse Movement
        inp_bar = ttk.LabelFrame(st, text="D. Input Queue & Mouse Movement Coalescing")
        inp_bar.pack(fill="x", padx=6, pady=(1, 1))

        self.v_inp_ack_val = tk.StringVar(value="Measuring...")
        self.v_inp_disp_val = tk.StringVar(value="Measuring...")
        self.v_inp_q_val = tk.StringVar(value="-")
        self.v_inp_proc_val = tk.StringVar(value="0")
        self.v_inp_coal_val = tk.StringVar(value="0 (0.0%)")

        row_inp = ttk.Frame(inp_bar)
        row_inp.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_inp, text="Input ACK: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_ack_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_inp, text="Input-to-Display: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_disp_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_inp, text="Queues (M/K): ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_q_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_inp, text="Processed: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_proc_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Label(row_inp, text="Coalesced: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_coal_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        ttk.Label(st, textvariable=self.v_stats).pack(anchor="w", padx=6, pady=1)

        fr = ttk.LabelFrame(r, text="File transfer")
        fr.pack(fill="x", padx=8, pady=3)
        row = ttk.Frame(fr)
        row.pack(fill="x", padx=6, pady=2)
        self.btn_send = ttk.Button(row, text="Send file to client...", command=self.pick_file,
                                   state="disabled")
        self.btn_send.pack(side="left")
        ttk.Button(row, text="Open received folder",
                   command=lambda: C.open_folder(RECV_DIR)).pack(side="left", padx=6)
        self.btn_disc = ttk.Button(row, text="Disconnect client", command=self.server.disconnect,
                                   state="disabled")
        self.btn_disc.pack(side="right")
        self.v_prog = tk.StringVar(value="No transfer")
        ttk.Label(fr, textvariable=self.v_prog).pack(anchor="w", padx=6)
        self.bar = ttk.Progressbar(fr, maximum=100)
        self.bar.pack(fill="x", padx=6, pady=2)

        lg = ttk.LabelFrame(r, text="Log")
        lg.pack(fill="both", expand=True, padx=8, pady=3)
        self.txt = tk.Text(lg, height=6, state="disabled", wrap="word")
        self.txt.pack(fill="both", expand=True, padx=4, pady=4)

        r.protocol("WM_DELETE_WINDOW", self.on_close)
        self.sync()
        r.after(100, self.poll)

    def sync(self):
        global DEFAULT_TILE_SIZE
        s = self.server
        s.allow_files, s.require_approval = self.v_files.get(), self.v_appr.get()
        s.set_mode(self.v_mode.get(), self.v_routine.get())
        s.region_mode = self.v_region.get()                  # v4
        try:
            ts = int(self.v_tile_size.get())
        except ValueError:
            ts = DEFAULT_TILE_SIZE
        if ts in RC.VALID_TILE_SIZES:
            DEFAULT_TILE_SIZE = ts

    def log(self, msg):
        self.txt.config(state="normal")
        self.txt.insert("end", time.strftime("[%H:%M:%S] ") + msg + "\n")
        self.txt.see("end")
        self.txt.config(state="disabled")

    def toggle_host(self):
        if self.server.running:
            self.server.stop()
            self.server = HostServer(self.ui)
            self.btn_start.config(text="Start hosting")
            self.v_state.set("Not hosting")
            self.log("Hosting stopped")
            self.sync()
            return
        try:
            self.server.start(int(self.v_port.get()), self.v_pw.get())
        except (OSError, ValueError) as e:
            messagebox.showerror("Cannot start", str(e))
            return
        self.btn_start.config(text="Stop hosting")
        self.v_state.set("Waiting for a client...")
        self.log(f"Listening on port {self.v_port.get()}")

    def pick_file(self):
        p = filedialog.askopenfilename(title="Choose a file to send to the client")
        if p:
            self.server.send_file(p)

    def poll(self):
        try:
            while True:
                ev = self.ui.get_nowait()
                k = ev[0]
                if k == "log":
                    self.log(ev[1])
                elif k == "approve":
                    box = ev[2]
                    box["ok"] = messagebox.askyesno(
                        "Incoming connection", f"Allow {ev[1]} to view this desktop?")
                    box["ev"].set()
                elif k == "launch_prompt":
                    self.ask_launch(ev[1], ev[2])
                elif k == "connected":
                    self.v_state.set(f"CONNECTED: {ev[1]}")
                    self.v_sess_state_val.set(C.STATE_CONNECTED)
                    self.v_lag_val.set("Measuring...")
                    self.v_jitter_val.set("Measuring...")
                    self.v_inp_ack_val.set("Measuring...")
                    self.v_inp_disp_val.set("Measuring...")
                    self.btn_send.config(state="normal")
                    self.btn_disc.config(state="normal")
                elif k == "reconnecting":
                    cs = ev[1]
                    self.v_state.set("RECONNECTING: waiting for client to resume...")
                    self.v_sess_state_val.set(C.STATE_RECONNECTING)
                    self.v_sess_recon_val.set(
                        f"{cs.get('successful_reconnections', 0)} / {cs.get('total_disconnections', 0)}")
                elif k == "disconnected":
                    self.v_state.set("Waiting for a client..." if self.server.running else "Not hosting")
                    self.v_sess_state_val.set(C.STATE_DISCONNECTED)
                    self.v_stats.set("-")
                    self.v_lag_val.set("Measuring...")
                    self.v_tiles_val.set("-")
                    self.v_saved_val.set("0.00 KB")
                    self.v_jitter_val.set("Measuring...")
                    self.v_bw_val.set("-")
                    self.v_loss_val.set("N/A")
                    self.v_net_status_val.set("Stable")
                    self.v_net_pred_val.set("Stable")
                    self.v_jpeg_q_val.set("-")
                    self.v_cur_fps_val.set("-")
                    self.v_scale_val.set("-")
                    self.v_inp_ack_val.set("Measuring...")
                    self.v_inp_disp_val.set("Measuring...")
                    self.v_inp_q_val.set("-")
                    self.v_inp_proc_val.set("0")
                    self.v_inp_coal_val.set("0 (0.0%)")
                    self.btn_send.config(state="disabled")
                    self.btn_disc.config(state="disabled")
                    self.log("Session closed")
                elif k == "stats":
                    s = ev[1]
                    lag_ms = s.get("lag")
                    if lag_ms is not None:
                        self.v_lag_val.set(f"{lag_ms:.1f} ms")
                    else:
                        self.v_lag_val.set("Measuring...")
                    if "changed_tiles" in s:
                        ch = s["changed_tiles"]
                        tot = s.get("total_tiles", 0)
                        if tot > 0:
                            self.v_tiles_val.set(f"{ch} tiles ({ch}/{tot})")
                        else:
                            self.v_tiles_val.set(f"{ch} tiles")
                    if "data_saved" in s:
                        self.v_saved_val.set(C.format_bytes(s["data_saved"]))

                    # A. Packet Recovery
                    rec = s.get("recovery", {})
                    if rec:
                        self.v_rec_rate_val.set(f"{rec.get('recovery_success_rate', 100.0):.1f}%")
                        self.v_rec_miss_val.set(
                            f"{rec.get('missing_updates_detected', 0)} miss / {rec.get('recovered_updates', 0)} rec"
                        )
                        self.v_rec_ovh_val.set(
                            f"{rec.get('retransmission_bytes_str', '0 B')} ({rec.get('retransmission_overhead_pct', 0.0):.2f}%)"
                        )
                        rt = rec.get("avg_recovery_time_ms")
                        self.v_rec_time_val.set(f"{rt:.1f} ms" if rt is not None else "0.0 ms")
                        self.v_rec_out_val.set(str(rec.get("outdated_updates_discarded", 0)))

                    # B. Session Reliability
                    cont = s.get("continuity", {})
                    if cont:
                        self.v_sess_state_val.set(cont.get("connection_state", C.STATE_CONNECTED))
                        self.v_sess_recon_val.set(
                            f"{cont.get('successful_reconnections', 0)} / {cont.get('total_disconnections', 0)}"
                        )
                        rd = cont.get("avg_reconnection_duration_ms")
                        self.v_sess_dur_val.set(f"{rd:.1f} ms" if rd is not None else "0.0 ms")
                        sc_ms = cont.get("sync_completion_time_ms")
                        self.v_sess_sync_val.set(f"{sc_ms:.1f} ms" if sc_ms is not None else "0.0 ms")
                        self.v_sess_up_val.set(f"{cont.get('session_uptime_s', 0.0):.1f} s")
                        self.v_sess_dup_val.set(
                            f"{cont.get('duplicate_inputs_prevented', 0)} dup / {cont.get('stale_inputs_discarded', 0)} stale"
                        )

                    # C. Resource Optimization
                    res = s.get("resources", {})
                    if res:
                        self.v_opt_prof_val.set(res.get("profile", C.PROFILE_HIGH_PERF))
                        cpu_p = res.get("cpu_percent")
                        mem_p = res.get("mem_percent")
                        avail_mb = res.get("mem_avail_mb")
                        if cpu_p is not None and mem_p is not None:
                            self.v_cpu_mem_val.set(f"{cpu_p:.1f}% / {mem_p:.1f}% ({avail_mb:.0f} MB free)")
                        else:
                            self.v_cpu_mem_val.set("Unavailable")
                        self.v_adapt_ev_val.set(str(res.get("adaptation_events", 0)))

                    jit = s.get("jitter")
                    self.v_jitter_val.set(f"{jit:.1f} ms" if jit is not None else "Measuring...")
                    self.v_bw_val.set(s.get("bandwidth_str", "-"))
                    self.v_loss_val.set(s.get("packet_loss", "N/A"))
                    self.v_net_status_val.set(s.get("net_status", "Stable"))
                    self.v_net_pred_val.set(s.get("net_pred", "Stable"))
                    self.v_jpeg_q_val.set(f"{s.get('quality', 75)}%")
                    self.v_cur_fps_val.set(str(s.get("fps", 0)))
                    self.v_scale_val.set(f"{s.get('scale', 1.0):.2f}x")
                    
                    # D. Input Queue & Coalescing
                    cis = s.get("client_input_stats", {})
                    proc_cnt = max(s.get("processed_inputs", 0), cis.get("processed", 0))
                    self.v_inp_proc_val.set(f"{proc_cnt:,}")
                    if cis.get("input_ack_ms") is not None:
                        self.v_inp_ack_val.set(f"{cis['input_ack_ms']:.1f} ms")
                    elif s.get("rtt") is not None:
                        self.v_inp_ack_val.set(f"{s['rtt']:.1f} ms")
                    if cis.get("input_to_display_ms") is not None:
                        self.v_inp_disp_val.set(f"{cis['input_to_display_ms']:.1f} ms")
                    elif s.get("rtt") is not None:
                        est_disp = float(s["rtt"]) + float(s.get("screen_delay") or 0.0)
                        self.v_inp_disp_val.set(f"{est_disp:.1f} ms")
                    if "mouse_queue_depth" in cis and "keyboard_queue_depth" in cis:
                        self.v_inp_q_val.set(
                            f"M:{cis['mouse_queue_depth']} K:{cis['keyboard_queue_depth']} "
                            f"(max {cis.get('max_queue_depth', 0)}, wait {cis.get('avg_queue_wait_ms', 0.0):.1f}ms)"
                        )
                    elif "qsize" in cis:
                        self.v_inp_q_val.set(str(cis["qsize"]))
                    if "coalesced" in cis:
                        eff = cis.get("coalescing_efficiency_pct", 0.0)
                        self.v_inp_coal_val.set(f"{cis['coalesced']:,} ({eff:.1f}%)")

                    region_info = ""
                    if s.get("region_mode"):
                        region_info = (f" | REGION: {s.get('regions_sent',0)} rgns sent, "
                                       f"{s.get('unchanged_frames',0)} unchanged frames")
                    rtt_str = f"{s['rtt']:.1f}" if s.get('rtt') is not None else "Measuring..."
                    lag_str = f"{s['lag']:.1f}" if s.get('lag') is not None else "Measuring..."
                    self.v_stats.set(
                        f"RTT {rtt_str} ms | lag {lag_str} ms | {s['fps']} fps | "
                        f"{s['kbps']} kbit/s | quality level {s['level']} (JPEG {s['quality']}, "
                        f"scale {int(s['scale'] * 100)}%) | control: {C.MODE_LABELS[s['perm']]}"
                        f"{' | PROMPT OPEN' if s['pending'] else ''}{region_info}")
                elif k == "progress":
                    _, name, done, total = ev
                    self.v_prog.set(f"{name}: {done:,}/{total:,} bytes")
                    self.bar["value"] = 100 * done / max(total, 1)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def ask_launch(self, reason, box):
        """Non-blocking approval prompt with a live countdown (messagebox.askyesno cannot time out).
        Answers by setting box['ok'] and box['ev']; the worker thread does the rest."""
        win = tk.Toplevel(self.root)
        win.title("App Launch Request")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        ttk.Label(win, text="Client is attempting to open an application.\nAllow this action?",
                  font=("TkDefaultFont", 11, "bold"), justify="center").pack(padx=18, pady=(14, 4))
        ttk.Label(win, text=f"Detected: {reason}").pack(padx=18)
        v = tk.StringVar()
        ttk.Label(win, textvariable=v).pack(pady=4)
        done = {"x": False}

        def finish(ok, timed_out=False):
            if done["x"]:
                return
            done["x"] = True
            box["ok"], box["timeout"] = ok, timed_out
            box["ev"].set()
            try:
                win.destroy()
            except tk.TclError:
                pass

        def tick():
            if done["x"]:
                return
            left = box["deadline"] - time.time()
            if left <= 0:
                finish(False, True)
                return
            v.set(f"Blocked automatically in {left:0.1f} s")
            win.after(100, tick)

        row = ttk.Frame(win)
        row.pack(pady=(4, 14))
        ttk.Button(row, text="Yes, allow", command=lambda: finish(True)).pack(side="left", padx=6)
        b_no = ttk.Button(row, text="No, block", command=lambda: finish(False))
        b_no.pack(side="left", padx=6)
        win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        win.bind("<Escape>", lambda e: finish(False))
        b_no.focus_set()
        win.lift()
        tick()

    def on_close(self):
        self.server.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    HostApp().run()
