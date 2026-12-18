"""
CLIENT application - views (and, if the host allows, controls) the host desktop.
Run:  python client.py
"""
import io
import numpy as np
import json
import os
import queue
import socket
import struct
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

import common as C
import region_coder as RC

RECV_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "received_from_host")


class RemoteClient:
    def __init__(self, ui):
        self.ui = ui
        self.conn = None
        self.alive = False
        self.frame, self.frame_lock = None, threading.Lock()
        self.frames_rx = 0
        self.last_rx = time.time()
        # Group 19: Priority-based input queue and tracking
        self.in_q = C.InputPriorityQueue(maxsize=500)
        self.input_tracker = C.ClientInputTracker()
        self.last_applied_input_id = 0
        self.receiver = None
        self._fid = 0
        # v4: persistent screen buffer for region-based reception
        self.screen_buf = RC.ScreenBuffer()
        self.region_mode = False   # True once we receive the first TILE_UPDATE
        # v5: Fault-tolerant session continuity & recovery state
        self.session_mgr = C.SessionContinuityManager(is_host=False)
        self._host = None
        self._port = None
        self._password = None
        self._user_disconnected = False
        self._reconnecting = False
        self._last_ack_seq = 0
        self._last_ack_ts = 0.0

    def log(self, m):
        self.ui.put(("log", m))

    def connect(self, host, port, password):
        self._host = host
        self._port = port
        self._password = password
        self._user_disconnected = False
        threading.Thread(target=self._run, args=(host, port, password), daemon=True).start()

    def simulate_network_drop(self):
        """Simulate a temporary transport drop to test automatic session reconnection."""
        if self.conn and self.alive:
            self.log("Simulating temporary network interruption...")
            try:
                self.conn.close()
            except OSError:
                pass

    def _run(self, host, port, password):
        try:
            self.ui.put(("state", f"Connecting to {host}:{port} ..."))
            sock = socket.create_connection((host, port), timeout=8)
            sock.settimeout(40)                      # host may take time to approve
            conn = C.Connection(sock)
            mtype, nonce = conn.recv()
            if mtype != C.HELLO:
                raise ConnectionError("not a remote-desktop host")
            conn.send(C.AUTH, C.auth_digest(password, nonce))
            mtype, p = conn.recv()
            if mtype == C.AUTH_FAIL:
                raise PermissionError(p.decode(errors="replace"))
            if mtype != C.AUTH_OK:
                raise ConnectionError("unexpected reply")
            sock.settimeout(None)
            self.conn, self.alive, self.last_rx = conn, True, time.time()
            self._reconnecting = False
            self.session_mgr.state = C.STATE_CONNECTED
            self.receiver = C.FileReceiver(
                RECV_DIR, lambda n, d, t: self.ui.put(("progress", n, d, t)), self.log)
            self.receiver.start_session(C.session_folder_name(), peer=host)   # v3
            self.ui.put(("connected", host))
            threading.Thread(target=self._out_worker, args=(conn,), daemon=True).start()
            threading.Thread(target=self._recovery_worker, args=(conn,), daemon=True).start()

            while self.alive and not self._user_disconnected:
                try:
                    self._recv_loop(self.conn)
                    break
                except (OSError, ConnectionError, ValueError) as e:
                    if self._user_disconnected or not self.alive:
                        break
                    if not (self.session_mgr.session_id and self.session_mgr.can_attempt_reconnect()):
                        self.log(f"Connection lost: {e}")
                        break
                    # Enter fault-tolerant automatic reconnection
                    self._reconnecting = True
                    self.session_mgr.on_disconnect_detected()
                    self.ui.put(("state", f"RECONNECTING to {host}:{port} (connection interrupted)..."))
                    if self.conn:
                        self.conn.close()
                    reconnected = self._attempt_reconnect_loop(host, port)
                    if not reconnected:
                        self.log("Automatic reconnection exhausted retry limit.")
                        break
        except PermissionError as e:
            self.ui.put(("denied", str(e)))
        except (OSError, ConnectionError, ValueError) as e:
            if self.alive:
                self.log(f"Connection lost: {e}")
            else:
                self.ui.put(("denied", f"Could not connect: {e}"))
        finally:
            was = self.alive
            self.alive = False
            self._reconnecting = False
            self.session_mgr.mark_disconnected()
            self.in_q.close()
            if self.conn:
                self.conn.close()
            if self.receiver:
                self.receiver.close_session()   # v3: keep partials + write summary
            self.conn = None
            if was:
                self.ui.put(("disconnected",))

    def _attempt_reconnect_loop(self, host, port):
        """Attempt automatic reconnection using exponential backoff and session resume token."""
        while self.alive and not self._user_disconnected and self.session_mgr.can_attempt_reconnect():
            delay = self.session_mgr.next_backoff_delay()
            attempt = self.session_mgr.reconnect_attempts
            max_att = self.session_mgr.max_retries
            self.ui.put(("state", f"Reconnecting ({attempt}/{max_att}) in {delay:.2f}s..."))
            deadline = time.time() + delay
            while time.time() < deadline:
                if self._user_disconnected or not self.alive:
                    return False
                time.sleep(0.04)
            try:
                sock = socket.create_connection((host, port), timeout=5)
                sock.settimeout(10)
                conn = C.Connection(sock)
                mtype, nonce = conn.recv()
                if mtype != C.HELLO:
                    conn.close()
                    continue
                resume_req = {
                    "session_id": self.session_mgr.session_id,
                    "token_hmac": self.session_mgr.create_resume_token_digest(nonce),
                    "token": self.session_mgr.resume_token,
                    "epoch": self.session_mgr.epoch,
                    "last_seq": self.screen_buf.last_contiguous_seq,
                }
                conn.send(C.SESSION_RESUME, json.dumps(resume_req).encode())
                mtype, p = conn.recv()
                if mtype != C.SESSION_RESUMED:
                    conn.close()
                    continue
                sock.settimeout(None)
                meta = json.loads(p)
                new_epoch = int(meta.get("epoch", self.session_mgr.epoch + 1))
                self.session_mgr.on_reconnect_success(new_epoch)
                self.screen_buf.set_epoch(new_epoch)
                self.input_tracker.set_epoch(new_epoch)
                release_evs = self.in_q.reconcile_for_reconnect(new_epoch)
                self.conn = conn
                self.last_rx = time.time()
                self._reconnecting = False
                self.ui.put(("state", f"SYNCHRONIZING session {self.session_mgr.session_id[:8]} (epoch {new_epoch})..."))
                # Queue safe release events for any keys/buttons held prior to interruption
                for rev in release_evs:
                    self.input_tracker.record_send(rev)
                    self.in_q.put_input(rev)
                threading.Thread(target=self._out_worker, args=(conn,), daemon=True).start()
                threading.Thread(target=self._recovery_worker, args=(conn,), daemon=True).start()
                return True
            except (OSError, ConnectionError, ValueError):
                continue
        return False

    def _recovery_worker(self, conn):
        """Periodically checks for missing/corrupted regions and dispatches selective recovery requests."""
        while self.alive and not self._reconnecting and self.conn is conn:
            time.sleep(0.06)
            if not self.alive or self._reconnecting or self.conn is not conn:
                break
            if self.region_mode:
                now = time.time()
                req = self.screen_buf.get_pending_recovery_request(now=now)
                if req is not None:
                    self.in_q.put_cmd(C.RECOVERY_REQ, json.dumps(req).encode(), urgent=True)
                elif (self.screen_buf.last_contiguous_seq > self._last_ack_seq and
                      now - self._last_ack_ts >= 0.25):
                    ack = self.screen_buf.get_ack_payload()
                    self._last_ack_seq = ack["ack_seq"]
                    self._last_ack_ts = now
                    self.in_q.put_cmd(C.REGION_ACK, json.dumps(ack).encode(), urgent=False)

    def _recv_loop(self, conn):
        while self.alive and self.conn is conn:
            mtype, p = conn.recv()
            self.last_rx = time.time()
            self.session_mgr.record_heartbeat()
            if mtype == C.SESSION_INIT:
                meta = json.loads(p)
                epoch = int(meta.get("epoch", 1))
                token = meta.get("resume_token") or meta.get("token", "")
                self.session_mgr.init_from_host(meta["session_id"], token, epoch)
                self.screen_buf.set_epoch(epoch)
                self.input_tracker.set_epoch(epoch)
                self.in_q.set_epoch(epoch)
            elif mtype == C.SESSION_SYNC_DONE:
                self.session_mgr.on_sync_completed()
                self.ui.put(("state", f"CONNECTED to {self._host} (Synchronized, epoch {self.session_mgr.epoch})"))
            elif mtype == C.FRAME:
                # Legacy full-frame message (when host is in non-region mode, or initial sync)
                if len(p) >= 8:
                    seq, last_id = struct.unpack(">II", p[:8])
                    img = Image.open(io.BytesIO(p[8:]))
                    if last_id > self.last_applied_input_id:
                        self.last_applied_input_id = last_id
                        self.input_tracker.on_frame_displayed(last_id)
                else:
                    seq = struct.unpack(">I", p[:4])[0]
                    img = Image.open(io.BytesIO(p[4:]))
                img.load()
                # Update both the legacy frame AND the screen buffer
                self.screen_buf.apply_full_frame(img)
                if self.session_mgr.state == C.STATE_SYNCHRONIZING or self.session_mgr.sync_completion_time_ms is None:
                    self.session_mgr.on_sync_completed()
                with self.frame_lock:
                    self.frame = img
                self.frames_rx += 1
                conn.send(C.ACK, struct.pack(">I", seq))
            elif mtype == C.TILE_UPDATE:          # v4/v5: region-based update + selective recovery
                ok = self.screen_buf.apply_tile_update(p)
                if ok:
                    if self.session_mgr.state == C.STATE_SYNCHRONIZING or self.session_mgr.sync_completion_time_ms is None:
                        self.session_mgr.on_sync_completed()
                    hdr = getattr(self.screen_buf, "last_header", None)
                    if hdr:
                        last_id = hdr.get("last_input_id", 0)
                        if last_id > self.last_applied_input_id:
                            self.last_applied_input_id = last_id
                            self.input_tracker.on_frame_displayed(last_id)
                        if "changed_tiles" in hdr:
                            self.ui.put(("live_stats", {
                                "changed_tiles": hdr["changed_tiles"],
                                "total_tiles": hdr.get("total_tiles", 0),
                                "data_saved": hdr.get("data_saved", 0),
                            }))
                    self.frames_rx += 1
                    self.region_mode = True
                    # Invalidate legacy frame so render() uses screen_buf
                    with self.frame_lock:
                        self.frame = None
                # Check if gap or corruption requires immediate recovery request
                req = self.screen_buf.get_pending_recovery_request()
                if req is not None:
                    self.in_q.put_cmd(C.RECOVERY_REQ, json.dumps(req).encode(), urgent=True)
            elif mtype == C.INPUT_ACK:
                if len(p) >= 8:
                    ack_id, ack_epoch = struct.unpack(">II", p[:8])
                    self.input_tracker.on_ack(ack_id, epoch=ack_epoch)
                elif len(p) >= 4:
                    ack_id = struct.unpack(">I", p[:4])[0]
                    self.input_tracker.on_ack(ack_id)
            elif mtype == C.PING:
                conn.send(C.PONG, p)
            elif mtype == C.STATUS:
                s = json.loads(p)
                # Merge client-side recovery and input queue metrics
                rec_stats = self.screen_buf.get_recovery_stats()
                s.update({
                    "client_missing_updates": rec_stats["missing_detected"],
                    "client_corrupted_updates": rec_stats["corrupted_detected"],
                    "client_recovered_updates": rec_stats["recovered_updates"],
                    "client_recovery_rate": rec_stats["recovery_success_rate"],
                    "client_avg_recovery_ms": rec_stats["avg_recovery_ms"],
                    "client_outdated_discarded": rec_stats["outdated_discarded"],
                })
                self.ui.put(("stats", s))
                # Report client-side input & recovery telemetry back to host
                q_stats = self.in_q.get_stats()
                c_stats = {
                    "input_ack_ms": self.input_tracker.input_ack_ms,
                    "input_to_display_ms": self.input_tracker.input_to_display_ms,
                    "qsize": self.in_q.qsize,
                    "mouse_queue_depth": q_stats["mouse_queue_depth"],
                    "keyboard_queue_depth": q_stats["keyboard_queue_depth"],
                    "max_queue_depth": q_stats["max_queue_depth"],
                    "avg_queue_wait_ms": q_stats["avg_queue_wait_ms"],
                    "coalesced": self.in_q.mouse_moves_coalesced,
                    "processed": self.in_q.events_processed,
                    "mouse_generated": q_stats["mouse_moves_generated"],
                    "mouse_sent": q_stats["mouse_moves_sent"],
                    "coalescing_reduction_pct": q_stats["coalescing_reduction_pct"],
                    "coalescing_efficiency_pct": q_stats["coalescing_efficiency_pct"],
                    "avg_queue_ms": q_stats["avg_queue_latency_ms"],
                    "max_queue_ms": q_stats["max_queue_latency_ms"],
                    "dropped_inputs": q_stats["dropped_stale_events"],
                    "missing_detected": rec_stats["missing_detected"],
                    "corrupted_detected": rec_stats["corrupted_detected"],
                    "recovered_updates": rec_stats["recovered_updates"],
                    "recovery_success_rate": rec_stats["recovery_success_rate"],
                    "avg_recovery_ms": rec_stats["avg_recovery_ms"],
                    "outdated_discarded": rec_stats["outdated_discarded"],
                }
                self.in_q.put_cmd(C.INPUT_STATS, json.dumps(c_stats).encode(), urgent=False)
            elif mtype == C.PERM_NOTICE:                 # v2: permission / approval feedback from host
                self.ui.put(("notice", json.loads(p)))
            elif mtype == C.FILE_START:
                self.receiver.on_start(conn, p)
            elif mtype == C.FILE_CHUNK:
                self.receiver.on_chunk(p)
            elif mtype == C.FILE_END:
                self.receiver.on_end(p)
            elif mtype == C.FILE_ERR:
                meta = json.loads(p)
                C.CANCELLED.add(int(meta["id"]))
                self.log(f"Host refused file: {meta.get('reason')}")
            elif mtype == C.BYE:
                self._user_disconnected = True
                self.log("Host ended the session")
                break

    def _out_worker(self, conn):
        """Sends queued input events so the GUI thread never blocks on the network."""
        while self.alive and not self._reconnecting and self.conn is conn:
            try:
                mtype, payload = self.in_q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                conn.send(mtype, payload)
            except OSError:
                break

    def send_input(self, ev):
        if self.alive and not self._reconnecting:
            self.input_tracker.record_send(ev)
            self.in_q.put_input(ev)

    def set_quality(self, mode):
        if self.alive:
            self.in_q.put_cmd(C.CONFIG, json.dumps({"mode": mode}).encode())

    def request_keyframe(self):                           # v4
        """Ask the host to send a forced full keyframe immediately."""
        if self.alive:
            self.in_q.put_cmd(C.KEYFRAME_REQUEST, b"", urgent=True)

    def simulate_packet_loss(self, burst: int = 6):       # v5
        """Ask the host to inject a burst of corrupted region updates to test selective recovery."""
        if self.alive:
            self.in_q.put_cmd(C.CONFIG, json.dumps({"sim_loss_burst": burst}).encode(), urgent=True)

    def take_frame(self):
        """Return the latest displayable frame.

        In region mode, returns the current screen buffer snapshot.
        In legacy mode, returns the last received full frame.
        """
        if self.region_mode:
            return self.screen_buf.get_snapshot()
        with self.frame_lock:
            f, self.frame = self.frame, None
        return f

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
                self.log(f"Sent '{os.path.basename(path)}' to host")
            except (OSError, RuntimeError) as e:
                self.log(f"File send failed: {e}")
        threading.Thread(target=run, daemon=True).start()

    def disconnect(self):
        self._user_disconnected = True
        c = self.conn
        if c:
            try:
                c.send(C.BYE)
            except OSError:
                pass
            self.alive = False
            self.in_q.close()
            c.close()


class ClientApp:
    QUALITY_CHOICES = ["Auto (adaptive)", "1 - lowest", "2", "3", "4", "5", "6 - best"]

    def __init__(self):
        self.ui = queue.Queue()
        self.client = RemoteClient(self.ui)
        self.root = tk.Tk()
        self.root.title("Remote Desktop - CLIENT")
        self.root.geometry("1220x920")
        self.rect = (0, 0, 1, 1)
        self.photo = None
        self.last_move = 0.0
        self.last_frames = 0
        self.last_rx_bytes = 0
        self.tag_launch = False          # v2: next left-click is flagged as "launch an app"
        r = self.root

        bar = ttk.Frame(r)
        bar.pack(fill="x", padx=6, pady=4)
        ttk.Label(bar, text="Host IP").pack(side="left")
        self.v_host = tk.StringVar(value="127.0.0.1")
        ttk.Entry(bar, textvariable=self.v_host, width=15).pack(side="left", padx=3)
        ttk.Label(bar, text="Port").pack(side="left")
        self.v_port = tk.StringVar(value=str(C.DEFAULT_PORT))
        ttk.Entry(bar, textvariable=self.v_port, width=6).pack(side="left", padx=3)
        ttk.Label(bar, text="Password").pack(side="left")
        self.v_pw = tk.StringVar()
        ttk.Entry(bar, textvariable=self.v_pw, width=12, show="*").pack(side="left", padx=3)
        self.btn_conn = ttk.Button(bar, text="Connect", command=self.toggle)
        self.btn_conn.pack(side="left", padx=6)
        self.v_ctrl = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Send my mouse/keyboard", variable=self.v_ctrl).pack(side="left", padx=6)
        self.btn_tag = ttk.Button(bar, text="Request app launch", command=self.arm_launch_tag)
        self.btn_tag.pack(side="left", padx=6)
        ttk.Label(bar, text="Quality").pack(side="left")
        self.cb_q = ttk.Combobox(bar, values=self.QUALITY_CHOICES, width=14, state="readonly")
        self.cb_q.current(0)
        self.cb_q.pack(side="left", padx=3)
        self.cb_q.bind("<<ComboboxSelected>>", self.on_quality)

        bar2 = ttk.Frame(r)
        bar2.pack(fill="x", padx=6)
        self.btn_send = ttk.Button(bar2, text="Send file to host...", command=self.pick_file,
                                   state="disabled")
        self.btn_send.pack(side="left")
        ttk.Button(bar2, text="Open received folder",
                   command=lambda: C.open_folder(RECV_DIR)).pack(side="left", padx=6)
        # v4: keyframe request button
        self.btn_kf = ttk.Button(bar2, text="Request Keyframe",
                                  command=self.request_keyframe, state="disabled")
        self.btn_kf.pack(side="left", padx=6)
        # v5: simulate temporary network interruption & selective packet recovery buttons
        self.btn_sim_drop = ttk.Button(bar2, text="Test Auto-Reconnect",
                                       command=lambda: self.client.simulate_network_drop(),
                                       state="disabled")
        self.btn_sim_drop.pack(side="left", padx=4)
        self.btn_sim_rec = ttk.Button(bar2, text="Test Packet Recovery",
                                      command=lambda: self.client.simulate_packet_loss(6),
                                      state="disabled")
        self.btn_sim_rec.pack(side="left", padx=4)
        self.v_prog = tk.StringVar(value="No transfer")
        ttk.Label(bar2, textvariable=self.v_prog).pack(side="left", padx=10)
        self.pbar = ttk.Progressbar(bar2, maximum=100, length=180)
        self.pbar.pack(side="left")

        # ---- Status and live statistics panels anchored at the bottom ----
        sb2 = ttk.Frame(r)
        sb2.pack(side="bottom", fill="x")
        self.v_notice = tk.StringVar(value="")
        ttk.Label(sb2, textvariable=self.v_notice, foreground="#0a5").pack(side="left", padx=6)

        sb = ttk.Frame(r)
        sb.pack(side="bottom", fill="x")
        self.v_state = tk.StringVar(value="Disconnected")
        self.v_stats = tk.StringVar(value="")
        ttk.Label(sb, textvariable=self.v_state, font=("TkDefaultFont", 10, "bold")).pack(side="left", padx=6)
        ttk.Label(sb, textvariable=self.v_stats).pack(side="left", padx=6)

        # ---- Section D: Input Queue & Mouse Movement ----
        inp_bar = ttk.LabelFrame(r, text="D. Input Queue & Mouse Movement")
        inp_bar.pack(side="bottom", fill="x", padx=6, pady=(1, 1))

        self.v_inp_ack_val = tk.StringVar(value="Measuring...")
        self.v_inp_disp_val = tk.StringVar(value="Measuring...")
        self.v_inp_q_val = tk.StringVar(value="0")
        self.v_inp_proc_val = tk.StringVar(value="0")
        self.v_inp_coal_val = tk.StringVar(value="0")
        self.v_mm_gen_val = tk.StringVar(value="0")
        self.v_mm_sent_val = tk.StringVar(value="0")
        self.v_mm_rate_val = tk.StringVar(value="0.0%")
        self.v_q_lat_val = tk.StringVar(value="0.0 / 0.0 ms")
        self.v_drop_inp_val = tk.StringVar(value="0")

        row_inp = ttk.Frame(inp_bar)
        row_inp.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_inp, text="Input ACK: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_ack_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_inp, text="Input-to-Display: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_disp_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_inp, text="Input Queue: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_q_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_inp, text="Processed Events: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_proc_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_inp, text="Coalesced Moves: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp, textvariable=self.v_inp_coal_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        row_inp2 = ttk.Frame(inp_bar)
        row_inp2.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_inp2, text="Moves Gen/Sent: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp2, textvariable=self.v_mm_gen_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Label(row_inp2, text=" / ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp2, textvariable=self.v_mm_sent_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp2, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_inp2, text="Reduction: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp2, textvariable=self.v_mm_rate_val, font=("TkDefaultFont", 8, "bold"), foreground="#007700").pack(side="left")
        ttk.Separator(row_inp2, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_inp2, text="Queue Avg/Max Latency: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp2, textvariable=self.v_q_lat_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_inp2, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_inp2, text="Dropped/Evicted: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_inp2, textvariable=self.v_drop_inp_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        # ---- Section B: Session Reliability & Reconnection ----
        sess_bar = ttk.LabelFrame(r, text="B. Session Reliability & Continuity")
        sess_bar.pack(side="bottom", fill="x", padx=6, pady=(1, 1))

        self.v_conn_state_val = tk.StringVar(value="Disconnected")
        self.v_disconn_val = tk.StringVar(value="0")
        self.v_reconn_val = tk.StringVar(value="0")
        self.v_reconn_ms_val = tk.StringVar(value="0.0 ms")
        self.v_uptime_val = tk.StringVar(value="0.0s")
        self.v_sync_ms_val = tk.StringVar(value="0.0 ms")
        self.v_dup_in_val = tk.StringVar(value="0")
        self.v_stale_in_val = tk.StringVar(value="0")

        row_sess = ttk.Frame(sess_bar)
        row_sess.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_sess, text="State: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_conn_state_val, font=("TkDefaultFont", 8, "bold"), foreground="#0055bb").pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_sess, text="Disconnects/Reconnects: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_disconn_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Label(row_sess, text=" / ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_reconn_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_sess, text="Avg Reconnect: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_reconn_ms_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_sess, text="Sync Time: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_sync_ms_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_sess, text="Uptime: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_uptime_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_sess, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_sess, text="Dup/Stale Inputs Blocked: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_dup_in_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Label(row_sess, text=" / ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_sess, textvariable=self.v_stale_in_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        # ---- Section A: Packet Recovery ----
        rec_bar = ttk.LabelFrame(r, text="A. Intelligent Packet Recovery")
        rec_bar.pack(side="bottom", fill="x", padx=6, pady=(1, 1))

        self.v_rec_tx_val = tk.StringVar(value="0")
        self.v_rec_miss_val = tk.StringVar(value="0")
        self.v_rec_ok_val = tk.StringVar(value="0")
        self.v_rec_rate_val = tk.StringVar(value="100.0%")
        self.v_rec_bytes_val = tk.StringVar(value="0 B")
        self.v_rec_ovh_val = tk.StringVar(value="0.00%")
        self.v_rec_ms_val = tk.StringVar(value="0.0 ms")
        self.v_rec_out_val = tk.StringVar(value="0")

        row_rec = ttk.Frame(rec_bar)
        row_rec.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_rec, text="Frames TX: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_tx_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_rec, text="Missing/Recovered: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_miss_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Label(row_rec, text=" / ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_ok_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_rec, text="Success Rate: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_rate_val, font=("TkDefaultFont", 8, "bold"), foreground="#007700").pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_rec, text="Retransmit Vol/Ovh: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_bytes_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Label(row_rec, text=" (", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_ovh_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Label(row_rec, text=")", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_rec, text="Avg Recovery: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_ms_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_rec, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_rec, text="Outdated Discarded: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_rec, textvariable=self.v_rec_out_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        # ---- Section C: Resource Optimization & Network Adaptation ----
        net_bar = ttk.LabelFrame(r, text="C. Resource Optimization & Network Adaptation")
        net_bar.pack(side="bottom", fill="x", padx=6, pady=(1, 1))

        self.v_jitter_val = tk.StringVar(value="Measuring...")
        self.v_bw_val = tk.StringVar(value="-")
        self.v_loss_val = tk.StringVar(value="N/A")
        self.v_net_status_val = tk.StringVar(value="Stable")
        self.v_net_pred_val = tk.StringVar(value="Stable")
        self.v_jpeg_q_val = tk.StringVar(value="-")
        self.v_cur_fps_val = tk.StringVar(value="-")
        self.v_scale_val = tk.StringVar(value="-")
        self.v_opt_prof_val = tk.StringVar(value="Balanced")
        self.v_cpu_val = tk.StringVar(value="0.0%")
        self.v_mem_val = tk.StringVar(value="0.0%")
        self.v_bw_saved_val = tk.StringVar(value="0 B")
        self.v_adapt_cnt_val = tk.StringVar(value="0")

        row_net1 = ttk.Frame(net_bar)
        row_net1.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_net1, text="Profile: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_opt_prof_val, font=("TkDefaultFont", 8, "bold"), foreground="#0055bb").pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net1, text="Host CPU: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_cpu_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net1, text="Host RAM: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_mem_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net1, text="Jitter: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_jitter_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net1, text="Bandwidth: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_bw_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net1, text="Loss: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_loss_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net1, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net1, text="Net Status/Pred: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_net_status_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Label(row_net1, text="/", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net1, textvariable=self.v_net_pred_val, font=("TkDefaultFont", 8, "bold"), foreground="#0055bb").pack(side="left")

        row_net2 = ttk.Frame(net_bar)
        row_net2.pack(fill="x", padx=4, pady=1)
        ttk.Label(row_net2, text="JPEG Quality: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_jpeg_q_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net2, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net2, text="Current FPS: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_cur_fps_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net2, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net2, text="Resolution Scale: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_scale_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        ttk.Separator(row_net2, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net2, text="Adapt Saved: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_bw_saved_val, font=("TkDefaultFont", 8, "bold"), foreground="#007700").pack(side="left")
        ttk.Separator(row_net2, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Label(row_net2, text="Adapt Events: ", font=("TkDefaultFont", 8)).pack(side="left")
        ttk.Label(row_net2, textvariable=self.v_adapt_cnt_val, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        # ---- Live 3-stat row: Lag | Changed Tiles | Data Saved Till Now ----
        stat_bar = ttk.LabelFrame(r, text="Live Statistics")
        stat_bar.pack(side="bottom", fill="x", padx=6, pady=(1, 1))

        self.v_lag_val = tk.StringVar(value="Measuring...")
        self.v_tiles_val = tk.StringVar(value="-")
        self.v_saved_val = tk.StringVar(value="0.00 KB")

        f_lag = ttk.Frame(stat_bar)
        f_lag.pack(side="left", padx=(8, 16), pady=2)
        ttk.Label(f_lag, text="Lag: ", font=("TkDefaultFont", 9)).pack(side="left")
        ttk.Label(f_lag, textvariable=self.v_lag_val, font=("TkDefaultFont", 9, "bold")).pack(side="left")

        ttk.Separator(stat_bar, orient="vertical").pack(side="left", fill="y", padx=8, pady=2)

        f_tiles = ttk.Frame(stat_bar)
        f_tiles.pack(side="left", padx=(8, 16), pady=2)
        ttk.Label(f_tiles, text="Changed Tiles: ", font=("TkDefaultFont", 9)).pack(side="left")
        ttk.Label(f_tiles, textvariable=self.v_tiles_val, font=("TkDefaultFont", 9, "bold")).pack(side="left")

        ttk.Separator(stat_bar, orient="vertical").pack(side="left", fill="y", padx=8, pady=2)

        f_saved = ttk.Frame(stat_bar)
        f_saved.pack(side="left", padx=(8, 16), pady=2)
        ttk.Label(f_saved, text="Data Saved Till Now: ", font=("TkDefaultFont", 9)).pack(side="left")
        ttk.Label(f_saved, textvariable=self.v_saved_val, font=("TkDefaultFont", 9, "bold"),
                  foreground="#007700").pack(side="left")

        # ---- Canvas fills all remaining central space ----
        self.canvas = tk.Canvas(r, bg="#202020", highlightthickness=0, takefocus=True)
        self.canvas.pack(fill="both", expand=True, padx=6, pady=4)
        self.item = self.canvas.create_image(0, 0, anchor="nw")
        self.msg = self.canvas.create_text(10, 10, anchor="nw", fill="#aaaaaa",
                                           text="Not connected.", font=("TkDefaultFont", 12))

        c = self.canvas
        c.bind("<Motion>", lambda e: self.mouse("mm", e, drag=False))
        c.bind("<B1-Motion>", lambda e: self.mouse("mm", e, b=1, drag=True))
        c.bind("<B2-Motion>", lambda e: self.mouse("mm", e, b=2, drag=True))
        c.bind("<B3-Motion>", lambda e: self.mouse("mm", e, b=3, drag=True))
        for b in (1, 2, 3):
            c.bind(f"<ButtonPress-{b}>", lambda e, b=b: (c.focus_set(), self.mouse("md", e, b)))
            c.bind(f"<ButtonRelease-{b}>", lambda e, b=b: self.mouse("mu", e, b))
        c.bind("<MouseWheel>", lambda e: self.scroll(1 if e.delta > 0 else -1))
        c.bind("<Button-4>", lambda e: self.scroll(1))
        c.bind("<Button-5>", lambda e: self.scroll(-1))
        c.bind("<KeyPress>", lambda e: self.key("kd", e))
        c.bind("<KeyRelease>", lambda e: self.key("ku", e))
        c.bind("<Enter>", lambda e: c.focus_set())

        r.protocol("WM_DELETE_WINDOW", self.on_close)
        r.after(30, self.render)
        r.after(100, self.poll)
        r.after(1000, self.tick)

    # ---- connection -------------------------------------------------------
    def toggle(self):
        if self.client.alive:
            self.client.disconnect()
            return
        try:
            port = int(self.v_port.get())
        except ValueError:
            messagebox.showerror("Error", "Port must be a number")
            return
        self.client = RemoteClient(self.ui)
        self.btn_conn.config(state="disabled")
        self.client.connect(self.v_host.get().strip(), port, self.v_pw.get())

    def on_quality(self, _e=None):
        i = self.cb_q.current()
        self.client.set_quality("auto" if i == 0 else i - 1)

    def arm_launch_tag(self):
        """Toggle: the next left-click is sent with launch=True so the host asks its user
        for approval even if the click would not be auto-detected as an app opening."""
        self.tag_launch = not self.tag_launch
        self.btn_tag.config(text="Click an app now... (cancel)" if self.tag_launch
                            else "Request app launch")

    def pick_file(self):
        p = filedialog.askopenfilename(title="Choose a file to send to the host")
        if p:
            self.client.send_file(p)

    def request_keyframe(self):              # v4
        """Send KEYFRAME_REQUEST to the host."""
        self.client.request_keyframe()

    # ---- input capture ------------------------------------------------------
    def norm(self, e):
        ox, oy, dw, dh = self.rect
        return min(max((e.x - ox) / dw, 0.0), 1.0), min(max((e.y - oy) / dh, 0.0), 1.0)

    def mouse(self, t, e, b=1, drag=False):
        if not (self.client.alive and self.v_ctrl.get()):
            return
        self.last_move = time.time()
        x, y = self.norm(e)
        ev = {"t": t, "x": x, "y": y, "b": b}
        if drag:
            ev["drag"] = True
        if t == "md" and b == 1 and self.tag_launch:     # v2: explicit "launch app" flag
            ev["launch"] = True
            self.tag_launch = False
            self.btn_tag.config(text="Request app launch")
        self.client.send_input(ev)

    def scroll(self, d):
        if self.client.alive and self.v_ctrl.get():
            self.client.send_input({"t": "ms", "dy": d})

    def key(self, t, e):
        if self.client.alive and self.v_ctrl.get():
            self.client.send_input({"t": t, "k": e.keysym, "c": e.char})
        return "break"

    # ---- display ---------------------------------------------------------
    def render(self):
        img = self.client.take_frame()
        if img is not None:
            last_id = getattr(self.client, "last_applied_input_id", 0)
            if last_id > 0:
                self.client.input_tracker.on_frame_displayed(last_id)
            cw, ch = max(self.canvas.winfo_width(), 1), max(self.canvas.winfo_height(), 1)
            s = min(cw / img.width, ch / img.height)
            dw, dh = max(1, int(img.width * s)), max(1, int(img.height * s))
            ox, oy = (cw - dw) // 2, (ch - dh) // 2
            self.rect = (ox, oy, dw, dh)
            self.photo = ImageTk.PhotoImage(img.resize((dw, dh), Image.Resampling.BILINEAR))
            self.canvas.itemconfig(self.item, image=self.photo)
            self.canvas.coords(self.item, ox, oy)
            self.canvas.itemconfig(self.msg, text="")
        self.root.after(30, self.render)

    def tick(self):
        c = self.client
        if c.alive:
            st = c.session_mgr.evaluate_health()
            self.v_conn_state_val.set(st)
            if not c._reconnecting and time.time() - c.last_rx > 10:
                if c.session_mgr.session_id and c.session_mgr.can_attempt_reconnect():
                    c.simulate_network_drop()
                else:
                    self.ui.put(("log", "No data from host for 10 s - disconnecting"))
                    c.disconnect()
            self.last_frames = c.frames_rx
        self.root.after(1000, self.tick)

    def poll(self):
        # Update client-side live input queue & latency metrics
        if self.client.alive:
            q_st = self.client.in_q.get_stats()
            self.v_inp_q_val.set(str(q_st["qsize"]))
            self.v_inp_proc_val.set(f"{q_st['events_processed']:,}")
            self.v_inp_coal_val.set(f"{q_st['mouse_moves_coalesced']:,}")
            self.v_mm_gen_val.set(f"{q_st['mouse_moves_generated']:,}")
            self.v_mm_sent_val.set(f"{q_st['mouse_moves_sent']:,}")
            self.v_mm_rate_val.set(f"{q_st['coalescing_reduction_pct']:.1f}%")
            self.v_q_lat_val.set(f"{q_st['avg_queue_latency_ms']:.2f} / {q_st['max_queue_latency_ms']:.2f} ms")
            self.v_drop_inp_val.set(str(q_st["dropped_stale_events"]))
            ack_ms = self.client.input_tracker.input_ack_ms
            self.v_inp_ack_val.set(f"{ack_ms:.1f} ms" if ack_ms is not None else "Measuring...")
            disp_ms = self.client.input_tracker.input_to_display_ms
            self.v_inp_disp_val.set(f"{disp_ms:.1f} ms" if disp_ms is not None else "Measuring...")
            sess_st = self.client.session_mgr.get_stats()
            self.v_conn_state_val.set(sess_st["connection_state"])
            self.v_disconn_val.set(str(sess_st["total_disconnections"]))
            self.v_reconn_val.set(str(sess_st["successful_reconnections"]))
            self.v_reconn_ms_val.set(f"{sess_st['avg_reconnect_ms']:.1f} ms")
            self.v_sync_ms_val.set(f"{sess_st['sync_completion_ms']:.1f} ms")
            self.v_uptime_val.set(f"{sess_st['session_uptime_s']:.1f}s")
        try:
            while True:
                ev = self.ui.get_nowait()
                k = ev[0]
                if k == "state":
                    self.v_state.set(ev[1])
                elif k == "log":
                    self.v_state.set(ev[1])
                elif k == "connected":
                    self.v_state.set(f"CONNECTED to {ev[1]}")
                    self.v_conn_state_val.set("Connected")
                    self.v_lag_val.set("Measuring...")
                    self.v_tiles_val.set("-")
                    self.v_saved_val.set("0.00 KB")
                    self.v_jitter_val.set("Measuring...")
                    self.v_inp_ack_val.set("Measuring...")
                    self.v_inp_disp_val.set("Measuring...")
                    self.btn_conn.config(text="Disconnect", state="normal")
                    self.btn_send.config(state="normal")
                    self.btn_kf.config(state="normal")    # v4
                    self.btn_sim_drop.config(state="normal")
                    self.btn_sim_rec.config(state="normal")
                    self.canvas.itemconfig(self.msg, text="Connected - waiting for first frame...")
                    self.canvas.focus_set()
                elif k == "denied":
                    self.v_state.set(ev[1])
                    self.btn_conn.config(text="Connect", state="normal")
                    messagebox.showwarning("Connection failed", ev[1])
                elif k == "disconnected":
                    self.v_state.set("Disconnected")
                    self.v_conn_state_val.set("Disconnected")
                    self.v_stats.set("")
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
                    self.v_inp_q_val.set("0")
                    self.v_inp_proc_val.set("0")
                    self.v_inp_coal_val.set("0")
                    self.btn_conn.config(text="Connect", state="normal")
                    self.btn_send.config(state="disabled")
                    self.btn_kf.config(state="disabled")  # v4
                    self.btn_sim_drop.config(state="disabled")
                    self.btn_sim_rec.config(state="disabled")
                    self.canvas.itemconfig(self.item, image="")
                    self.canvas.itemconfig(self.msg, text="Session ended.")
                elif k == "live_stats":
                    ls = ev[1]
                    ch = ls.get("changed_tiles", 0)
                    tot = ls.get("total_tiles", 0)
                    if tot > 0:
                        self.v_tiles_val.set(f"{ch} tiles ({ch}/{tot})")
                    else:
                        self.v_tiles_val.set(f"{ch} tiles")
                    self.v_saved_val.set(C.format_bytes(ls.get("data_saved", 0)))
                elif k == "stats":
                    s = ev[1]
                    res = s.get("resources") or {}
                    rec = s.get("recovery") or {}
                    cont = s.get("continuity") or {}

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

                    jit = s.get("jitter")
                    self.v_jitter_val.set(f"{jit:.1f} ms" if jit is not None else "Measuring...")
                    self.v_bw_val.set(s.get("bandwidth_str", "-"))
                    self.v_loss_val.set(s.get("packet_loss", "N/A"))
                    self.v_net_status_val.set(s.get("net_status", "Stable"))
                    self.v_net_pred_val.set(s.get("net_pred", "Stable"))
                    self.v_jpeg_q_val.set(f"{s.get('quality', 75)}%")
                    self.v_cur_fps_val.set(str(s.get("fps", 0)))
                    self.v_scale_val.set(f"{s.get('scale', 1.0):.2f}x")

                    prof = res.get("profile") or s.get("opt_profile", "Balanced")
                    cpu_p = res.get("cpu_percent") if res.get("cpu_percent") is not None else s.get("cpu_percent", 0.0)
                    mem_p = res.get("mem_percent") if res.get("mem_percent") is not None else s.get("mem_percent", 0.0)
                    avail_mb = res.get("mem_avail_mb") if res.get("mem_avail_mb") is not None else s.get("mem_avail_mb", 0.0)
                    bw_saved = res.get("bandwidth_saved") if res.get("bandwidth_saved") is not None else s.get("bw_saved_adapt", s.get("data_saved", 0))
                    adapt_ev = res.get("adaptation_events") if res.get("adaptation_events") is not None else s.get("adaptation_events", 0)

                    self.v_opt_prof_val.set(prof)
                    self.v_cpu_val.set(f"{float(cpu_p or 0.0):.1f}%")
                    self.v_mem_val.set(f"{float(mem_p or 0.0):.1f}% ({float(avail_mb or 0.0):.0f}MB)")
                    self.v_bw_saved_val.set(C.format_bytes(bw_saved or 0))
                    self.v_adapt_cnt_val.set(str(adapt_ev or 0))

                    # Section A: Packet Recovery
                    frames_tx = max(
                        s.get("frames_tx", 0),
                        rec.get("frames_transmitted", 0),
                        s.get("regions_sent", 0),
                        self.client.frames_rx,
                    )
                    self.v_rec_tx_val.set(f"{frames_tx:,}")
                    miss = max(
                        s.get("missing_updates", 0),
                        rec.get("missing_updates_detected", 0),
                        s.get("client_missing_updates", 0),
                    )
                    rec_ok = max(
                        s.get("recovered_updates", 0),
                        rec.get("recovered_updates", 0),
                        s.get("client_recovered_updates", 0),
                    )
                    rec_rate = rec.get("recovery_success_rate") if rec.get("recovery_success_rate") is not None else s.get("recovery_success_rate", 100.0)
                    retx_bytes = rec.get("retransmission_bytes") if rec.get("retransmission_bytes") is not None else s.get("retransmit_bytes", 0)
                    retx_ovh = rec.get("retransmission_overhead_pct") if rec.get("retransmission_overhead_pct") is not None else s.get("recovery_overhead_pct", 0.0)
                    avg_rec_ms = rec.get("avg_recovery_time_ms") if rec.get("avg_recovery_time_ms") is not None else (s.get("avg_recovery_ms") or s.get("client_avg_recovery_ms") or 0.0)
                    out_disc = max(
                        s.get("outdated_discarded", 0),
                        rec.get("outdated_updates_discarded", 0),
                        s.get("client_outdated_discarded", 0),
                    )
                    self.v_rec_miss_val.set(str(miss))
                    self.v_rec_ok_val.set(str(rec_ok))
                    self.v_rec_rate_val.set(f"{float(rec_rate):.1f}%")
                    self.v_rec_bytes_val.set(C.format_bytes(retx_bytes or 0))
                    self.v_rec_ovh_val.set(f"{float(retx_ovh or 0.0):.2f}%")
                    self.v_rec_ms_val.set(f"{float(avg_rec_ms or 0.0):.1f} ms")
                    self.v_rec_out_val.set(str(out_disc))

                    # Section B: Session Reliability (host + client continuity counters)
                    dup_in = max(
                        s.get("duplicate_inputs_prevented", 0),
                        cont.get("duplicate_inputs_prevented", 0),
                    )
                    stale_in = max(
                        s.get("stale_inputs_discarded", 0),
                        cont.get("stale_inputs_discarded", 0),
                    )
                    self.v_dup_in_val.set(str(dup_in))
                    self.v_stale_in_val.set(str(stale_in))
                    host_sync_ms = cont.get("sync_completion_time_ms") or s.get("sync_completion_ms")
                    if host_sync_ms and self.client.session_mgr.sync_completion_time_ms is None:
                        self.client.session_mgr.sync_completion_time_ms = float(host_sync_ms)

                    # Section D fallback before first input event is sent
                    if self.client.input_tracker.input_ack_ms is None and s.get("rtt") is not None:
                        self.v_inp_ack_val.set(f"{float(s['rtt']):.1f} ms")
                    if self.client.input_tracker.input_to_display_ms is None and s.get("rtt") is not None:
                        est_disp = float(s["rtt"]) + float(s.get("screen_delay") or 0.0)
                        self.v_inp_disp_val.set(f"{est_disp:.1f} ms")

                    mode = "auto" if s["mode"] == "auto" else "fixed"
                    region_info = ""
                    if s.get("region_mode"):
                        region_info = (f" | REGION MODE: {s.get('regions_sent',0)} rgns, "
                                       f"{s.get('unchanged_frames',0)} skip")
                    rtt_str = f"{s['rtt']:.1f}" if s.get('rtt') is not None else "Measuring..."
                    lag_str = f"{s['lag']:.1f}" if s.get('lag') is not None else "Measuring..."
                    self.v_stats.set(
                        f"RTT {rtt_str} ms | lag {lag_str} ms | {s['fps']} fps | {s['kbps']} kbit/s | "
                        f"level {s['level']} ({mode}, {prof}, JPEG {s['quality']}, scale {int(s['scale'] * 100)}%) | "
                        f"Control: {C.MODE_LABELS.get(s.get('perm'), '?')}"
                        f"{' (waiting for host approval)' if s.get('pending') else ''} | "
                        f"File transfer: {'on' if s['files'] else 'off'}{region_info}")
                elif k == "notice":                      # v2: approval / permission feedback
                    n = ev[1]
                    self.v_notice.set(n.get("text", ""))
                    self.root.after(6000, lambda t=n.get("text", ""):
                                    self.v_notice.set("") if self.v_notice.get() == t else None)
                elif k == "progress":
                    _, name, done, total = ev
                    self.v_prog.set(f"{name}: {100 * done // max(total, 1)}%")
                    self.pbar["value"] = 100 * done / max(total, 1)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def on_close(self):
        self.client.disconnect()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    ClientApp().run()
