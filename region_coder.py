"""
region_coder.py  -  Intelligent Region-Based Screen Transmission (Implementation 1)

Provides:
  * TileGrid        - partitions screen into tiles; computes tile coordinates
  * ChangeDetector  - tracks per-tile state known to the receiver; detects changed tiles
  * QualityAllocator- assigns JPEG quality based on tile activity
  * TileMerger      - merges adjacent changed tiles into rectangular spans
  * RegionEncoder   - encodes a list of tile-spans into wire payloads
  * RegionDecoder   - decodes wire payloads (used on client side)
  * RegionTransmitter- host-side orchestration
  * ScreenBuffer    - client-side persistent screen buffer

Wire payload for TILE_UPDATE (single region):
    JSON header (variable length, 4-byte big-endian prefix) + JPEG bytes
    Header fields:
        frame_id   : int   - monotonically increasing frame counter
        tile_id    : str   - "<col>_<row>" of the top-left tile in a merged span
        x          : int   - left pixel coordinate on the host screen
        y          : int   - top  pixel coordinate on the host screen
        w          : int   - width  in pixels
        h          : int   - height in pixels
        fmt        : str   - always "jpeg" in this implementation
        quality    : int   - JPEG quality used for this region
        keyframe   : bool  - True when this region is part of a forced keyframe
"""

from __future__ import annotations

import collections
import hashlib
import io
import json
import math
import struct
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

# -- tuneable defaults (overridable via constructor kwargs) ------------------
DEFAULT_TILE      = 128          # pixels per tile side
VALID_TILE_SIZES  = (32, 64, 128, 256, 512)
CHANGE_THRESHOLD  = 8            # per-channel mean absolute difference to call a tile "changed"
PIXEL_RATIO_HIGH  = 0.10         # >=10 % changed pixels -> "high activity"
PIXEL_RATIO_MOD   = 0.02         # >= 2 %                -> "moderate activity"
KEYFRAME_INTERVAL = 300          # send a full keyframe every N captured frames
MAX_ACTIVITY_HIST = 30           # rolling window for tile activity frequency

# Quality ladder [high, moderate, low]
QUALITY_HIGH = 85
QUALITY_MOD  = 65
QUALITY_LOW  = 40


# ===========================================================================
# Data structures
# ===========================================================================

@dataclass
class Tile:
    """Metadata for one grid tile."""
    col: int
    row: int
    x:   int     # left pixel (screen coordinates)
    y:   int     # top  pixel
    w:   int     # actual width  (may be < tile_size at right/bottom edge)
    h:   int     # actual height

    @property
    def id(self) -> str:
        return f"{self.col}_{self.row}"

    @property
    def rect(self) -> Tuple[int, int, int, int]:
        """PIL-style box: (left, upper, right, lower)."""
        return (self.x, self.y, self.x + self.w, self.y + self.h)


@dataclass
class TileSpan:
    """A rectangular block of one or more merged tiles."""
    tiles:   List[Tile]          # constituent tiles (at least one)
    x:       int
    y:       int
    w:       int
    h:       int
    quality: int = QUALITY_HIGH

    @property
    def top_left_tile(self) -> Tile:
        return self.tiles[0]

    @property
    def rect(self) -> Tuple[int, int, int, int]:
        return (self.x, self.y, self.x + self.w, self.y + self.h)


# ===========================================================================
# TileGrid
# ===========================================================================

class TileGrid:
    """Partitions the screen into a rectangular grid of tiles.

    Tiles at the right/bottom edge are narrower/shorter if the screen
    dimensions are not exact multiples of tile_size.
    """

    def __init__(self, screen_w: int, screen_h: int, tile_size: int = DEFAULT_TILE):
        if tile_size not in VALID_TILE_SIZES:
            raise ValueError(f"tile_size must be one of {VALID_TILE_SIZES}")
        if screen_w <= 0 or screen_h <= 0:
            raise ValueError("Screen dimensions must be positive")
        self.screen_w  = screen_w
        self.screen_h  = screen_h
        self.tile_size = tile_size
        self.cols = math.ceil(screen_w / tile_size)
        self.rows = math.ceil(screen_h / tile_size)
        self._tiles: List[Tile] = self._build()

    def _build(self) -> List[Tile]:
        ts = self.tile_size
        tiles = []
        for row in range(self.rows):
            for col in range(self.cols):
                x = col * ts
                y = row * ts
                w = min(ts, self.screen_w - x)
                h = min(ts, self.screen_h - y)
                tiles.append(Tile(col=col, row=row, x=x, y=y, w=w, h=h))
        return tiles

    @property
    def tiles(self) -> List[Tile]:
        return self._tiles

    def tile_at(self, col: int, row: int) -> Optional[Tile]:
        if 0 <= col < self.cols and 0 <= row < self.rows:
            return self._tiles[row * self.cols + col]
        return None

    def __len__(self) -> int:
        return len(self._tiles)

    def __repr__(self) -> str:
        return (f"TileGrid({self.screen_w}x{self.screen_h}, "
                f"tile={self.tile_size}, {self.cols}x{self.rows}={len(self._tiles)} tiles)")


# ===========================================================================
# ChangeDetector
# ===========================================================================

class ChangeDetector:
    """Maintains the per-tile state known to the receiver.

    Reference state = last successfully transmitted content of each tile,
    NOT just the immediately previous capture.  This prevents the receiver
    from drifting out of sync if frames are skipped or dropped.
    """

    def __init__(self, grid: TileGrid, threshold: int = CHANGE_THRESHOLD):
        self.grid      = grid
        self.threshold = threshold          # mean per-channel pixel difference
        # Hash of last *transmitted* data for each tile (key = tile.id)
        self._ref_hash:  Dict[str, bytes] = {}
        # Raw numpy array of last *transmitted* tile (for pixel-ratio stats)
        self._ref_arr:   Dict[str, np.ndarray] = {}

    def detect(self, screenshot: np.ndarray) -> List[Tuple[Tile, float]]:
        """Return list of (tile, changed_pixel_ratio) for all modified tiles.

        `screenshot` must be an H x W x 3 uint8 numpy array (RGB).
        The changed_pixel_ratio is a float in [0, 1] representing the
        fraction of pixels that exceeded the threshold.
        """
        changed = []
        for tile in self.grid.tiles:
            region = screenshot[tile.y:tile.y + tile.h, tile.x:tile.x + tile.w]
            h = self._hash(region)
            prev_h = self._ref_hash.get(tile.id)
            if h == prev_h:
                continue                    # identical hash -> skip expensive comparison
            prev = self._ref_arr.get(tile.id)
            if prev is None:
                ratio = 1.0               # no reference -> treat as fully changed
            else:
                if prev.shape != region.shape:
                    ratio = 1.0
                else:
                    diff = np.abs(region.astype(np.int16) - prev.astype(np.int16))
                    mean_diff = diff.mean(axis=2)   # per-pixel mean across channels
                    changed_pixels = np.count_nonzero(mean_diff > self.threshold)
                    ratio = changed_pixels / max(mean_diff.size, 1)
                    if ratio == 0.0:
                        continue          # hash mismatch but no pixel above threshold
            changed.append((tile, ratio))
        return changed

    def commit(self, tile: Tile, region: np.ndarray):
        """Mark a tile as successfully transmitted with the given pixel data."""
        self._ref_hash[tile.id] = self._hash(region)
        self._ref_arr[tile.id]  = region.copy()

    def invalidate(self):
        """Clear all reference state (forces a full keyframe)."""
        self._ref_hash.clear()
        self._ref_arr.clear()

    @staticmethod
    def _hash(arr: np.ndarray) -> bytes:
        """Fast but collision-resistant hash using SHA-1 on raw bytes."""
        return hashlib.sha1(arr.tobytes(), usedforsecurity=False).digest()

    def extract_region(self, screenshot: np.ndarray, tile: Tile) -> np.ndarray:
        """Return the numpy sub-array for this tile (view, not a copy)."""
        return screenshot[tile.y:tile.y + tile.h, tile.x:tile.x + tile.w]


# ===========================================================================
# QualityAllocator
# ===========================================================================

class QualityAllocator:
    """Assigns a JPEG quality value to each changed tile.

    Activity is estimated from:
      1. changed_pixel_ratio for the current frame
      2. modification frequency over a rolling window of recent frames
    """

    def __init__(self,
                 high: int  = QUALITY_HIGH,
                 mod:  int  = QUALITY_MOD,
                 low:  int  = QUALITY_LOW,
                 hist: int  = MAX_ACTIVITY_HIST,
                 pixel_high: float = PIXEL_RATIO_HIGH,
                 pixel_mod:  float = PIXEL_RATIO_MOD,
                 global_cap: Optional[int] = None):
        self.q_high      = high
        self.q_mod       = mod
        self.q_low       = low
        self.hist_len    = hist
        self.pixel_high  = pixel_high
        self.pixel_mod   = pixel_mod
        self.global_cap  = global_cap            # from existing LEVELS quality if set
        # rolling history: tile_id -> list of booleans (True = was changed in that frame)
        self._history:   Dict[str, list] = {}

    def update(self, frame_tiles: List[str], all_tile_ids: List[str]):
        """Record which tiles changed in this frame (call once per captured frame)."""
        for tid in all_tile_ids:
            hist = self._history.setdefault(tid, [])
            hist.append(tid in frame_tiles)
            if len(hist) > self.hist_len:
                hist.pop(0)

    def allocate(self, tile: Tile, pixel_ratio: float) -> int:
        """Return JPEG quality for a single changed tile."""
        hist = self._history.get(tile.id, [])
        freq = sum(hist) / max(len(hist), 1)     # fraction of recent frames where tile changed

        if pixel_ratio >= self.pixel_high or freq >= 0.5:
            q = self.q_high
        elif pixel_ratio >= self.pixel_mod or freq >= 0.15:
            q = self.q_mod
        else:
            q = self.q_low

        if self.global_cap is not None:
            q = min(q, self.global_cap)
        return q

    def set_global_cap(self, cap: Optional[int]):
        self.global_cap = cap


# ===========================================================================
# TileMerger
# ===========================================================================

class TileMerger:
    """Merges adjacent changed tiles into rectangular TileSpans.

    Algorithm: scan changed tiles left-to-right, top-to-bottom.
    Consecutive tiles in the same row form a horizontal run.
    Runs that form a contiguous rectangle across consecutive rows are merged.
    """

    def merge(self,
              changed: List[Tuple[Tile, float]],
              grid:    TileGrid,
              quality_fn) -> List[TileSpan]:
        """
        Parameters
        ----------
        changed    : output of ChangeDetector.detect()
        grid       : the TileGrid the tiles belong to
        quality_fn : callable(tile, ratio) -> int

        Returns
        -------
        List[TileSpan] - one span per merged region
        """
        if not changed:
            return []

        # Build lookup: (col, row) -> (tile, ratio)
        lookup: Dict[Tuple[int,int], Tuple[Tile, float]] = {
            (t.col, t.row): (t, r) for t, r in changed
        }

        merged: List[TileSpan] = []
        visited: set = set()

        for tile, ratio in changed:
            key = (tile.col, tile.row)
            if key in visited:
                continue
            # Greedily extend right
            end_col = tile.col
            while (end_col + 1, tile.row) in lookup and (end_col + 1, tile.row) not in visited:
                end_col += 1
            col_span = list(range(tile.col, end_col + 1))

            # Try to extend down: each additional row must cover the same column span
            end_row = tile.row
            while True:
                next_row = end_row + 1
                if all((c, next_row) in lookup and (c, next_row) not in visited
                       for c in col_span):
                    end_row = next_row
                else:
                    break

            # Collect all tiles in the rectangle
            span_tiles = []
            q_vals = []
            for r in range(tile.row, end_row + 1):
                for c in col_span:
                    t2, r2 = lookup[(c, r)]
                    span_tiles.append(t2)
                    visited.add((c, r))
                    q_vals.append(quality_fn(t2, r2))

            # Bounding box in screen coordinates
            left  = min(t.x for t in span_tiles)
            top   = min(t.y for t in span_tiles)
            right = max(t.x + t.w for t in span_tiles)
            bot   = max(t.y + t.h for t in span_tiles)
            q     = max(q_vals)          # use highest quality in the span

            merged.append(TileSpan(
                tiles   = span_tiles,
                x=left, y=top,
                w=right - left,
                h=bot  - top,
                quality = q,
            ))

        return merged


# ===========================================================================
# RegionEncoder  (host-side)
# ===========================================================================

class RegionEncoder:
    """Encodes TileSpans into wire payloads for TILE_UPDATE messages."""

    def encode(self,
               span:       TileSpan,
               screenshot: np.ndarray,
               frame_id:   int,
               keyframe:   bool = False,
               extra_meta: Optional[dict] = None) -> bytes:
        """
        Returns bytes = 4-byte header-length (big-endian) + JSON header + JPEG bytes.
        """
        # Crop region from screenshot
        region_np = screenshot[span.y: span.y + span.h,
                                span.x: span.x + span.w]
        img = Image.fromarray(region_np, "RGB")

        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=span.quality, optimize=False)
        jpeg_bytes = buf.getvalue()
        crc32_val = zlib.crc32(jpeg_bytes) & 0xFFFFFFFF

        header = {
            "frame_id": frame_id,
            "tile_id":  span.top_left_tile.id,
            "tile_ids": [t.id for t in span.tiles],
            "x":        span.x,
            "y":        span.y,
            "w":        span.w,
            "h":        span.h,
            "fmt":      "jpeg",
            "quality":  span.quality,
            "keyframe": keyframe,
            "crc32":    crc32_val,
            "ts":       round(time.time(), 4),
        }
        if extra_meta:
            header.update(extra_meta)
        header_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
        return struct.pack(">I", len(header_bytes)) + header_bytes + jpeg_bytes


# ===========================================================================
# RegionDecoder  (client-side)
# ===========================================================================

class RegionDecoder:
    """Decodes TILE_UPDATE payloads with integrity and dimension verification."""

    @staticmethod
    def peek_header(payload: bytes) -> Optional[dict]:
        """Attempt to extract the JSON header even if the JPEG body is corrupted."""
        try:
            if len(payload) < 4:
                return None
            hlen = struct.unpack(">I", payload[:4])[0]
            if hlen < 2 or 4 + hlen > len(payload):
                return None
            return json.loads(payload[4: 4 + hlen].decode("utf-8"))
        except Exception:
            return None

    def decode(self, payload: bytes) -> Tuple[dict, Image.Image]:
        """
        Returns (header_dict, PIL Image in RGB mode).
        Raises ValueError on malformed or corrupted data.
        """
        if len(payload) < 4:
            raise ValueError("Payload too short")
        hlen = struct.unpack(">I", payload[:4])[0]
        if hlen < 2 or 4 + hlen > len(payload):
            raise ValueError(f"Invalid header length {hlen}")
        header = json.loads(payload[4: 4 + hlen].decode("utf-8"))
        jpeg   = payload[4 + hlen:]
        if "crc32" in header:
            actual_crc = zlib.crc32(jpeg) & 0xFFFFFFFF
            if actual_crc != int(header["crc32"]):
                raise ValueError(f"CRC32 checksum mismatch ({actual_crc} != {header['crc32']})")
        try:
            img = Image.open(io.BytesIO(jpeg))
            img.load()
        except Exception as e:
            raise ValueError(f"Corrupted JPEG image payload: {e}") from e
        if img.mode != "RGB":
            img = img.convert("RGB")
        # Validate dimensions match header
        if img.width != header["w"] or img.height != header["h"]:
            raise ValueError(
                f"Image size {img.size} != header ({header['w']}x{header['h']})")
        return header, img


# ===========================================================================
# RegionTransmitter  (host-side orchestration)
# ===========================================================================

class RegionTransmitter:
    """High-level orchestration object used by the host's frame loop.

    Creates and coordinates TileGrid, ChangeDetector, QualityAllocator,
    TileMerger, and RegionEncoder.  Maintains per-tile revision numbers,
    region sequence numbers, and a bounded region history cache for
    selective packet recovery.
    """

    def __init__(self,
                 screen_w:   int,
                 screen_h:   int,
                 tile_size:  int  = DEFAULT_TILE,
                 threshold:  int  = CHANGE_THRESHOLD,
                 kf_interval: int = KEYFRAME_INTERVAL,
                 keyframe_interval: Optional[int] = None,
                 quality_high: int = QUALITY_HIGH,
                 quality_mod:  int = QUALITY_MOD,
                 quality_low:  int = QUALITY_LOW,
                 global_cap: Optional[int] = None,
                 session_id: str = "",
                 epoch: int = 1):
        self._lock     = threading.Lock()
        self.grid      = TileGrid(screen_w, screen_h, tile_size)
        self.detector  = ChangeDetector(self.grid, threshold)
        self.allocator = QualityAllocator(
            high=quality_high, mod=quality_mod, low=quality_low,
            global_cap=global_cap)
        self.merger    = TileMerger()
        self.encoder   = RegionEncoder()
        self.kf_interval = int(keyframe_interval) if keyframe_interval is not None else int(kf_interval)
        self._frame_count  = 0
        self._region_count = 0
        self._region_seq   = 0
        self.last_changed_count = 0
        self.total_tile_count   = len(self.grid.tiles)
        self.session_id = session_id
        self.epoch = epoch

        # Per-tile revision tracking and bounded history for selective recovery
        self._tile_revs: Dict[str, int] = {t.id: 0 for t in self.grid.tiles}
        self._tile_activity: Dict[str, float] = {t.id: 0.0 for t in self.grid.tiles}
        self._tile_recent_seqs: Dict[str, collections.deque] = {
            t.id: collections.deque(maxlen=6) for t in self.grid.tiles
        }
        self._latest_screenshot: Optional[np.ndarray] = None
        self.history_cache: collections.OrderedDict[int, dict] = collections.OrderedDict()
        self.max_history = 512

    # -- public API ---------------------------------------------------------

    def set_session_context(self, session_id: str, epoch: int):
        with self._lock:
            self.session_id = session_id
            self.epoch = epoch

    def set_change_threshold(self, threshold: int):
        with self._lock:
            self.detector.threshold = max(1, int(threshold))

    def get_tile_rev(self, tile_id: str) -> int:
        with self._lock:
            return self._tile_revs.get(tile_id, 0)

    def process_frame(self,
                      screenshot: np.ndarray,
                      frame_id:   int,
                      extra_meta: Optional[dict] = None) -> List[Tuple[TileSpan, bytes]]:
        """Process one captured frame.

        Returns a list of (TileSpan, payload_bytes) for every region that
        must be transmitted.  The list is empty for a fully static screen.
        A forced keyframe returns payloads for every tile.
        """
        with self._lock:
            if isinstance(screenshot, Image.Image):
                screenshot = np.asarray(screenshot.convert("RGB"))
            self._frame_count += 1
            self._latest_screenshot = screenshot.copy()
            is_keyframe = (self._frame_count % self.kf_interval == 0)

            if is_keyframe:
                self.detector.invalidate()

            # Check if detector was explicitly invalidated via force_keyframe()
            if not self.detector._ref_hash and self._frame_count > 1:
                is_keyframe = True

            changed = self.detector.detect(screenshot)
            self.last_changed_count = len(changed)
            self.total_tile_count   = len(self.grid.tiles)

            all_ids = [t.id for t in self.grid.tiles]
            changed_ids = [t.id for t, _ in changed]
            self.allocator.update(changed_ids, all_ids)

            if not changed:
                return []

            # Increment revision numbers for all changed tiles in this frame
            for tile, ratio in changed:
                self._tile_revs[tile.id] = self._tile_revs.get(tile.id, 0) + 1
                self._tile_activity[tile.id] = float(ratio)

            spans = self.merger.merge(
                changed, self.grid,
                lambda t, r: self.allocator.allocate(t, r))

            base_meta = {
                "changed_tiles": len(changed),
                "total_tiles":   len(self.grid.tiles),
                "epoch":         self.epoch,
                "tile_size":     self.grid.tile_size,
            }
            if self.session_id:
                base_meta["session_id"] = self.session_id
            if extra_meta:
                base_meta.update(extra_meta)

            result = []
            num_spans = len(spans)
            for idx, span in enumerate(spans):
                self._region_seq += 1
                r_seq = self._region_seq
                span_tile_revs = {t.id: self._tile_revs.get(t.id, 1) for t in span.tiles}
                max_rev = max(span_tile_revs.values()) if span_tile_revs else 1
                prev_seqs = []
                for t in span.tiles:
                    for ps in self._tile_recent_seqs.get(t.id, ()):
                        if ps not in prev_seqs:
                            prev_seqs.append(ps)
                    self._tile_recent_seqs.setdefault(t.id, collections.deque(maxlen=6)).append(r_seq)

                meta = dict(base_meta)
                meta.update({
                    "region_seq":         r_seq,
                    "frame_region_idx":   idx,
                    "frame_region_count": num_spans,
                    "tile_rev":           max_rev,
                    "tile_revs":          span_tile_revs,
                    "prev_seqs":          prev_seqs,
                    "is_recovery":        False,
                })
                payload = self.encoder.encode(span, screenshot, frame_id,
                                              keyframe=is_keyframe,
                                              extra_meta=meta)
                result.append((span, payload))
                # Commit each constituent tile as transmitted
                for tile in span.tiles:
                    region = self.detector.extract_region(screenshot, tile)
                    self.detector.commit(tile, region)
                self._region_count += 1

                # Record in bounded region history cache for selective recovery
                self.history_cache[r_seq] = {
                    "region_seq": r_seq,
                    "frame_id":   frame_id,
                    "span":       span,
                    "tile_ids":   [t.id for t in span.tiles],
                    "tile_revs":  span_tile_revs,
                    "ts":         time.time(),
                    "epoch":      self.epoch,
                    "payload_len": len(payload),
                }
                while len(self.history_cache) > self.max_history:
                    self.history_cache.popitem(last=False)

            return result

    def encode_recovery_tiles(self,
                              tile_ids: List[str],
                              frame_id: int,
                              orig_seq: Optional[int] = None,
                              req_ts: Optional[float] = None,
                              extra_meta: Optional[dict] = None) -> List[Tuple[TileSpan, bytes]]:
        """Encode selective recovery payloads for the requested tile IDs using
        the newest committed pixel state on the host.
        """
        with self._lock:
            if self._latest_screenshot is None:
                return []
            tile_map = {t.id: t for t in self.grid.tiles}
            selected: List[Tuple[Tile, float]] = []
            for tid in tile_ids:
                t = tile_map.get(tid)
                if t is not None:
                    ratio = self._tile_activity.get(tid, 0.25)
                    selected.append((t, ratio))
            if not selected:
                return []

            spans = self.merger.merge(
                selected, self.grid,
                lambda t, r: self.allocator.allocate(t, r))

            out = []
            for span in spans:
                span_tile_revs = {t.id: self._tile_revs.get(t.id, 1) for t in span.tiles}
                max_rev = max(span_tile_revs.values()) if span_tile_revs else 1
                meta = {
                    "changed_tiles": len(selected),
                    "total_tiles":   len(self.grid.tiles),
                    "epoch":         self.epoch,
                    "tile_size":     self.grid.tile_size,
                    "tile_rev":      max_rev,
                    "tile_revs":     span_tile_revs,
                    "is_recovery":   True,
                }
                if self.session_id:
                    meta["session_id"] = self.session_id
                if orig_seq is not None:
                    meta["recovered_seq"] = orig_seq
                if req_ts is not None:
                    meta["req_ts"] = req_ts
                if extra_meta:
                    meta.update(extra_meta)

                payload = self.encoder.encode(
                    span, self._latest_screenshot, frame_id,
                    keyframe=False, extra_meta=meta)
                out.append((span, payload))
            return out

    def force_keyframe(self):
        """Schedule a full keyframe on the next process_frame call."""
        with self._lock:
            self.detector.invalidate()

    def resize(self, screen_w: int, screen_h: int, tile_size: Optional[int] = None):
        """Rebuild the grid after screen resolution change."""
        with self._lock:
            if tile_size is None:
                tile_size = self.grid.tile_size
            self.grid     = TileGrid(screen_w, screen_h, tile_size)
            self.total_tile_count = len(self.grid.tiles)
            self.detector = ChangeDetector(self.grid)
            self.detector.invalidate()
            self._tile_revs = {t.id: self._tile_revs.get(t.id, 0) + 1 for t in self.grid.tiles}
            self._tile_activity = {t.id: 0.0 for t in self.grid.tiles}
            self.history_cache.clear()

    def set_global_cap(self, cap: Optional[int]):
        self.allocator.set_global_cap(cap)

    @property
    def frame_count(self) -> int:
        return self._frame_count

    @property
    def region_count(self) -> int:
        return self._region_count


# ===========================================================================
# PacketRecoveryScheduler  (Host-side selective recovery scheduler)
# ===========================================================================

class PacketRecoveryScheduler:
    """Schedules selective retransmission of missing or corrupted screen regions.

    Prioritizes the newest relevant screen information:
      - Discards recovery requests if a newer revision has already been
        acknowledged by the client or is superseded by a current frame update.
      - Bounds recovery traffic per frame cycle so it never blocks new screen
        updates or interactive mouse/keyboard input.
      - Escalates to a full keyframe if too many tiles are missing or retries
        exceed max_attempts.
    """

    def __init__(self, max_attempts: int = 3):
        self._lock = threading.Lock()
        self.max_attempts = max_attempts
        # tile_id -> {"tile_id", "orig_seq", "client_rev", "req_ts", "priority", "attempts", "epoch"}
        self._pending_tiles: Dict[str, dict] = {}
        self._acked_tile_revs: Dict[str, int] = {}
        self.last_acked_region_seq = 0

        # Live runtime statistics
        self.frames_transmitted = 0
        self.regions_transmitted = 0
        self.total_screen_tx_bytes = 0
        self.retransmissions_sent = 0
        self.retransmission_bytes = 0
        self.outdated_updates_discarded = 0

        # Client-reported recovery telemetry (updated via REGION_ACK / RECOVERY_REQ)
        self.client_missing_detected = 0
        self.client_recovered_updates = 0
        self.client_avg_recovery_ms: Optional[float] = None
        self.client_duplicate_updates = 0
        self.client_corrupted_updates = 0
        self.client_outdated_discarded = 0

    def record_normal_transmission(self, n_regions: int, n_bytes: int, changed_tile_ids: Optional[List[str]] = None):
        with self._lock:
            self.frames_transmitted += 1
            self.regions_transmitted += n_regions
            self.total_screen_tx_bytes += n_bytes
            if changed_tile_ids:
                for tid in changed_tile_ids:
                    # Newer update in current frame supersedes any older pending recovery for this tile
                    if tid in self._pending_tiles:
                        del self._pending_tiles[tid]
                        self.outdated_updates_discarded += 1

    def record_frame_sent(self):
        with self._lock:
            self.frames_transmitted += 1

    def record_region_sent(self, n_bytes: int, changed_tile_ids: Optional[List[str]] = None):
        with self._lock:
            self.regions_transmitted += 1
            self.total_screen_tx_bytes += n_bytes
            if changed_tile_ids:
                for tid in changed_tile_ids:
                    if tid in self._pending_tiles:
                        del self._pending_tiles[tid]
                        self.outdated_updates_discarded += 1

    def on_new_epoch(self, new_epoch: int):
        """Clear obsolete recovery requests when a new session synchronization starts."""
        with self._lock:
            discarded = len(self._pending_tiles)
            self._pending_tiles.clear()
            self.outdated_updates_discarded += discarded

    def on_region_ack(self, ack: dict, current_epoch: int):
        with self._lock:
            ack_epoch = ack.get("epoch")
            if ack_epoch is not None and int(ack_epoch) < current_epoch:
                self.outdated_updates_discarded += 1
                return
            r_seq = ack.get("last_region_seq", 0)
            if r_seq > self.last_acked_region_seq:
                self.last_acked_region_seq = r_seq
            tile_revs = ack.get("tile_revs")
            if isinstance(tile_revs, dict):
                for tid, rev in tile_revs.items():
                    if rev > self._acked_tile_revs.get(tid, 0):
                        self._acked_tile_revs[tid] = rev
                    pend = self._pending_tiles.get(tid)
                    if pend and rev >= pend.get("target_rev", 0):
                        del self._pending_tiles[tid]

            # Sync client-side telemetry
            if "missing_detected" in ack:
                self.client_missing_detected = int(ack["missing_detected"])
            if "recovered_updates" in ack:
                self.client_recovered_updates = int(ack["recovered_updates"])
            if ack.get("avg_recovery_ms") is not None:
                self.client_avg_recovery_ms = float(ack["avg_recovery_ms"])
            if "duplicate_updates" in ack:
                self.client_duplicate_updates = int(ack["duplicate_updates"])
            if "corrupted_updates" in ack:
                self.client_corrupted_updates = int(ack["corrupted_updates"])
            if "outdated_discarded" in ack:
                self.client_outdated_discarded = int(ack["outdated_discarded"])

    def on_recovery_request(self, req: dict, tx: RegionTransmitter, current_epoch: int) -> bool:
        """Process a client RECOVERY_REQ. Returns True if a full keyframe is needed."""
        with self._lock:
            req_epoch = req.get("epoch")
            if req_epoch is not None and int(req_epoch) < current_epoch:
                self.outdated_updates_discarded += 1
                return False

            # Sync client stats if attached
            if "missing_detected" in req:
                self.client_missing_detected = int(req["missing_detected"])
            if "recovered_updates" in req:
                self.client_recovered_updates = int(req["recovered_updates"])
            if req.get("avg_recovery_ms") is not None:
                self.client_avg_recovery_ms = float(req["avg_recovery_ms"])
            if "outdated_discarded" in req:
                self.client_outdated_discarded = int(req["outdated_discarded"])

            missing_seqs = req.get("missing_seqs", [])
            missing_tiles = req.get("missing_tiles", [])
            client_revs = req.get("client_tile_revs", {})
            req_ts = float(req.get("req_ts", time.time()))

            need_keyframe = False
            tiles_to_recover: List[Tuple[str, Optional[int]]] = []

            for seq in missing_seqs:
                entry = tx.history_cache.get(int(seq))
                if entry is None:
                    # Missing sequence fell out of history window -> keyframe sync
                    self.outdated_updates_discarded += 1
                    need_keyframe = True
                    continue
                for tid in entry["tile_ids"]:
                    tiles_to_recover.append((tid, int(seq)))

            for tid in missing_tiles:
                tiles_to_recover.append((str(tid), None))

            if len(tiles_to_recover) > max(4, int(tx.total_tile_count * 0.65)):
                self._pending_tiles.clear()
                tx.force_keyframe()
                return True

            for tid, orig_seq in tiles_to_recover:
                host_rev = tx.get_tile_rev(tid)
                c_rev = int(client_revs.get(tid, self._acked_tile_revs.get(tid, 0)))
                if c_rev >= host_rev and host_rev > 0 and orig_seq is not None:
                    # Client already has the latest or newer revision for this tile!
                    self.outdated_updates_discarded += 1
                    continue

                existing = self._pending_tiles.get(tid)
                attempts = (existing["attempts"] + 1) if existing else 1
                if attempts > self.max_attempts:
                    del self._pending_tiles[tid]
                    need_keyframe = True
                    continue

                activity = tx._tile_activity.get(tid, 0.2)
                rev_gap = max(1, host_rev - c_rev)
                priority = (activity * 10.0) + (rev_gap * 2.0) + (1.0 / attempts)

                self._pending_tiles[tid] = {
                    "tile_id":    tid,
                    "orig_seq":   orig_seq,
                    "client_rev": c_rev,
                    "target_rev": host_rev,
                    "req_ts":     req_ts,
                    "priority":   priority,
                    "attempts":   attempts,
                    "epoch":      current_epoch,
                }

            if need_keyframe:
                self._pending_tiles.clear()
                tx.force_keyframe()
            return need_keyframe

    def pop_recovery_payloads(self,
                              tx: RegionTransmitter,
                              frame_id: int,
                              current_epoch: int,
                              max_regions: int = 4,
                              max_bytes: int = 96 * 1024,
                              extra_meta: Optional[dict] = None) -> List[bytes]:
        """Generate prioritized selective recovery payloads for pending missing tiles."""
        with self._lock:
            if not self._pending_tiles:
                return []

            # Filter out any obsolete epochs or already-acked revisions
            valid_items = []
            for tid, item in list(self._pending_tiles.items()):
                if item["epoch"] < current_epoch:
                    del self._pending_tiles[tid]
                    self.outdated_updates_discarded += 1
                    continue
                host_rev = tx.get_tile_rev(tid)
                if self._acked_tile_revs.get(tid, 0) >= host_rev and host_rev > 0 and item.get("dispatched"):
                    del self._pending_tiles[tid]
                    self.outdated_updates_discarded += 1
                    continue
                valid_items.append(item)

            if not valid_items:
                return []

            # Sort by highest priority first, then oldest request timestamp
            valid_items.sort(key=lambda x: (-x["priority"], x["req_ts"]))
            chosen = valid_items[: max(1, max_regions * 2)]

            payloads: List[bytes] = []
            bytes_used = 0
            # Group by orig_seq when available so original sequence recovery is exact
            by_seq: Dict[Optional[int], List[dict]] = {}
            for item in chosen:
                by_seq.setdefault(item["orig_seq"], []).append(item)

            for orig_seq, items in by_seq.items():
                if len(payloads) >= max_regions or bytes_used >= max_bytes:
                    break
                tids = [it["tile_id"] for it in items]
                req_ts = min(it["req_ts"] for it in items)
                encoded = tx.encode_recovery_tiles(
                    tids, frame_id=frame_id, orig_seq=orig_seq,
                    req_ts=req_ts, extra_meta=extra_meta)
                for span, p in encoded:
                    payloads.append(p)
                    p_len = 5 + len(p)
                    bytes_used += p_len
                    self.retransmissions_sent += 1
                    self.retransmission_bytes += p_len
                    self.total_screen_tx_bytes += p_len
                for it in items:
                    self._pending_tiles.pop(it["tile_id"], None)

            return payloads

    def get_summary(self) -> dict:
        with self._lock:
            total_outdated = self.outdated_updates_discarded + self.client_outdated_discarded
            missing = max(self.client_missing_detected, self.retransmissions_sent)
            recovered = self.client_recovered_updates
            if missing > 0:
                rate = min(100.0, round((recovered / missing) * 100.0, 1))
            else:
                rate = 100.0
            overhead_pct = (
                round((self.retransmission_bytes / max(1, self.total_screen_tx_bytes)) * 100.0, 2)
                if self.total_screen_tx_bytes > 0 else 0.0
            )
            loss_pct = (
                round((self.client_missing_detected / max(1, self.regions_transmitted + self.client_missing_detected)) * 100.0, 2)
                if (self.regions_transmitted + self.client_missing_detected) > 0 else 0.0
            )
            return {
                "frames_transmitted": self.frames_transmitted,
                "regions_transmitted": self.regions_transmitted,
                "missing_updates_detected": self.client_missing_detected,
                "recovered_updates": recovered,
                "recovery_success_rate": rate,
                "retransmissions_sent": self.retransmissions_sent,
                "retransmission_bytes": self.retransmission_bytes,
                "retransmission_bytes_str": f"{self.retransmission_bytes / 1024:.2f} KB" if self.retransmission_bytes >= 1024 else f"{self.retransmission_bytes} B",
                "retransmission_overhead_pct": overhead_pct,
                "avg_recovery_time_ms": (
                    round(self.client_avg_recovery_ms, 1)
                    if self.client_avg_recovery_ms is not None else None
                ),
                "outdated_updates_discarded": total_outdated,
                "duplicate_updates_detected": self.client_duplicate_updates,
                "corrupted_updates_detected": self.client_corrupted_updates,
                "app_loss_pct": loss_pct,
            }


# ===========================================================================
# ScreenBuffer  (client-side reconstruction + selective recovery tracking)
# ===========================================================================

class ScreenBuffer:
    """Maintains the persistent reconstructed desktop image on the client
    and tracks per-tile revisions, sequence gaps, corrupted payloads, and
    selective recovery metrics.

    Thread-safe: all mutations are protected by a lock; get_snapshot returns
    a consistent PIL Image without holding the lock.
    """

    def __init__(self):
        self._lock   = threading.Lock()
        self._buf:   Optional[Image.Image] = None   # full-res PIL image
        self._w      = 0
        self._h      = 0
        self._dirty  = False
        self.decoder = RegionDecoder()
        self.frames_applied = 0
        self.last_frame_id  = -1
        self.last_header: Optional[dict] = None

        # Feature 1: Selective recovery & revision state
        self.current_epoch: int = 1
        self.last_region_seq: int = 0
        self._received_seqs: set = set()
        self._received_seqs_order = collections.deque(maxlen=2000)
        self._tile_revs: Dict[str, int] = {}
        # seq -> {"detected_ts": perf_counter(), "attempts": int, "immediate": bool, "last_req_ts": float}
        self._missing_seqs: Dict[int, dict] = {}
        # tile_id -> {"detected_ts": perf_counter(), "attempts": int, "last_req_ts": float}
        self._missing_tiles: Dict[str, dict] = {}

        # Live runtime statistics (Client side)
        self.missing_updates_detected = 0
        self.recovered_updates = 0
        self.duplicate_updates_detected = 0
        self.outdated_updates_discarded = 0
        self.corrupted_updates_detected = 0
        self.delayed_updates_detected = 0
        self.recovery_times_ms = collections.deque(maxlen=100)
        self.avg_recovery_time_ms: Optional[float] = None
        self.needs_keyframe = False

    def set_epoch(self, epoch: int):
        """Update session epoch and clear obsolete recovery requests from prior epochs."""
        with self._lock:
            self.current_epoch = int(epoch)
            discarded = len(self._missing_seqs) + len(self._missing_tiles)
            self._missing_seqs.clear()
            self._missing_tiles.clear()
            self.outdated_updates_discarded += discarded
            self.last_region_seq = 0
            self._received_seqs.clear()
            self._received_seqs_order.clear()

    def _record_recovery_time_unlocked(self, detected_ts: float):
        dur_ms = max(0.1, (time.perf_counter() - detected_ts) * 1000.0)
        self.recovery_times_ms.append(dur_ms)
        if self.avg_recovery_time_ms is None:
            self.avg_recovery_time_ms = dur_ms
        else:
            self.avg_recovery_time_ms = 0.75 * self.avg_recovery_time_ms + 0.25 * dur_ms

    def record_simulated_drop(self, dropped_payload: Optional[bytes] = None, seq: Optional[int] = None):
        """Helper when an application-level region drop occurs or is detected."""
        with self._lock:
            if dropped_payload is not None and seq is None:
                hdr = self.decoder.peek_header(dropped_payload)
                if hdr and "region_seq" in hdr:
                    seq = int(hdr["region_seq"])
            if seq is not None and seq not in self._received_seqs and seq not in self._missing_seqs:
                self._missing_seqs[seq] = {
                    "detected_ts": time.perf_counter(),
                    "attempts": 0,
                    "immediate": True,
                    "last_req_ts": 0.0,
                }
                self.missing_updates_detected += 1

    # -- public -------------------------------------------------------------

    def apply_tile_update(self, payload: bytes) -> bool:
        """Decode a TILE_UPDATE payload, validate epoch/revisions/CRC, and paste into the buffer.

        Returns True on success, False if the payload was rejected (corrupted, duplicate, or outdated).
        """
        try:
            header, region_img = self.decoder.decode(payload)
        except Exception:
            with self._lock:
                self.corrupted_updates_detected += 1
                self.missing_updates_detected += 1
                hdr = self.decoder.peek_header(payload)
                now_pc = time.perf_counter()
                if hdr:
                    r_seq = hdr.get("region_seq")
                    if r_seq is not None and int(r_seq) not in self._received_seqs:
                        self._missing_seqs[int(r_seq)] = {
                            "detected_ts": now_pc,
                            "attempts": 0,
                            "immediate": True,
                            "last_req_ts": 0.0,
                        }
                    for tid in hdr.get("tile_ids", []):
                        self._missing_tiles[str(tid)] = {
                            "detected_ts": now_pc,
                            "attempts": 0,
                            "last_req_ts": 0.0,
                        }
                else:
                    # Unknown header corruption -> schedule next expected seq
                    expected_seq = self.last_region_seq + 1
                    if expected_seq not in self._missing_seqs:
                        self._missing_seqs[expected_seq] = {
                            "detected_ts": now_pc,
                            "attempts": 0,
                            "immediate": True,
                            "last_req_ts": 0.0,
                        }
            return False

        x, y, w, h = header["x"], header["y"], header["w"], header["h"]

        with self._lock:
            now_pc = time.perf_counter()
            # 1. Epoch check
            hdr_epoch = header.get("epoch")
            if hdr_epoch is not None and int(hdr_epoch) < self.current_epoch:
                self.outdated_updates_discarded += 1
                return False

            # 2. Check transmission delay
            hdr_ts = header.get("ts")
            if hdr_ts is not None and (time.time() - float(hdr_ts)) > 0.25:
                self.delayed_updates_detected += 1

            is_recovery = bool(header.get("is_recovery", False))
            r_seq = header.get("region_seq")
            rec_seq = header.get("recovered_seq")
            tile_revs: Optional[dict] = header.get("tile_revs")
            is_kf = bool(header.get("keyframe", False))

            # 3. Duplicate sequence detection
            if r_seq is not None and not is_recovery:
                r_seq = int(r_seq)
                if r_seq in self._received_seqs:
                    self.duplicate_updates_detected += 1
                    return False

            # 4. Outdated / duplicate tile revision check
            if isinstance(tile_revs, dict) and tile_revs and not is_kf:
                newer_tiles = [
                    tid for tid, rev in tile_revs.items()
                    if int(rev) > self._tile_revs.get(tid, 0)
                ]
                equal_tiles = [
                    tid for tid, rev in tile_revs.items()
                    if int(rev) == self._tile_revs.get(tid, 0) and self._tile_revs.get(tid, 0) > 0
                ]
                if not newer_tiles:
                    if len(equal_tiles) == len(tile_revs) and not is_recovery:
                        self.duplicate_updates_detected += 1
                    else:
                        # All tiles in this update have strictly older revisions than our screen buffer!
                        self.outdated_updates_discarded += 1
                    if r_seq is not None and r_seq in self._missing_seqs:
                        del self._missing_seqs[r_seq]
                    if rec_seq is not None and int(rec_seq) in self._missing_seqs:
                        del self._missing_seqs[int(rec_seq)]
                    return False

            # 5. Sequence tracking and gap detection
            resolved_missing = False
            resolved_count = 0
            earliest_detected_ts: Optional[float] = None

            if is_kf and header.get("frame_region_idx", 0) == 0:
                if self._missing_seqs or self._missing_tiles:
                    resolved_missing = True
                    resolved_count += max(len(self._missing_seqs), 1 if self._missing_tiles else 0)
                    ts_candidates = (
                        [m["detected_ts"] for m in self._missing_seqs.values()] +
                        [m["detected_ts"] for m in self._missing_tiles.values()]
                    )
                    if ts_candidates:
                        earliest_detected_ts = min(ts_candidates)
                    self._missing_seqs.clear()
                    self._missing_tiles.clear()

            if r_seq is not None and not is_recovery:
                if r_seq in self._missing_seqs:
                    info = self._missing_seqs.pop(r_seq)
                    resolved_missing = True
                    resolved_count += 1
                    earliest_detected_ts = info["detected_ts"]
                elif self.last_region_seq > 0 and r_seq > self.last_region_seq + 1:
                    for gap_s in range(self.last_region_seq + 1, r_seq):
                        if gap_s not in self._received_seqs and gap_s not in self._missing_seqs:
                            self._missing_seqs[gap_s] = {
                                "detected_ts": now_pc,
                                "attempts": 0,
                                "immediate": False,
                                "last_req_ts": 0.0,
                            }
                            self.missing_updates_detected += 1
                if r_seq > self.last_region_seq:
                    self.last_region_seq = r_seq
                if len(self._received_seqs_order) >= self._received_seqs_order.maxlen:
                    old_s = self._received_seqs_order.popleft()
                    self._received_seqs.discard(old_s)
                self._received_seqs_order.append(r_seq)
                self._received_seqs.add(r_seq)

            # Check if any previous sequence for these tiles was missing and is now superseded
            prev_seqs = header.get("prev_seqs")
            if isinstance(prev_seqs, list) and prev_seqs:
                for p_seq in prev_seqs:
                    p_seq = int(p_seq)
                    if p_seq in self._missing_seqs:
                        p_info = self._missing_seqs.pop(p_seq)
                        self.outdated_updates_discarded += 1
                        resolved_missing = True
                        resolved_count += 1
                        if earliest_detected_ts is None or p_info["detected_ts"] < earliest_detected_ts:
                            earliest_detected_ts = p_info["detected_ts"]

            if is_recovery:
                resolved_missing = True
                if rec_seq is not None and int(rec_seq) in self._missing_seqs:
                    info = self._missing_seqs.pop(int(rec_seq))
                    resolved_count += 1
                    earliest_detected_ts = info["detected_ts"]
                elif header.get("req_ts") is not None:
                    # Fallback to request timestamp if missing_seqs entry was already coalesced
                    req_age_s = max(0.0005, time.time() - float(header["req_ts"]))
                    earliest_detected_ts = now_pc - req_age_s

            if isinstance(tile_revs, dict):
                for tid in tile_revs:
                    if tid in self._missing_tiles:
                        t_info = self._missing_tiles.pop(tid)
                        resolved_missing = True
                        if earliest_detected_ts is None or t_info["detected_ts"] < earliest_detected_ts:
                            earliest_detected_ts = t_info["detected_ts"]

            # 6. Initialise or resize buffer if needed
            self.last_header = header
            need_w = x + w
            need_h = y + h
            if is_kf and (self._w != w or self._h != h) and x == 0 and y == 0 and header.get("frame_region_count", 1) == 1:
                self._buf = Image.new("RGB", (w, h), (30, 30, 30))
                self._w, self._h = w, h
            elif self._buf is None or self._w < need_w or self._h < need_h:
                new_w = max(self._w, need_w)
                new_h = max(self._h, need_h)
                new_buf = Image.new("RGB", (new_w, new_h), (30, 30, 30))
                if self._buf is not None:
                    new_buf.paste(self._buf, (0, 0))
                self._buf = new_buf
                self._w, self._h = new_w, new_h

            # 7. Paste region (respecting per-tile revisions on partial out-of-order spans)
            tile_size = int(header.get("tile_size", DEFAULT_TILE))
            if isinstance(tile_revs, dict) and len(tile_revs) > 1 and not is_kf:
                all_newer = all(
                    int(rev) >= self._tile_revs.get(tid, 0)
                    for tid, rev in tile_revs.items()
                )
                if all_newer:
                    self._buf.paste(region_img, (x, y))
                else:
                    # Paste only sub-tiles that are >= current client tile revision
                    for tid, rev in tile_revs.items():
                        if int(rev) >= self._tile_revs.get(tid, 0):
                            try:
                                col_s, row_s = tid.split("_")
                                tx_px = int(col_s) * tile_size
                                ty_px = int(row_s) * tile_size
                                rx0 = max(0, tx_px - x)
                                ry0 = max(0, ty_px - y)
                                rx1 = min(w, rx0 + tile_size)
                                ry1 = min(h, ry0 + tile_size)
                                if rx1 > rx0 and ry1 > ry0:
                                    sub_crop = region_img.crop((rx0, ry0, rx1, ry1))
                                    self._buf.paste(sub_crop, (x + rx0, y + ry0))
                            except Exception:
                                pass
            else:
                self._buf.paste(region_img, (x, y))

            # Update client tile revisions
            if isinstance(tile_revs, dict):
                for tid, rev in tile_revs.items():
                    if is_kf or int(rev) > self._tile_revs.get(tid, 0):
                        self._tile_revs[tid] = int(rev)

            if resolved_missing:
                self.recovered_updates = min(
                    max(1, self.missing_updates_detected),
                    self.recovered_updates + max(1, resolved_count),
                )
                self._record_recovery_time_unlocked(
                    earliest_detected_ts if earliest_detected_ts is not None else (now_pc - 0.005)
                )

            self._dirty = True
            self.frames_applied += 1
            self.last_frame_id = header.get("frame_id", self.last_frame_id)
            self.last_input_id = header.get("last_input_id", getattr(self, "last_input_id", 0))

        return True

    @property
    def last_contiguous_seq(self) -> int:
        return self.last_region_seq

    def get_pending_recovery_request(self, rtt_ms: Optional[float] = None, now: Optional[float] = None) -> Optional[dict]:
        """Build a selective RECOVERY_REQ dict if missing/corrupted regions need retransmission."""
        with self._lock:
            if not self._missing_seqs and not self._missing_tiles:
                return None

            now_pc = time.perf_counter()
            rtt_s = (rtt_ms / 1000.0) if (rtt_ms is not None and rtt_ms > 0) else 0.020
            reorder_grace_s = 0.0 if (rtt_ms is not None and rtt_ms <= 2.0) else max(0.008, min(0.040, 0.3 * rtt_s))
            retry_interval_s = max(0.045, min(0.250, 1.5 * rtt_s))

            req_seqs = []
            req_tiles = []

            for seq, info in list(self._missing_seqs.items()):
                age = now_pc - info["detected_ts"]
                since_last = now_pc - info["last_req_ts"]
                if info["attempts"] >= 3 and since_last >= retry_interval_s:
                    del self._missing_seqs[seq]
                    self.needs_keyframe = True
                    continue
                if info["attempts"] == 0:
                    if info.get("immediate") or age >= reorder_grace_s:
                        req_seqs.append(seq)
                        info["attempts"] += 1
                        info["last_req_ts"] = now_pc
                elif since_last >= retry_interval_s:
                    req_seqs.append(seq)
                    info["attempts"] += 1
                    info["last_req_ts"] = now_pc

            for tid, info in list(self._missing_tiles.items()):
                since_last = now_pc - info["last_req_ts"]
                if info["attempts"] >= 3 and since_last >= retry_interval_s:
                    del self._missing_tiles[tid]
                    self.needs_keyframe = True
                    continue
                if info["attempts"] == 0 or since_last >= retry_interval_s:
                    req_tiles.append(tid)
                    info["attempts"] += 1
                    info["last_req_ts"] = now_pc

            if not req_seqs and not req_tiles:
                return None

            return {
                "epoch":            self.current_epoch,
                "missing_seqs":     req_seqs[:32],
                "missing_tiles":    req_tiles[:32],
                "client_tile_revs": dict(self._tile_revs),
                "req_ts":           time.time() if now is None else now,
                "missing_detected": self.missing_updates_detected,
                "recovered_updates": self.recovered_updates,
                "avg_recovery_ms":  self.avg_recovery_time_ms,
                "outdated_discarded": self.outdated_updates_discarded,
            }

    def get_ack_payload(self) -> dict:
        """Build an application-level REGION_ACK payload summarizing client state."""
        with self._lock:
            return {
                "epoch":              self.current_epoch,
                "last_frame_id":      self.last_frame_id,
                "last_region_seq":    self.last_region_seq,
                "ack_seq":            self.last_region_seq,
                "tile_revs":          dict(self._tile_revs),
                "missing_detected":   self.missing_updates_detected,
                "recovered_updates":  self.recovered_updates,
                "avg_recovery_ms":    round(self.avg_recovery_time_ms, 1) if self.avg_recovery_time_ms is not None else None,
                "duplicate_updates":  self.duplicate_updates_detected,
                "corrupted_updates":  self.corrupted_updates_detected,
                "outdated_discarded": self.outdated_updates_discarded,
            }

    def get_recovery_stats(self) -> dict:
        with self._lock:
            if self.missing_updates_detected > 0:
                rate = min(100.0, round((self.recovered_updates / self.missing_updates_detected) * 100.0, 1))
            else:
                rate = 100.0
            avg_ms = round(self.avg_recovery_time_ms, 1) if self.avg_recovery_time_ms is not None else 0.0
            return {
                "frames_applied":             self.frames_applied,
                "missing_updates_detected":   self.missing_updates_detected,
                "missing_detected":           self.missing_updates_detected,
                "recovered_updates":          self.recovered_updates,
                "recovery_success_rate":      rate,
                "avg_recovery_time_ms":       round(self.avg_recovery_time_ms, 1) if self.avg_recovery_time_ms is not None else None,
                "avg_recovery_ms":            avg_ms,
                "outdated_updates_discarded": self.outdated_updates_discarded,
                "outdated_discarded":         self.outdated_updates_discarded,
                "duplicate_updates_detected": self.duplicate_updates_detected,
                "duplicate_detected":         self.duplicate_updates_detected,
                "corrupted_updates_detected": self.corrupted_updates_detected,
                "corrupted_detected":         self.corrupted_updates_detected,
                "delayed_updates_detected":   self.delayed_updates_detected,
                "pending_missing_count":      len(self._missing_seqs) + len(self._missing_tiles),
            }

    def apply_full_frame(self, img: Image.Image):
        """Replace the entire buffer (used for legacy FRAME messages and
        initial full-screen sync when connecting to a region-capable host)."""
        with self._lock:
            self._buf = img.copy()
            self._w, self._h = img.width, img.height
            self._dirty = True
            if self._missing_seqs or self._missing_tiles:
                now_pc = time.perf_counter()
                ts_candidates = (
                    [m["detected_ts"] for m in self._missing_seqs.values()] +
                    [m["detected_ts"] for m in self._missing_tiles.values()]
                )
                self.recovered_updates += 1
                self._record_recovery_time_unlocked(min(ts_candidates) if ts_candidates else (now_pc - 0.005))
                self._missing_seqs.clear()
                self._missing_tiles.clear()

    def get_snapshot(self) -> Optional[Image.Image]:
        """Return a copy of the current buffer (or None if empty)."""
        with self._lock:
            if self._buf is None:
                return None
            self._dirty = False
            return self._buf.copy()

    @property
    def is_dirty(self) -> bool:
        with self._lock:
            return self._dirty

    @property
    def size(self) -> Tuple[int, int]:
        with self._lock:
            return (self._w, self._h)

    def reset(self):
        with self._lock:
            self._buf  = None
            self._w    = self._h = 0
            self._dirty = False
            self.frames_applied = 0
            self.last_frame_id  = -1
            self.last_region_seq = 0
            self._received_seqs.clear()
            self._received_seqs_order.clear()
            self._tile_revs.clear()
            self._missing_seqs.clear()
            self._missing_tiles.clear()
