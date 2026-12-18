# v5 Architecture & Implementation Documentation: Advanced Reliability, Intelligent Recovery, Resource Optimization & Input Queue Management

## 1. Existing Architecture Audit (Phase 1)

- **Client-Server & Transport Architecture**: Length-prefixed TCP framing (`>BI`: 1-byte message type + 4-byte big-endian payload length) handled by `Connection` in `common.py` over a thread-safe send lock.
- **Screen Capture & Region Encoding Pipeline**: `host.py` captures the screen via `mss` and converts BGRA frames to RGB `numpy` arrays. `RegionTransmitter` in `region_coder.py` partitions the frame via `TileGrid` (128×128 tiles), detects modified tiles via `ChangeDetector` (SHA-1 fast check + per-channel mean absolute pixel difference), assigns per-tile JPEG quality via `QualityAllocator`, merges adjacent changed tiles via `TileMerger` into rectangular `TileSpan`s, and encodes `TILE_UPDATE` packets via `RegionEncoder`.
- **Client Reconstruction**: `ScreenBuffer` in `region_coder.py` maintains the persistent reconstructed `PIL.Image` on the client and pastes incoming `TILE_UPDATE` spans at `(x, y)`.
- **Network Adaptation & Input Pipeline**: `NetworkMonitor` in `common.py` tracks heartbeat RTT, RFC 3550 jitter, sliding-window bandwidth, and trend prediction (`Stable`, `Deteriorating`, `Recovering`). `InputPriorityQueue` and `ClientInputTracker` prioritize keyboard/click events (`_high_q`) ahead of scroll (`_med_q`) and coalesced normal mouse moves (`_pending_move`).

---

## 2. Four New Integrated Mechanisms

### Feature 1: Intelligent Packet Recovery Mechanism (`region_coder.py`, `host.py`, `client.py`)
- **Frame & Region Identification**: Every `TILE_UPDATE` header now includes a monotonically increasing `region_seq`, `frame_id`, `session_id`, `epoch`, `tile_ids`, per-tile revision map `tile_revs`, `prev_seqs` (recent sequences for constituent tiles), `crc32` checksum of the compressed JPEG payload, and timestamp `ts`.
- **Corruption & Missing-Region Detection**:
  - `RegionDecoder.decode()` validates the `crc32` checksum and image dimensions. If payload corruption occurs, `RegionDecoder.peek_header()` extracts the JSON header so `ScreenBuffer` can immediately schedule selective recovery for the exact affected `tile_ids` and `region_seq`.
  - `ScreenBuffer.apply_tile_update()` tracks `last_region_seq` and `_received_seqs` to detect sequence gaps, duplicate packets (`duplicate_updates_detected`), and out-of-order older revisions (`outdated_updates_discarded`).
  - If a newer tile revision arrives before a missing older sequence for that same tile is retransmitted (tracked via `prev_seqs` and `_tile_revs`), the missing entry is automatically resolved without redundant retransmission.
  - Partial out-of-order merged spans only paste constituent sub-tiles whose revision is `>=` the client's current `_tile_revs[tid]`.
- **Selective Recovery Scheduler**:
  - `PacketRecoveryScheduler` (`region_coder.py`) processes `RECOVERY_REQ` (23) and `REGION_ACK` (22) messages, prioritizes missing tiles by visual activity, revision gap, and retry count, caps recovery bandwidth per frame cycle so interactive input and new updates are never blocked, and escalates to a full keyframe if `> 65%` of tiles are missing or retries exceed `max_attempts = 3`.

### Feature 2: Fault-Tolerant Remote Session Continuity (`common.py`, `host.py`, `client.py`)
- **Connection States**: Explicitly transitions across `Connected`, `Unstable`, `Reconnecting`, `Synchronizing`, and `Disconnected`.
- **Session Identity & Secure Resume Tokens**:
  - On initial authentication, the host sends `SESSION_INIT` (24) containing `session_id`, `resume_token`, and `epoch = 1`.
  - On temporary socket drops, the host preserves the active `Session` state for `reconnect_grace_s = 30.0s` while releasing held OS keys/buttons via `_release_all()`.
  - `RemoteClient._attempt_reconnect_loop()` automatically reconnects using exponential backoff (`0.25 * 1.8^attempt`, capped at `4.0s`) and sends `SESSION_RESUME` (25) with an HMAC-SHA256 challenge digest (`create_resume_token_digest(nonce)`).
  - Upon validation, the host advances `epoch`, sends `SESSION_RESUMED` (26), forces a synchronization keyframe, and sends `SESSION_SYNC_DONE` (27) when synchronization completes.
- **Input Operation Epoch & Deduplication Safety**:
  - Every input operation carries `id`, `epoch`, and `client_ts`.
  - `SessionContinuityManager.check_and_record_input()` rejects delayed packets from older epochs (`epoch < current_epoch`), prevents duplicate input execution via a bounded 1,000-ID execution history, and discards stale non-release events while never dropping key/button release events (`ku`, `mu`).
  - `InputPriorityQueue.reconcile_on_reconnect()` drains stale unexecuted queued movements/presses on reconnect and emits clean release events for any logically held keys or mouse buttons.

### Feature 3: Resource-Aware Remote Desktop Optimization (`common.py`, `host.py`, `client.py`)
- **Host & Network Resource Monitoring**: `ResourceMonitor` uses `psutil` (with throttled sampling) to monitor host CPU utilization (`cpu_percent`), memory usage (`mem_percent`), and available RAM (`mem_avail_mb`), combined with `NetworkMonitor` RTT, jitter, bandwidth, screen delay, and packet recovery loss rate.
- **Operational Profiles**: `ResourceOptimizationEngine` dynamically selects and enforces four profiles with hysteresis:
  - `High Performance` (Levels 4–5: up to 25 FPS, 0.90–1.00x scale, 75–85 JPEG quality, tile threshold 8)
  - `Balanced` (Levels 2–3: 12–15 FPS, 0.60–0.75x scale, 50–60 JPEG quality, tile threshold 10)
  - `Resource Saving` (Levels 1–2: 10–12 FPS, 0.50–0.60x scale, 40–50 JPEG quality, tile threshold 12, triggered when CPU >= 82% or RAM >= 90% / < 350 MB free)
  - `Recovery Mode` (Levels 0–1: 8–10 FPS, 0.40–0.50x scale, 30–40 JPEG quality, tile threshold 14, triggered during unstable/reconnecting states, loss >= 3%, or RTT >= 220 ms)
- **Static Screen Backoff**: Automatically reduces capture rate when `unchanged_streak >= 10` consecutive static frames are observed.

### Feature 4: Reliable Mouse Movement Coalescing & Input Queue Management (`common.py`, `client.py`)
- **Context-Aware Coalescing**:
  - Idle mouse movements (`mm` with no buttons pressed) coalesce into `_pending_move`, preserving the exact final cursor coordinate while achieving >95% reduction in movement packets during bursts.
  - Active drag/drawing movements (`_buttons_down` non-empty or `drag=True`) are queued in `_high_q` strictly ordered between `md` and `mu`. Consecutive micro-movements smaller than `drag_waypoint_threshold` coalesce in-place while larger curve waypoints are preserved.
  - Button press/release (`md`/`mu`) synchronizes/clears pre-click pending move coordinates so an older move never pulls the cursor away from a click target.
- **Bounded Queue & Overflow Protection**: `_evict_one_high_unlocked()` ensures that even under extreme queue overflow (`> maxsize`), `ku` and `mu` release events are **never** evicted.
- **Separation of Urgent vs. Background Control Commands**: `RECOVERY_REQ`, `REGION_ACK`, and `INPUT_STATS` use a separate `_bg_cmd_q` or urgent channel so telemetry and recovery never delay interactive keyboard/mouse input.
