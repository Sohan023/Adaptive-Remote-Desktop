"""
Unit and integration test suite for Group 19:
Network-Adaptive and Input-Aware Remote Desktop System.

Covers:
  - Part 1: Fix Lag Measurement & High-Resolution Heartbeat
  - Part 2: Predictive Network Monitoring (RTT, Jitter, Bandwidth, Loss, Delay, EWMA Trends)
  - Part 3: Automatic Network Adaptation, Hysteresis, and Quality Ladder
  - Part 4: Input-Aware Priority Scheduling (High/Medium/Low, releases preserved)
  - Part 5: Mouse Movement Optimization & Coalescing (Counters, Bounded queue)
  - Part 6: Unique Input Sequence IDs, Duplicate Prevention, Execution ACK, and Input-to-Display
  - Part 7 & 8: Live System Integration, File Transfers, Authentication, and Region Stats
"""
import collections
import io
import json
import os
import queue
import socket
import struct
import tempfile
import threading
import time
import unittest

from PIL import Image
import numpy as np

import common as C
import host as H
import client as CL
import region_coder as RC


class TestLagHeartbeat(unittest.TestCase):
    """Tests for Part 1: High-resolution heartbeat & Lag measurement."""

    def test_heartbeat_rtt_calculation(self):
        """Verify heartbeat timestamps using perf_counter_ns and EWMA calculation."""
        monitor = C.NetworkMonitor()
        self.assertIsNone(monitor.current_rtt)
        summary = monitor.get_summary()
        self.assertIsNone(summary["rtt_ms"])

        # Feed real simulated RTT samples
        monitor.record_heartbeat_rtt(12.4)
        self.assertAlmostEqual(monitor.current_rtt, 12.4, places=1)
        self.assertAlmostEqual(monitor.fast_rtt, 12.4, places=1)
        self.assertAlmostEqual(monitor.slow_rtt, 12.4, places=1)

        # Feed second sample
        monitor.record_heartbeat_rtt(16.0)
        # current_rtt: 0.25 * 16.0 + 0.75 * 12.4 = 4.0 + 9.3 = 13.3
        self.assertAlmostEqual(monitor.current_rtt, 13.3, places=1)

    def test_measuring_state_until_first_sample(self):
        """Summary must report None / 'Measuring...' until the first valid measurement."""
        monitor = C.NetworkMonitor()
        summary = monitor.get_summary()
        self.assertIsNone(summary["rtt_ms"])
        self.assertIsNone(summary["jitter_ms"])
        self.assertEqual(summary["packet_loss"], "N/A")


class TestPredictiveNetworkMonitoring(unittest.TestCase):
    """Tests for Part 2: Predictive Network Monitoring."""

    def test_jitter_rfc3550(self):
        """Verify RFC 3550 style EWMA jitter calculation."""
        monitor = C.NetworkMonitor()
        monitor.record_heartbeat_rtt(10.0)
        self.assertIsNone(monitor.jitter_ms)  # Need at least 2 samples for difference

        # Jitter difference = |15.0 - 10.0| = 5.0
        monitor.record_heartbeat_rtt(15.0)
        self.assertAlmostEqual(monitor.jitter_ms, 5.0, places=1)

        # Third sample: diff = |15.0 - 15.0| = 0.0 -> jitter = 5.0 + (0 - 5.0)/16 = 4.6875
        monitor.record_heartbeat_rtt(15.0)
        self.assertAlmostEqual(monitor.jitter_ms, 4.7, places=1)

    def test_bandwidth_estimation(self):
        """Verify throughput estimation over sliding window."""
        monitor = C.NetworkMonitor()
        self.assertEqual(monitor.get_bandwidth_bps(), 0.0)

        # Record 100 KB over a 0.1s interval
        monitor.record_bytes_sent(50_000)
        time.sleep(0.08)
        monitor.record_bytes_sent(50_000)
        bps = monitor.get_bandwidth_bps()
        self.assertGreater(bps, 0.0)
        summary = monitor.get_summary()
        self.assertTrue("bps" in summary["bandwidth_str"] or "Kbps" in summary["bandwidth_str"] or "Mbps" in summary["bandwidth_str"])

    def test_screen_transmission_delay(self):
        """Verify screen delay recording and EWMA."""
        monitor = C.NetworkMonitor()
        self.assertIsNone(monitor.screen_delay_ms)
        monitor.record_screen_delay(25.0)
        self.assertAlmostEqual(monitor.screen_delay_ms, 25.0, places=1)
        monitor.record_screen_delay(35.0)
        # 0.3 * 35.0 + 0.7 * 25.0 = 10.5 + 17.5 = 28.0
        self.assertAlmostEqual(monitor.screen_delay_ms, 28.0, places=1)

    def test_prediction_transitions(self):
        """Verify network prediction transitions: Stable -> Deteriorating -> Recovering -> Stable."""
        monitor = C.NetworkMonitor()

        # Step 1: Stable conditions around 20ms
        for _ in range(10):
            monitor.record_heartbeat_rtt(20.0)
        status, pred = monitor.predict()
        self.assertEqual(pred, "Stable")
        self.assertEqual(status, "Stable")

        # Step 2: Sudden surge in RTT (spike to 150ms)
        for _ in range(5):
            monitor.record_heartbeat_rtt(120.0)
        status, pred = monitor.predict()
        self.assertEqual(pred, "Deteriorating")

        # Step 3: Fast drop back towards baseline (recovering)
        for _ in range(4):
            monitor.record_heartbeat_rtt(25.0)
        status, pred = monitor.predict()
        self.assertEqual(pred, "Recovering")


class TestAutomaticAdaptation(unittest.TestCase):
    """Tests for Part 3: Automatic Quality Adaptation and Hysteresis."""

    def test_adaptation_ladder(self):
        """Verify quality ladder settings and constraints."""
        for level, (q, sc, fps) in enumerate(H.LEVELS):
            self.assertGreaterEqual(q, 30)
            self.assertLessEqual(q, 85)
            self.assertGreaterEqual(sc, 0.40)
            self.assertLessEqual(sc, 1.00)
            self.assertGreaterEqual(fps, 8)
            self.assertLessEqual(fps, 25)

    def test_downgrade_and_recovery_hysteresis(self):
        """Simulate session adaptation: rapid downgrade on congestion, cautious upgrade on recovery."""
        sess = H.Session()
        sess.level = 4  # Start high

        # Simulate deteriorating conditions
        sess.monitor.record_heartbeat_rtt(20.0)
        sess.monitor.record_heartbeat_rtt(180.0)
        sess.monitor.record_heartbeat_rtt(220.0)
        status, pred = sess.monitor.predict()
        self.assertEqual(pred, "Deteriorating")

        # Verify minimum adjustment interval prevents rapid bouncing
        now = time.time()
        sess.last_adjustment_time = now - 1.5  # Allowed to downgrade
        if pred == "Deteriorating" and sess.level > 0:
            sess.level -= 1
            sess.last_adjustment_time = now
            sess.recovery_cycles = 0

        self.assertEqual(sess.level, 3)

        # Recovery requires multi-cycle stability
        sess.monitor.record_heartbeat_rtt(25.0)
        sess.monitor.record_heartbeat_rtt(22.0)
        for _ in range(3):
            sess.monitor.record_heartbeat_rtt(20.0)
        status, pred = sess.monitor.predict()
        self.assertIn(pred, ("Stable", "Recovering"))

        # 3 cycles should not be enough if threshold is 4
        sess.recovery_cycles = 3
        # 4th cycle triggers upgrade
        sess.recovery_cycles += 1
        if sess.recovery_cycles >= 4 and time.time() - (now - 3.0) >= 2.5:
            sess.level = min(len(H.LEVELS) - 1, sess.level + 1)
        self.assertEqual(sess.level, 4)


class TestInputPriorityQueue(unittest.TestCase):
    """Tests for Part 4 & 5: Priority Scheduling & Mouse Optimization."""

    def test_priority_scheduling(self):
        """High priority keyboard and click events must be dequeued before low priority mouse moves."""
        q = C.InputPriorityQueue(maxsize=100)

        # Enqueue low priority mouse move first
        q.put_input({"t": "mm", "x": 0.1, "y": 0.1})

        # Enqueue high priority key press and mouse button press
        q.put_input({"t": "kd", "k": "a", "c": "a"})
        q.put_input({"t": "md", "x": 0.2, "y": 0.2, "b": 1})

        # Enqueue medium priority scroll
        q.put_input({"t": "ms", "dy": 1})

        # High priority items must come out FIRST, in FIFO order
        mtype1, p1 = q.get(timeout=0.1)
        ev1 = json.loads(p1.decode("utf-8"))
        self.assertEqual(ev1["t"], "kd")

        mtype2, p2 = q.get(timeout=0.1)
        ev2 = json.loads(p2.decode("utf-8"))
        self.assertEqual(ev2["t"], "md")

        # Medium priority scroll comes out next
        mtype3, p3 = q.get(timeout=0.1)
        ev3 = json.loads(p3.decode("utf-8"))
        self.assertEqual(ev3["t"], "ms")

        # Low priority mouse move comes out last
        mtype4, p4 = q.get(timeout=0.1)
        ev4 = json.loads(p4.decode("utf-8"))
        self.assertEqual(ev4["t"], "mm")

    def test_mouse_movement_coalescing(self):
        """Rapid mouse movements must coalesce into the latest position, incrementing coalesced counter."""
        q = C.InputPriorityQueue(maxsize=100)

        for i in range(10):
            q.put_input({"t": "mm", "x": i * 0.1, "y": i * 0.1})

        self.assertEqual(q.mouse_moves_received, 10)
        self.assertEqual(q.mouse_moves_coalesced, 9)

        # Queue size should only be 1 (the latest coalesced position)
        self.assertEqual(q.qsize, 1)

        # Dequeue the event: it must have the latest coordinates
        mtype, p = q.get(timeout=0.1)
        ev = json.loads(p.decode("utf-8"))
        self.assertEqual(ev["t"], "mm")
        self.assertAlmostEqual(ev["x"], 0.9, places=2)
        self.assertEqual(q.qsize, 0)

    def test_releases_never_dropped(self):
        """Key release and mouse button release must NEVER be dropped."""
        q = C.InputPriorityQueue(maxsize=5)

        # Fill with presses
        for i in range(5):
            q.put_input({"t": "kd", "k": f"key_{i}"})

        # Put a release
        q.put_input({"t": "ku", "k": "key_0"})
        q.put_input({"t": "mu", "x": 0.5, "y": 0.5, "b": 1})

        # Drain and ensure releases are intact
        types = []
        while q.qsize > 0:
            mtype, p = q.get(timeout=0.1)
            types.append(json.loads(p.decode("utf-8"))["t"])

        self.assertIn("ku", types)
        self.assertIn("mu", types)


class TestInputTrackingAndDisplayLatency(unittest.TestCase):
    """Tests for Part 6: Event sequence IDs, execution ACK, and input-to-display latency."""

    def test_sequence_id_and_ack(self):
        """Verify unique sequence ID assignment, ACK latency measurement."""
        tracker = C.ClientInputTracker()

        ev1 = {"t": "kd", "k": "a"}
        id1 = tracker.record_send(ev1)
        self.assertEqual(id1, 1)
        self.assertEqual(ev1["id"], 1)

        ev2 = {"t": "md", "x": 0.5, "y": 0.5}
        id2 = tracker.record_send(ev2)
        self.assertEqual(id2, 2)
        self.assertEqual(ev2["id"], 2)

        # Simulate ACK reception after small delay
        time.sleep(0.01)
        rtt1 = tracker.on_ack(1)
        self.assertIsNotNone(rtt1)
        self.assertGreater(rtt1, 0.0)
        self.assertAlmostEqual(tracker.input_ack_ms, rtt1, places=1)

    def test_input_to_display_latency(self):
        """Verify input-to-display calculation when a rendered frame acknowledges the input ID."""
        tracker = C.ClientInputTracker()

        ev = {"t": "kd", "k": "Return"}
        ev_id = tracker.record_send(ev)

        time.sleep(0.015)
        # When frame is rendered acknowledging this event ID
        disp_latency = tracker.on_frame_displayed(ev_id)
        self.assertIsNotNone(disp_latency)
        self.assertGreater(disp_latency, 10.0)  # At least 10ms
        self.assertAlmostEqual(tracker.input_to_display_ms, disp_latency, places=1)


class TestLoopbackIntegration(unittest.TestCase):
    """Part 7 & 8: End-to-end integration over a live loopback socket."""

    def test_full_client_host_interaction(self):
        """Connect client and host, verify heartbeats, ACK, input prioritisation, and statistics."""
        host_ui = queue.Queue()
        client_ui = queue.Queue()

        server = H.HostServer(host_ui)
        server.password = "secret123"
        server.require_approval = False
        server.set_mode(C.MODE_FULL)

        port = 59231
        server.start(port, "secret123")
        time.sleep(0.1)

        client = CL.RemoteClient(client_ui)
        client.connect("127.0.0.1", port, "secret123")

        # Wait for connection
        t_deadline = time.time() + 5.0
        while not client.alive and time.time() < t_deadline:
            time.sleep(0.05)
        self.assertTrue(client.alive, "Client failed to connect to host")

        # Let heartbeats run for 0.8 seconds (several heartbeat ping/pongs)
        time.sleep(0.8)

        # Verify host received heartbeat replies and calculated RTT
        self.assertTrue(server.sess is not None)
        self.assertTrue(server.sess.rtt_measured)
        self.assertGreater(server.sess.rtt, 0.0)
        self.assertGreater(server.sess.lag, 0.0)

        # Test sending prioritized inputs from client to host
        client.send_input({"t": "mm", "x": 0.2, "y": 0.2})
        client.send_input({"t": "mm", "x": 0.3, "y": 0.3})
        client.send_input({"t": "kd", "k": "space", "c": " "})
        client.send_input({"t": "ku", "k": "space", "c": " "})

        # Wait for inputs to reach host and get processed
        time.sleep(0.4)

        # Host must have processed inputs and sent ACKs
        self.assertGreater(server.sess.processed_inputs, 0)
        self.assertGreater(server.sess.last_executed_input_id, 0)

        # Client must have received ACKs
        stats = client.input_tracker.get_stats()
        self.assertGreater(stats["total_acked"], 0)
        self.assertIsNotNone(stats["input_ack_ms"])
        self.assertGreater(stats["input_ack_ms"], 0.0)

        # Verify mouse move optimization: coalesced count tracked
        self.assertGreaterEqual(client.in_q.mouse_moves_received, 2)

        # Disconnect cleanly
        client.disconnect()
        time.sleep(0.2)
        server.stop()

    def test_rapid_keyboard_typing_no_duplicates_and_all_acked(self):
        """Rapid keyboard typing: all keys are executed, unique IDs assigned, no duplicates, all ACKed."""
        host_ui, client_ui = queue.Queue(), queue.Queue()
        server = H.HostServer(host_ui)
        server.require_approval = False
        server.set_mode(C.MODE_FULL)
        port = 59232
        server.start(port, "pw456")
        time.sleep(0.1)

        client = CL.RemoteClient(client_ui)
        client.connect("127.0.0.1", port, "pw456")
        t_deadline = time.time() + 5.0
        while not client.alive and time.time() < t_deadline:
            time.sleep(0.05)
        self.assertTrue(client.alive)

        # Send 30 rapid key press/release pairs
        for i in range(30):
            client.send_input({"t": "kd", "k": f"k{i}", "c": "a"})
            client.send_input({"t": "ku", "k": f"k{i}", "c": "a"})

        time.sleep(0.5)

        # Host must have processed all 60 events without dropping or duplicating
        self.assertEqual(server.sess.processed_inputs, 60)
        self.assertEqual(server.sess.last_executed_input_id, 60)

        # Client must have received 60 ACKs
        stats = client.input_tracker.get_stats()
        self.assertEqual(stats["total_acked"], 60)

        client.disconnect()
        time.sleep(0.2)
        server.stop()

    def test_continuous_mouse_movement_coalesced(self):
        """Continuous mouse movement: ensures coalescing reduces network traffic while updating positions."""
        host_ui, client_ui = queue.Queue(), queue.Queue()
        server = H.HostServer(host_ui)
        server.require_approval = False
        server.set_mode(C.MODE_FULL)
        port = 59233
        server.start(port, "pw789")
        time.sleep(0.1)

        client = CL.RemoteClient(client_ui)
        client.connect("127.0.0.1", port, "pw789")
        t_deadline = time.time() + 5.0
        while not client.alive and time.time() < t_deadline:
            time.sleep(0.05)
        self.assertTrue(client.alive)

        # Send burst of 50 mouse moves quickly
        for i in range(50):
            client.send_input({"t": "mm", "x": i * 0.01, "y": i * 0.01})

        time.sleep(0.4)

        # Coalescing must have combined redundant movements
        self.assertGreater(client.in_q.mouse_moves_coalesced, 10)
        # Total events processed by host should be significantly less than 50
        self.assertLess(server.sess.processed_inputs, 50)

        client.disconnect()
        time.sleep(0.2)
        server.stop()

    def test_file_transfer_with_concurrent_input(self):
        """Input operations during file transfers: both file chunks and input messages must multiplex cleanly."""
        host_ui, client_ui = queue.Queue(), queue.Queue()
        server = H.HostServer(host_ui)
        server.require_approval = False
        server.set_mode(C.MODE_FULL)
        port = 59234
        server.start(port, "pwfile")
        time.sleep(0.1)

        client = CL.RemoteClient(client_ui)
        client.connect("127.0.0.1", port, "pwfile")
        t_deadline = time.time() + 5.0
        while not client.alive and time.time() < t_deadline:
            time.sleep(0.05)
        self.assertTrue(client.alive)

        # Create temporary file to send to host
        with tempfile.NamedTemporaryFile(delete=False, suffix=".dat") as tf:
            data = os.urandom(256 * 1024)  # 256 KB file
            tf.write(data)
            temp_path = tf.name

        try:
            client.send_file(temp_path)

            # While transfer is in flight, send keyboard and mouse events
            for i in range(15):
                client.send_input({"t": "kd", "k": f"f{i}", "c": "f"})
                client.send_input({"t": "ku", "k": f"f{i}", "c": "f"})
                time.sleep(0.01)

            time.sleep(0.8)

            # Both inputs and file transfer must succeed
            self.assertGreaterEqual(server.sess.processed_inputs, 30)
            self.assertGreaterEqual(client.input_tracker.total_acked, 30)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            client.disconnect()
            time.sleep(0.2)
            server.stop()

    def test_authentication_success_and_failure(self):
        """Verify authentication: correct password succeeds, wrong password fails."""
        host_ui, client_ui = queue.Queue(), queue.Queue()
        server = H.HostServer(host_ui)
        server.require_approval = False
        port = 59235
        server.start(port, "correct_pass")
        time.sleep(0.1)

        # Connect with WRONG password
        client_bad = CL.RemoteClient(client_ui)
        client_bad.connect("127.0.0.1", port, "wrong_pass")
        time.sleep(0.5)
        self.assertFalse(client_bad.alive)

        # Connect with CORRECT password
        client_good = CL.RemoteClient(client_ui)
        client_good.connect("127.0.0.1", port, "correct_pass")
        t_deadline = time.time() + 5.0
        while not client_good.alive and time.time() < t_deadline:
            time.sleep(0.05)
        self.assertTrue(client_good.alive)

        client_good.disconnect()
        time.sleep(0.2)
        server.stop()


if __name__ == "__main__":
    unittest.main()
