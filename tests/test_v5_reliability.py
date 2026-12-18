"""
test_v5_reliability.py — Comprehensive Unit & Integration Test Suite for v5 Enhancements:
  1. Intelligent Packet Recovery Mechanism (Phase 7A)
  2. Fault-Tolerant Remote Session Continuity (Phase 7B)
  3. Resource-Aware Remote Desktop Optimization (Phase 7C)
  4. Reliable Mouse Movement Coalescing and Input Queue Management (Phase 7D)
  5. End-to-End Loopback Stress & Comparative Verification (Phase 7E)

Run:
    python -m unittest test_v5_reliability.py -v
"""
import io
import json
import queue
import random
import socket
import struct
import threading
import time
import unittest
from unittest.mock import MagicMock

import numpy as np
from PIL import Image, ImageDraw

import common as C
import region_coder as RC
import host as H
import client as CL


def make_test_screen(w=384, h=256, seed=0) -> Image.Image:
    """Create a deterministic synthetic desktop frame with distinct coloured blocks."""
    rng = random.Random(seed)
    img = Image.new("RGB", (w, h), (25, 30, 40))
    draw = ImageDraw.Draw(img)
    for _ in range(8):
        x0 = rng.randint(0, w - 64)
        y0 = rng.randint(0, h - 64)
        color = (rng.randint(40, 250), rng.randint(40, 250), rng.randint(40, 250))
        draw.rectangle([x0, y0, x0 + 60, y0 + 60], fill=color)
    return img


def get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ===========================================================================
# PHASE 7A: Intelligent Packet Recovery Tests
# ===========================================================================

class TestPacketRecoveryMechanism(unittest.TestCase):
    """Tests selective region recovery, revision tracking, corruption detection,
    out-of-order/delayed update rejection, and loss rates (1%, 3%, 5%, 10%).
    """

    def test_header_crc32_and_metadata_fields(self):
        """Verify encoded regions carry region_seq, tile_revs, tile_ids, crc32, and ts."""
        tx = RC.RegionTransmitter(384, 256, tile_size=128, keyframe_interval=100)
        tx.set_session_context("sess_abc", epoch=2)
        img = make_test_screen(384, 256, seed=1)
        updates = tx.process_frame(img, frame_id=1)
        self.assertGreater(len(updates), 0)

        dec = RC.RegionDecoder()
        for span, payload in updates:
            hdr, decoded_img = dec.decode(payload)
            self.assertIn("region_seq", hdr)
            self.assertIn("crc32", hdr)
            self.assertIn("tile_ids", hdr)
            self.assertIn("tile_revs", hdr)
            self.assertIn("ts", hdr)
            self.assertEqual(hdr["epoch"], 2)
            self.assertEqual(hdr["session_id"], "sess_abc")
            self.assertEqual(decoded_img.size, (span.w, span.h))

    def test_corrupted_payload_detection_and_selective_recovery(self):
        """Corrupted JPEG bytes must fail CRC32 check, record corruption, and recover selectively."""
        tx = RC.RegionTransmitter(384, 256, tile_size=128, keyframe_interval=100)
        sched = RC.PacketRecoveryScheduler()
        buf = RC.ScreenBuffer()

        # Frame 1: Initial keyframe
        f1 = make_test_screen(384, 256, seed=10)
        for _, p in tx.process_frame(f1, frame_id=1):
            self.assertTrue(buf.apply_tile_update(p))

        # Frame 2: Modify top-left tile (0_0)
        f2 = f1.copy()
        ImageDraw.Draw(f2).rectangle([10, 10, 100, 100], fill=(255, 0, 0))
        updates = tx.process_frame(f2, frame_id=2)
        self.assertEqual(len(updates), 1)
        _, raw_payload = updates[0]

        # Corrupt the last 16 bytes of the JPEG payload (header remains readable via peek_header)
        corrupted = bytearray(raw_payload)
        for i in range(1, 17):
            corrupted[-i] ^= 0xFF
        corrupted = bytes(corrupted)

        # Client rejects corrupted update and records missing/corrupted stats
        ok = buf.apply_tile_update(corrupted)
        self.assertFalse(ok)
        self.assertEqual(buf.corrupted_updates_detected, 1)
        self.assertEqual(buf.missing_updates_detected, 1)

        # Client generates selective recovery request immediately
        req = buf.get_pending_recovery_request(rtt_ms=10.0)
        self.assertIsNotNone(req)
        self.assertIn("0_0", req["missing_tiles"])

        # Host scheduler processes request and generates selective recovery payload
        need_kf = sched.on_recovery_request(req, tx, current_epoch=1)
        self.assertFalse(need_kf)
        rec_payloads = sched.pop_recovery_payloads(tx, frame_id=2, current_epoch=1)
        self.assertEqual(len(rec_payloads), 1)

        # Client applies selective recovery payload and verifies recovery stats
        self.assertTrue(buf.apply_tile_update(rec_payloads[0]))
        stats = buf.get_recovery_stats()
        self.assertEqual(stats["recovered_updates"], 1)
        self.assertEqual(stats["recovery_success_rate"], 100.0)
        self.assertIsNotNone(stats["avg_recovery_time_ms"])

    def test_duplicate_and_outdated_revision_rejection(self):
        """Out-of-order older revisions and duplicate packets must be rejected."""
        tx = RC.RegionTransmitter(256, 256, tile_size=128, keyframe_interval=100)
        buf = RC.ScreenBuffer()

        # Frame 1: Keyframe
        f1 = Image.new("RGB", (256, 256), (20, 20, 20))
        for _, p in tx.process_frame(f1, frame_id=1):
            buf.apply_tile_update(p)

        # Frame 2: Tile 0_0 turns RED (revision 2)
        f2 = f1.copy()
        ImageDraw.Draw(f2).rectangle([0, 0, 127, 127], fill=(250, 0, 0))
        u2 = tx.process_frame(f2, frame_id=2)
        self.assertEqual(len(u2), 1)
        pkt_rev2 = u2[0][1]

        # Frame 3: Tile 0_0 turns GREEN (revision 3)
        f3 = f2.copy()
        ImageDraw.Draw(f3).rectangle([0, 0, 127, 127], fill=(0, 250, 0))
        u3 = tx.process_frame(f3, frame_id=3)
        self.assertEqual(len(u3), 1)
        pkt_rev3 = u3[0][1]

        # Suppose pkt_rev3 arrives first (pkt_rev2 was delayed/missing)
        self.assertTrue(buf.apply_tile_update(pkt_rev3))
        self.assertEqual(buf.missing_updates_detected, 1)  # gap detected for pkt_rev2's seq

        # Duplicate arrival of pkt_rev3 must be rejected as duplicate
        self.assertFalse(buf.apply_tile_update(pkt_rev3))
        self.assertEqual(buf.duplicate_updates_detected, 1)

        # Now delayed pkt_rev2 (older revision 2 < current revision 3) arrives late:
        # Must be rejected as outdated and must NOT overwrite the newer GREEN tile with RED!
        self.assertFalse(buf.apply_tile_update(pkt_rev2))
        self.assertGreaterEqual(buf.outdated_updates_discarded, 1)

        snap = buf.get_snapshot()
        r, g, b = snap.getpixel((64, 64))
        self.assertGreater(g, 200)
        self.assertLess(r, 50)

    def test_simulated_packet_loss_1_3_5_10_percent(self):
        """Test selective packet recovery across 1%, 3%, 5%, and 10% update loss rates."""
        for loss_rate in (0.01, 0.03, 0.05, 0.10):
            with self.subTest(loss_rate=f"{int(loss_rate * 100)}%"):
                rng = random.Random(42 + int(loss_rate * 100))
                tx = RC.RegionTransmitter(512, 384, tile_size=128, keyframe_interval=500)
                sched = RC.PacketRecoveryScheduler()
                buf = RC.ScreenBuffer()

                base = Image.new("RGB", (512, 384), (30, 30, 30))
                # Send initial keyframe reliably
                for _, p in tx.process_frame(base, frame_id=0):
                    buf.apply_tile_update(p)
                    sched.record_region_sent(len(p))
                sched.record_frame_sent()

                # Simulate 120 frames with individual tile changes so we generate ~200+ region updates
                cols, rows = 4, 3
                for fid in range(1, 121):
                    # Modify 2 non-adjacent tiles per frame
                    c1 = (fid * 2) % cols
                    r1 = (fid) % rows
                    c2 = (c1 + 2) % cols
                    r2 = (r1 + 1) % rows
                    draw = ImageDraw.Draw(base)
                    color1 = ((fid * 37) % 255, (fid * 73) % 255, (fid * 19) % 255)
                    color2 = ((fid * 53) % 255, (fid * 11) % 255, (fid * 97) % 255)
                    draw.rectangle([c1 * 128 + 4, r1 * 128 + 4, c1 * 128 + 120, r1 * 128 + 120], fill=color1)
                    draw.rectangle([c2 * 128 + 4, r2 * 128 + 4, c2 * 128 + 120, r2 * 128 + 120], fill=color2)

                    updates = tx.process_frame(base, frame_id=fid)
                    sched.record_frame_sent()
                    for _, p in updates:
                        sched.record_region_sent(len(p))
                        if rng.random() < loss_rate:
                            # Simulate packet drop
                            continue
                        buf.apply_tile_update(p)

                    # Periodically run recovery cycle (just like client _recovery_worker)
                    req = buf.get_pending_recovery_request(rtt_ms=1.0)
                    if req:
                        sched.on_recovery_request(req, tx, current_epoch=1)
                        for rec_p in sched.pop_recovery_payloads(tx, frame_id=fid, current_epoch=1, max_regions=8):
                            buf.apply_tile_update(rec_p)

                # Final flush of any trailing gap at the end of the stream
                # Send one tiny probe or let reorder grace expire (8ms)
                time.sleep(0.015)
                req = buf.get_pending_recovery_request(rtt_ms=1.0)
                if req:
                    sched.on_recovery_request(req, tx, current_epoch=1)
                    for rec_p in sched.pop_recovery_payloads(tx, frame_id=121, current_epoch=1, max_regions=16):
                        buf.apply_tile_update(rec_p)

                rec_stats = buf.get_recovery_stats()
                self.assertEqual(rec_stats["pending_missing_count"], 0)
                self.assertGreaterEqual(rec_stats["recovery_success_rate"], 95.0)
                # Verify reconstructed client buffer matches host's final screen closely (JPEG PSNR/MAE)
                snap = buf.get_snapshot()
                diff = np.abs(np.asarray(snap, dtype=np.int16) - np.asarray(base, dtype=np.int16)).mean()
                self.assertLess(diff, 8.0, f"Screen drifted under {loss_rate*100}% loss (MAE={diff:.2f})")


# ===========================================================================
# PHASE 7B: Fault-Tolerant Session Continuity & Reconnection Tests
# ===========================================================================

class TestSessionContinuityMechanism(unittest.TestCase):
    """Tests connection states, exponential backoff, HMAC session resume tokens,
    input operation epoch & ID deduplication, and live automatic reconnection.
    """

    def test_connection_states_and_metrics(self):
        mgr = C.SessionContinuityManager()
        self.assertEqual(mgr.state, C.STATE_DISCONNECTED)

        mgr.set_state(C.STATE_CONNECTED)
        self.assertEqual(mgr.state, C.STATE_CONNECTED)

        mgr.set_state(C.STATE_UNSTABLE)
        self.assertEqual(mgr.state, C.STATE_UNSTABLE)

        mgr.set_state(C.STATE_RECONNECTING)
        self.assertEqual(mgr.total_disconnections, 1)

        time.sleep(0.01)
        mgr.set_state(C.STATE_SYNCHRONIZING)
        self.assertEqual(mgr.successful_reconnections, 1)
        self.assertIsNotNone(mgr.avg_reconnection_duration_ms)

        time.sleep(0.01)
        mgr.set_state(C.STATE_CONNECTED)
        self.assertIsNotNone(mgr.sync_completion_time_ms)

    def test_resume_token_hmac_validation(self):
        host_mgr = C.SessionContinuityManager()
        nonce = b"0123456789abcdef"
        valid_hmac = host_mgr.create_resume_token_digest(nonce)

        # Valid request
        self.assertTrue(host_mgr.verify_resume_request({
            "session_id": host_mgr.session_id,
            "token_hmac": valid_hmac,
        }, nonce))

        # Wrong session ID
        self.assertFalse(host_mgr.verify_resume_request({
            "session_id": "wrong_id",
            "token_hmac": valid_hmac,
        }, nonce))

        # Forged HMAC
        self.assertFalse(host_mgr.verify_resume_request({
            "session_id": host_mgr.session_id,
            "token_hmac": "00" * 32,
        }, nonce))

    def test_input_deduplication_epoch_and_staleness_safety(self):
        mgr = C.SessionContinuityManager()
        mgr.epoch = 2

        # 1. Valid input in epoch 2
        ok, reason = mgr.check_and_record_input({"t": "kd", "k": "a", "id": 10, "epoch": 2, "client_ts": time.time()})
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

        # 2. Duplicate input ID 10 -> rejected
        ok, reason = mgr.check_and_record_input({"t": "kd", "k": "a", "id": 10, "epoch": 2, "client_ts": time.time()})
        self.assertFalse(ok)
        self.assertEqual(reason, "duplicate")
        self.assertEqual(mgr.duplicate_inputs_prevented, 1)

        # 3. Older input ID 9 -> rejected as duplicate/already-passed
        ok, reason = mgr.check_and_record_input({"t": "kd", "k": "b", "id": 9, "epoch": 2, "client_ts": time.time()})
        self.assertFalse(ok)
        self.assertEqual(reason, "duplicate")
        self.assertEqual(mgr.duplicate_inputs_prevented, 2)

        # 4. Delayed packet from older connection epoch (epoch 1 < 2) -> rejected
        ok, reason = mgr.check_and_record_input({"t": "md", "b": 1, "id": 11, "epoch": 1, "client_ts": time.time()})
        self.assertFalse(ok)
        self.assertEqual(reason, "old_epoch")
        self.assertEqual(mgr.old_epoch_inputs_rejected, 1)

        # 5. Stale press event (client_ts 10 seconds ago) -> rejected
        ok, reason = mgr.check_and_record_input({"t": "kd", "k": "c", "id": 12, "epoch": 2, "client_ts": time.time() - 10.0})
        self.assertFalse(ok)
        self.assertEqual(reason, "stale")
        self.assertGreaterEqual(mgr.stale_inputs_discarded, 2)

        # 6. Key release (ku) is NEVER rejected for age staleness so stuck keys cannot happen
        ok, reason = mgr.check_and_record_input({"t": "ku", "k": "a", "id": 13, "epoch": 2, "client_ts": time.time() - 10.0})
        self.assertTrue(ok)

    def test_live_automatic_reconnection_and_repeated_interruptions(self):
        """Test live client-host automatic reconnection across multiple temporary network drops."""
        port = get_free_port()
        host_ui = queue.Queue()
        client_ui = queue.Queue()

        server = H.HostServer(host_ui)
        server.require_approval = False
        server.mode = C.MODE_FULL
        server.inject_os_input = False
        server.start(port, "reconnect_pw")

        client = CL.RemoteClient(client_ui)
        try:
            client.connect("127.0.0.1", port, "reconnect_pw")

            # Wait for initial connection and SESSION_INIT
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if client.alive and client.session_mgr.session_id and client.frames_rx >= 1:
                    break
                time.sleep(0.05)

            self.assertTrue(client.alive)
            initial_sid = client.session_mgr.session_id
            self.assertTrue(len(initial_sid) > 0)
            self.assertEqual(client.session_mgr.epoch, 1)

            # Perform 2 consecutive temporary network interruptions
            for expected_epoch in (2, 3):
                frames_before = client.frames_rx
                client.simulate_network_drop()

                # Wait for automatic reconnection and synchronization to complete
                reconn_deadline = time.time() + 6.0
                while time.time() < reconn_deadline:
                    if (client.session_mgr.epoch == expected_epoch and
                            client.session_mgr.state == C.STATE_CONNECTED and
                            client.frames_rx > frames_before):
                        break
                    time.sleep(0.05)

                self.assertEqual(client.session_mgr.session_id, initial_sid)
                self.assertEqual(client.session_mgr.epoch, expected_epoch)
                self.assertEqual(client.session_mgr.state, C.STATE_CONNECTED)

            # Verify reconnection statistics on both client and host
            c_stats = client.session_mgr.get_stats()
            self.assertEqual(c_stats["total_disconnections"], 2)
            self.assertEqual(c_stats["successful_reconnections"], 2)
            self.assertGreater(c_stats["avg_reconnect_ms"], 0.0)

            h_stats = server.sess.continuity.get_summary()
            self.assertEqual(h_stats["successful_reconnections"], 2)
            self.assertEqual(h_stats["epoch"], 3)
        finally:
            client.disconnect()
            server.stop()


# ===========================================================================
# PHASE 7C: Resource-Aware Optimization Tests
# ===========================================================================

class TestResourceOptimizationMechanism(unittest.TestCase):
    """Tests host CPU/RAM monitoring, operational profile switching,
    static screen backoff, and hysteresis.
    """

    def test_resource_monitor_sampling(self):
        rm = C.ResourceMonitor(min_interval_s=0.05)
        snap = rm.sample(force=True)
        self.assertIn("cpu_percent", snap)
        self.assertIn("memory_percent", snap)
        self.assertIn("memory_avail_mb", snap)
        self.assertIsNotNone(snap["cpu_percent"])
        self.assertGreaterEqual(snap["cpu_percent"], 0.0)
        self.assertGreater(snap["memory_avail_mb"], 0.0)

    def test_operational_profile_transitions_and_hysteresis(self):
        engine = C.ResourceOptimizationEngine(levels=H.LEVELS)
        t0 = 1000.0

        # 1. Normal CPU/memory & healthy network -> High Performance
        res = engine.evaluate(
            cpu_pct=20.0, mem_pct=45.0, mem_avail_mb=4096.0,
            rtt_ms=12.0, net_status="Excellent", net_pred="Stable",
            screen_delay_ms=15.0, loss_pct=0.0, conn_state=C.STATE_CONNECTED,
            mode="auto", now=t0
        )
        self.assertEqual(res["profile"], C.PROFILE_HIGH_PERF)
        self.assertGreaterEqual(res["level"], 4)

        # 2. High CPU usage (88%) -> Resource Saving profile
        t1 = t0 + 2.0
        res = engine.evaluate(
            cpu_pct=88.0, mem_pct=50.0, mem_avail_mb=4096.0,
            rtt_ms=15.0, net_status="Good", net_pred="Stable",
            screen_delay_ms=25.0, loss_pct=0.0, conn_state=C.STATE_CONNECTED,
            mode="auto", now=t1
        )
        self.assertEqual(res["profile"], C.PROFILE_RESOURCE_SAVING)
        self.assertLessEqual(res["level"], 2)
        self.assertEqual(res["change_threshold"], 12)

        # 3. Unstable network / high loss (6%) -> Recovery Mode profile
        t2 = t1 + 2.0
        res = engine.evaluate(
            cpu_pct=35.0, mem_pct=50.0, mem_avail_mb=4096.0,
            rtt_ms=240.0, net_status="Poor", net_pred="Deteriorating",
            screen_delay_ms=200.0, loss_pct=6.0, conn_state=C.STATE_UNSTABLE,
            mode="auto", now=t2
        )
        self.assertEqual(res["profile"], C.PROFILE_RECOVERY)
        self.assertLessEqual(res["level"], 1)
        self.assertEqual(res["change_threshold"], 14)

        # 4. Moderate load (CPU 70%, RTT 85ms) -> Balanced profile after recovery cycles
        t3 = t2 + 3.0
        for step in range(3):
            res = engine.evaluate(
                cpu_pct=70.0, mem_pct=60.0, mem_avail_mb=2048.0,
                rtt_ms=85.0, net_status="Fair", net_pred="Stable",
                screen_delay_ms=45.0, loss_pct=0.0, conn_state=C.STATE_CONNECTED,
                mode="auto", now=t3 + step * 3.0
            )
        self.assertEqual(res["profile"], C.PROFILE_BALANCED)
        self.assertIn(res["level"], (2, 3))

        # 5. Static screen frame-rate backoff
        for _ in range(12):
            engine.record_frame_activity(changed_tiles=0, saved_bytes=4096)
        res_idle = engine.evaluate(
            cpu_pct=25.0, mem_pct=45.0, mem_avail_mb=4096.0,
            rtt_ms=15.0, net_status="Excellent", net_pred="Stable",
            screen_delay_ms=15.0, loss_pct=0.0, conn_state=C.STATE_CONNECTED,
            mode="auto", now=t3 + 15.0
        )
        self.assertLess(res_idle["effective_fps"], res_idle["fps"])
        self.assertGreater(engine.bandwidth_saved_bytes, 0)


# ===========================================================================
# PHASE 7D: Mouse Movement Coalescing & Input Queue Management Tests
# ===========================================================================

class TestMouseCoalescingAndInputQueues(unittest.TestCase):
    """Tests rapid mouse coalescing, click position accuracy, drag-and-drop
    and drawing curve waypoint preservation, overflow safety, and reconnect reconciliation.
    """

    def test_rapid_idle_mouse_coalescing_preserves_exact_final_position(self):
        q = C.InputPriorityQueue(maxsize=200)
        for i in range(1, 101):
            q.put_input({"t": "mm", "x": i / 100.0, "y": (100 - i) / 100.0, "id": i})

        stats = q.get_stats()
        self.assertEqual(stats["mouse_moves_generated"], 100)
        self.assertEqual(stats["mouse_moves_coalesced"], 99)
        self.assertEqual(stats["coalescing_reduction_pct"], 99.0)

        mtype, payload = q.get(timeout=0.1)
        self.assertEqual(mtype, C.INPUT)
        ev = json.loads(payload)
        self.assertEqual(ev["t"], "mm")
        self.assertAlmostEqual(ev["x"], 1.0)
        self.assertAlmostEqual(ev["y"], 0.0)

    def test_click_order_and_cursor_position_synchronization(self):
        """A pre-click pending move must never execute after a click with an old coordinate."""
        q = C.InputPriorityQueue(maxsize=200)
        # User moves to (0.2, 0.2), then immediately clicks at (0.8, 0.8) and releases at (0.8, 0.8)
        q.put_input({"t": "mm", "x": 0.2, "y": 0.2, "id": 1})
        q.put_input({"t": "md", "x": 0.8, "y": 0.8, "b": 1, "id": 2})
        q.put_input({"t": "mu", "x": 0.8, "y": 0.8, "b": 1, "id": 3})

        events = []
        while q.qsize > 0:
            _, p = q.get(timeout=0.1)
            events.append(json.loads(p))

        # High priority md and mu come out in strict order, and the trailing mm has synchronized coordinates
        self.assertEqual(events[0]["t"], "md")
        self.assertEqual((events[0]["x"], events[0]["y"]), (0.8, 0.8))
        self.assertEqual(events[1]["t"], "mu")
        self.assertEqual((events[1]["x"], events[1]["y"]), (0.8, 0.8))
        for ev in events:
            self.assertEqual((ev["x"], ev["y"]), (0.8, 0.8))

    def test_drag_and_drawing_preserves_waypoints_and_md_mm_mu_ordering(self):
        """During drag/drawing (button held), moves must stay strictly between md and mu,
        coalescing tiny micro-jitter while preserving significant curve waypoints.
        """
        q = C.InputPriorityQueue(maxsize=200, drag_waypoint_threshold=0.02)

        # Press button 1 at (0.10, 0.10)
        q.put_input({"t": "md", "x": 0.10, "y": 0.10, "b": 1, "id": 1})
        # First drag point (0.15, 0.15)
        q.put_input({"t": "mm", "x": 0.15, "y": 0.15, "drag": True, "id": 2})
        # Tiny micro-jitter (0.155, 0.155) -> distance ~0.007 < 0.02 -> coalesced into previous drag point!
        q.put_input({"t": "mm", "x": 0.155, "y": 0.155, "drag": True, "id": 3})
        # Major drawing waypoint (0.50, 0.50) -> distance > 0.02 -> preserved as separate waypoint!
        q.put_input({"t": "mm", "x": 0.50, "y": 0.50, "drag": True, "id": 4})
        # Final drag point before release (0.80, 0.80)
        q.put_input({"t": "mm", "x": 0.80, "y": 0.80, "drag": True, "id": 5})
        # Release button 1 at (0.80, 0.80)
        q.put_input({"t": "mu", "x": 0.80, "y": 0.80, "b": 1, "id": 6})

        dequeued = []
        while q.qsize > 0:
            _, p = q.get(timeout=0.1)
            dequeued.append(json.loads(p))

        types = [e["t"] for e in dequeued]
        # Must begin with md, have drag waypoints in the middle, and end with mu!
        self.assertEqual(types[0], "md")
        self.assertEqual(types[-1], "mu")
        self.assertEqual(types, ["md", "mm", "mm", "mm", "mu"])
        # Verify the micro-jitter was coalesced into (0.155, 0.155) and waypoints (0.5, 0.5), (0.8, 0.8) were kept
        mm_coords = [(e["x"], e["y"]) for e in dequeued if e["t"] == "mm"]
        self.assertEqual(mm_coords, [(0.155, 0.155), (0.50, 0.50), (0.80, 0.80)])
        self.assertEqual(q.mouse_moves_coalesced, 1)

    def test_queue_overflow_never_drops_key_or_button_releases(self):
        q = C.InputPriorityQueue(maxsize=10)
        for i in range(25):
            q.put_input({"t": "kd", "k": f"k{i}", "c": "a", "id": i * 2 + 1})
            q.put_input({"t": "ku", "k": f"k{i}", "c": "a", "id": i * 2 + 2})

        dequeued = []
        while q.qsize > 0:
            _, p = q.get(timeout=0.1)
            dequeued.append(json.loads(p))

        releases = [e for e in dequeued if e["t"] == "ku"]
        # Even though maxsize=10 and 50 events (25 kd + 25 ku) were pushed,
        # older presses (kd) were evicted first and ALL 25 releases (ku) were preserved!
        self.assertEqual(len(releases), 25)
        self.assertGreater(q.queue_overflow_incidents, 0)

    def test_reconcile_on_reconnect_drains_stale_and_emits_clean_releases(self):
        q = C.InputPriorityQueue(maxsize=100)
        q.put_input({"t": "md", "x": 0.3, "y": 0.3, "b": 1, "id": 1, "epoch": 1})
        q.put_input({"t": "kd", "k": "Shift_L", "c": "", "id": 2, "epoch": 1})
        q.put_input({"t": "mm", "x": 0.4, "y": 0.4, "id": 3, "epoch": 1})

        releases = q.reconcile_for_reconnect(new_epoch=2)
        self.assertEqual(q.qsize, 0)
        rel_types = {(r["t"], r.get("b"), r.get("k")) for r in releases}
        self.assertIn(("mu", 1, None), rel_types)
        self.assertIn(("ku", None, "Shift_L"), rel_types)
        for r in releases:
            self.assertEqual(r["epoch"], 2)


# ===========================================================================
# PHASE 7E: End-to-End Live Loopback Stress & Integration Tests
# ===========================================================================

class TestEndToEndReliabilityIntegration(unittest.TestCase):
    """End-to-end live socket tests combining packet loss recovery,
    resource adaptation, drag/click/keyboard ordering, and reconnection.
    """

    def test_live_loopback_packet_recovery_and_corruption(self):
        """Run a live host-client session with simulated TILE_UPDATE corruption and loss."""
        port = get_free_port()
        host_ui = queue.Queue()
        client_ui = queue.Queue()

        server = H.HostServer(host_ui)
        server.require_approval = False
        server.mode = C.MODE_FULL
        server.inject_os_input = False
        server.sim_corrupt_rate = 0.15  # 15% corrupted region packets
        server.start(port, "rec_pw")

        client = CL.RemoteClient(client_ui)
        try:
            client.connect("127.0.0.1", port, "rec_pw")
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if client.alive and client.frames_rx >= 2:
                    break
                time.sleep(0.05)

            self.assertTrue(client.alive)
            # Trigger several keyframe requests so multiple regions traverse the lossy/corrupt link
            for _ in range(4):
                client.request_keyframe()
                time.sleep(0.25)

            server.sim_corrupt_rate = 0.0
            time.sleep(0.4)

            rec_stats = client.screen_buf.get_recovery_stats()
            self.assertGreater(client.frames_rx, 2)
            # Verify the client screen buffer has a valid, non-empty reconstructed desktop image
            snap = client.take_frame()
            self.assertIsNotNone(snap)
            self.assertGreater(snap.width, 0)
            self.assertGreater(snap.height, 0)
            # If corruption occurred on random packets, verify recovery handled it cleanly
            if rec_stats["corrupted_detected"] > 0:
                self.assertGreaterEqual(rec_stats["recovered_updates"], 1)
        finally:
            client.disconnect()
            server.stop()

    def test_live_loopback_drag_and_concurrent_input(self):
        """Verify drag operations, clicks, and keyboard input execute in order without duplication."""
        port = get_free_port()
        host_ui = queue.Queue()
        client_ui = queue.Queue()

        server = H.HostServer(host_ui)
        server.require_approval = False
        server.mode = C.MODE_FULL
        server.inject_os_input = False
        server.start(port, "drag_pw")

        client = CL.RemoteClient(client_ui)
        try:
            client.connect("127.0.0.1", port, "drag_pw")
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if client.alive and client.session_mgr.session_id:
                    break
                time.sleep(0.05)

            # Send 50 rapid idle mouse moves (coalesced) followed by a drag operation and key press
            for i in range(50):
                client.send_input({"t": "mm", "x": i / 100.0, "y": 0.2})
            client.send_input({"t": "md", "x": 0.2, "y": 0.2, "b": 1})
            client.send_input({"t": "mm", "x": 0.4, "y": 0.4, "b": 1, "drag": True})
            client.send_input({"t": "mm", "x": 0.6, "y": 0.6, "b": 1, "drag": True})
            client.send_input({"t": "mu", "x": 0.6, "y": 0.6, "b": 1})
            client.send_input({"t": "kd", "k": "a", "c": "a"})
            client.send_input({"t": "ku", "k": "a", "c": "a"})

            # Wait for host to process all inputs and send INPUT_ACKs
            ack_deadline = time.time() + 3.0
            while time.time() < ack_deadline:
                if client.input_tracker.total_acked >= 6:
                    break
                time.sleep(0.05)

            self.assertGreaterEqual(client.input_tracker.total_acked, 6)
            self.assertIsNotNone(client.input_tracker.input_ack_ms)
            self.assertGreater(client.in_q.mouse_moves_coalesced, 0)
            self.assertEqual(server.sess.continuity.duplicate_inputs_prevented, 0)
            # Ensure no buttons or keys remain stuck on host
            self.assertEqual(len(server.sess.buttons), 0)
            self.assertEqual(len(server.sess.keys), 0)
        finally:
            client.disconnect()
            server.stop()


if __name__ == "__main__":
    unittest.main()
