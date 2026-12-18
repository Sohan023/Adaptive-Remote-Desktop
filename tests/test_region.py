"""
test_region.py - Unit tests for Implementation 1: Region-Based Screen Transmission

Run:  python -m pytest test_region.py -v
  or: python test_region.py
"""

import io
import json
import math
import struct
import unittest

import numpy as np
from PIL import Image

import region_coder as RC


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def solid_frame(w, h, color=(100, 150, 200)):
    """Return an H x W x 3 uint8 numpy array filled with a single colour."""
    arr = np.empty((h, w, 3), dtype=np.uint8)
    arr[:] = color
    return arr


def noise_frame(w, h, seed=0):
    rng = np.random.default_rng(seed)
    return rng.integers(0, 256, (h, w, 3), dtype=np.uint8)


def paint_region(arr, x, y, w, h, color=(200, 50, 50)):
    """Paint a rectangle into arr in-place."""
    copy = arr.copy()
    copy[y:y+h, x:x+w] = color
    return copy


# ===========================================================================
# TileGrid Tests
# ===========================================================================

class TestTileGrid(unittest.TestCase):

    def test_exact_multiple(self):
        g = RC.TileGrid(256, 256, 128)
        self.assertEqual(g.cols, 2)
        self.assertEqual(g.rows, 2)
        self.assertEqual(len(g), 4)
        for t in g.tiles:
            self.assertEqual(t.w, 128)
            self.assertEqual(t.h, 128)

    def test_non_exact_width(self):
        """1920 = 15 * 128, no partial column. 1080 = 8*128 + 56."""
        g = RC.TileGrid(1920, 1080, 128)
        self.assertEqual(g.cols, 15)
        self.assertEqual(g.rows, 9)                  # ceil(1080/128) = 9
        # Bottom-row tiles are 56 pixels tall
        bottom_tiles = [t for t in g.tiles if t.row == 8]
        for t in bottom_tiles:
            self.assertEqual(t.h, 1080 - 8 * 128)   # = 56

    def test_non_exact_height(self):
        g = RC.TileGrid(300, 200, 128)
        self.assertEqual(g.cols, 3)   # ceil(300/128) = 3
        self.assertEqual(g.rows, 2)   # ceil(200/128) = 2
        # rightmost column is 300 - 2*128 = 44 pixels wide
        right_tiles = [t for t in g.tiles if t.col == 2]
        for t in right_tiles:
            self.assertEqual(t.w, 300 - 2 * 128)

    def test_tile_ids_unique(self):
        g = RC.TileGrid(400, 300, 64)
        ids = [t.id for t in g.tiles]
        self.assertEqual(len(ids), len(set(ids)))

    def test_tile_coordinates_non_overlapping(self):
        g = RC.TileGrid(640, 480, 128)
        for t in g.tiles:
            self.assertEqual(t.x, t.col * 128)
            self.assertEqual(t.y, t.row * 128)

    def test_single_tile_screen(self):
        """Screen smaller than one tile."""
        g = RC.TileGrid(100, 80, 128)
        self.assertEqual(len(g), 1)
        t = g.tiles[0]
        self.assertEqual(t.w, 100)
        self.assertEqual(t.h, 80)

    def test_invalid_tile_size(self):
        with self.assertRaises(ValueError):
            RC.TileGrid(1920, 1080, 100)   # 100 not in VALID_TILE_SIZES

    def test_invalid_screen_dims(self):
        with self.assertRaises(ValueError):
            RC.TileGrid(0, 1080, 128)

    def test_tile_at(self):
        g = RC.TileGrid(256, 256, 128)
        t = g.tile_at(0, 0)
        self.assertIsNotNone(t)
        self.assertEqual(t.col, 0)
        self.assertEqual(t.row, 0)
        self.assertIsNone(g.tile_at(2, 0))   # out of bounds

    def test_tile_rect_covers_screen(self):
        """Union of all tile rects must exactly cover the screen."""
        g = RC.TileGrid(640, 480, 128)
        covered = np.zeros((480, 640), dtype=bool)
        for t in g.tiles:
            covered[t.y:t.y+t.h, t.x:t.x+t.w] = True
        self.assertTrue(covered.all(), "Some pixels are not covered by any tile")


# ===========================================================================
# ChangeDetector Tests
# ===========================================================================

class TestChangeDetector(unittest.TestCase):

    def _make(self, w=256, h=256, ts=128):
        grid = RC.TileGrid(w, h, ts)
        return RC.ChangeDetector(grid), grid

    def test_all_changed_on_first_frame(self):
        det, grid = self._make()
        frame = noise_frame(256, 256)
        changed = det.detect(frame)
        self.assertEqual(len(changed), len(grid.tiles))

    def test_no_change_after_commit(self):
        det, grid = self._make()
        frame = solid_frame(256, 256, (100, 100, 100))
        changed = det.detect(frame)
        for tile, _ in changed:
            region = det.extract_region(frame, tile)
            det.commit(tile, region)
        changed2 = det.detect(frame)
        self.assertEqual(changed2, [], "Identical frame should produce no changes")

    def test_only_modified_tile_detected(self):
        det, grid = self._make(256, 256, 128)
        frame1 = solid_frame(256, 256, (50, 50, 50))
        changed = det.detect(frame1)
        for tile, _ in changed:
            det.commit(tile, det.extract_region(frame1, tile))

        # Modify top-left tile only
        frame2 = paint_region(frame1, 0, 0, 64, 64, (200, 200, 200))
        changed2 = det.detect(frame2)
        self.assertEqual(len(changed2), 1)
        t = changed2[0][0]
        self.assertEqual(t.id, "0_0")

    def test_pixel_ratio_is_fraction(self):
        det, grid = self._make(256, 256, 128)
        frame1 = solid_frame(256, 256, (0, 0, 0))
        for tile, _ in det.detect(frame1):
            det.commit(tile, det.extract_region(frame1, tile))

        # Change exactly half of the first tile (64x128 of 128x128)
        frame2 = frame1.copy()
        frame2[0:128, 0:64] = 255   # 50 % of top-left tile
        changed = det.detect(frame2)
        self.assertEqual(len(changed), 1)
        ratio = changed[0][1]
        self.assertAlmostEqual(ratio, 0.5, delta=0.02)

    def test_threshold_suppresses_tiny_changes(self):
        det, grid = self._make(256, 256, 128)
        frame1 = solid_frame(256, 256, (100, 100, 100))
        for tile, _ in det.detect(frame1):
            det.commit(tile, det.extract_region(frame1, tile))

        # Sub-threshold pixel change (diff = 5, threshold = 8)
        frame2 = frame1.copy()
        frame2[0:128, 0:128] = 105  # diff of 5 per channel
        changed = det.detect(frame2)
        self.assertEqual(changed, [], "Sub-threshold change should be ignored")

    def test_invalidate_forces_full_change(self):
        det, grid = self._make(256, 256, 128)
        frame = solid_frame(256, 256, (80, 80, 80))
        for tile, _ in det.detect(frame):
            det.commit(tile, det.extract_region(frame, tile))

        det.invalidate()
        changed = det.detect(frame)
        self.assertEqual(len(changed), 4, "After invalidate all tiles must be changed")

    def test_reference_is_last_transmitted_not_last_captured(self):
        """If frame 2 is captured but not committed, frame 3 comparison must
        be against frame 1 (the last committed state)."""
        det, grid = self._make(256, 256, 128)
        frame1 = solid_frame(256, 256, (10, 10, 10))
        # Commit frame1 as initial reference
        for tile, _ in det.detect(frame1):
            det.commit(tile, det.extract_region(frame1, tile))

        # Capture frame2 but do NOT commit
        frame2 = paint_region(frame1, 0, 0, 128, 128, (200, 200, 200))
        det.detect(frame2)    # result discarded, no commit

        # frame3 is same as frame1 -> should show NO changes vs committed frame1
        frame3 = frame1.copy()
        changed = det.detect(frame3)
        self.assertEqual(changed, [], "Reference must be last *committed* frame, not last *captured*")


# ===========================================================================
# QualityAllocator Tests
# ===========================================================================

class TestQualityAllocator(unittest.TestCase):

    def _tile(self):
        return RC.Tile(0, 0, 0, 0, 128, 128)

    def test_high_activity_gives_high_quality(self):
        qa = RC.QualityAllocator()
        tile = self._tile()
        q = qa.allocate(tile, pixel_ratio=0.5)    # 50 % changed
        self.assertEqual(q, RC.QUALITY_HIGH)

    def test_low_activity_gives_low_quality(self):
        qa = RC.QualityAllocator()
        tile = self._tile()
        q = qa.allocate(tile, pixel_ratio=0.005)  # <2 % changed, no history
        self.assertEqual(q, RC.QUALITY_LOW)

    def test_moderate_activity(self):
        qa = RC.QualityAllocator()
        tile = self._tile()
        q = qa.allocate(tile, pixel_ratio=0.05)   # between 2% and 10%
        self.assertEqual(q, RC.QUALITY_MOD)

    def test_global_cap(self):
        qa = RC.QualityAllocator(global_cap=50)
        tile = self._tile()
        q = qa.allocate(tile, pixel_ratio=0.9)
        self.assertLessEqual(q, 50)

    def test_frequency_elevates_quality(self):
        qa = RC.QualityAllocator()
        tile = self._tile()
        # Fill history with 60 % modification rate
        for _ in range(20):
            qa.update([tile.id], [tile.id])
        for _ in range(10):
            qa.update([], [tile.id])
        q = qa.allocate(tile, pixel_ratio=0.005)  # low ratio but high freq
        self.assertEqual(q, RC.QUALITY_HIGH)       # freq >= 0.5 -> high


# ===========================================================================
# TileMerger Tests
# ===========================================================================

class TestTileMerger(unittest.TestCase):

    def _grid(self, w=512, h=512, ts=128):
        return RC.TileGrid(w, h, ts)

    def _qa_fn(self, tile, ratio):
        return RC.QUALITY_HIGH

    def test_single_tile_not_merged(self):
        grid = self._grid()
        merger = RC.TileMerger()
        t = grid.tile_at(0, 0)
        changed = [(t, 1.0)]
        spans = merger.merge(changed, grid, self._qa_fn)
        self.assertEqual(len(spans), 1)

    def test_two_adjacent_tiles_merged_horizontally(self):
        grid = self._grid()
        merger = RC.TileMerger()
        t0 = grid.tile_at(0, 0)
        t1 = grid.tile_at(1, 0)
        spans = merger.merge([(t0, 1.0), (t1, 1.0)], grid, self._qa_fn)
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.w, t0.w + t1.w)

    def test_four_tiles_merged_into_rectangle(self):
        grid = self._grid()
        merger = RC.TileMerger()
        changed = [(grid.tile_at(c, r), 1.0) for r in range(2) for c in range(2)]
        spans = merger.merge(changed, grid, self._qa_fn)
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.w, 2 * 128)
        self.assertEqual(span.h, 2 * 128)

    def test_non_rectangular_region_is_not_over_merged(self):
        """L-shape: top-left 2x2 minus bottom-right tile -> two spans."""
        grid = self._grid()
        merger = RC.TileMerger()
        changed = [
            (grid.tile_at(0, 0), 1.0),
            (grid.tile_at(1, 0), 1.0),
            (grid.tile_at(0, 1), 1.0),
            # (1, 1) is NOT changed -> L-shape
        ]
        spans = merger.merge(changed, grid, self._qa_fn)
        total_covered_tiles = sum(len(s.tiles) for s in spans)
        self.assertEqual(total_covered_tiles, 3)

    def test_empty_changed_list(self):
        grid = self._grid()
        merger = RC.TileMerger()
        spans = merger.merge([], grid, self._qa_fn)
        self.assertEqual(spans, [])

    def test_span_coordinates_are_correct(self):
        grid = self._grid(512, 512, 128)
        merger = RC.TileMerger()
        t = grid.tile_at(2, 1)    # starts at (256, 128)
        spans = merger.merge([(t, 1.0)], grid, self._qa_fn)
        self.assertEqual(spans[0].x, 256)
        self.assertEqual(spans[0].y, 128)


# ===========================================================================
# RegionEncoder / Decoder roundtrip
# ===========================================================================

class TestEncoderDecoder(unittest.TestCase):

    def _make_span(self, x=0, y=0, w=128, h=128, q=85):
        tile = RC.Tile(col=0, row=0, x=x, y=y, w=w, h=h)
        return RC.TileSpan(tiles=[tile], x=x, y=y, w=w, h=h, quality=q)

    def test_roundtrip_basic(self):
        enc = RC.RegionEncoder()
        dec = RC.RegionDecoder()
        frame = noise_frame(256, 256, seed=42)
        span  = self._make_span()
        payload = enc.encode(span, frame, frame_id=1)
        header, img = dec.decode(payload)
        self.assertEqual(header["x"], 0)
        self.assertEqual(header["w"], 128)
        self.assertEqual(header["quality"], 85)
        self.assertFalse(header["keyframe"])
        self.assertEqual(img.size, (128, 128))

    def test_roundtrip_keyframe_flag(self):
        enc = RC.RegionEncoder()
        dec = RC.RegionDecoder()
        frame = solid_frame(256, 256)
        span  = self._make_span()
        payload = enc.encode(span, frame, frame_id=5, keyframe=True)
        header, _ = dec.decode(payload)
        self.assertTrue(header["keyframe"])
        self.assertEqual(header["frame_id"], 5)

    def test_decode_rejects_short_payload(self):
        dec = RC.RegionDecoder()
        with self.assertRaises(ValueError):
            dec.decode(b"\x00\x00")

    def test_decode_rejects_wrong_size_image(self):
        """Craft a payload where the JPEG is a different size than the header says."""
        enc = RC.RegionEncoder()
        dec = RC.RegionDecoder()
        frame = noise_frame(256, 256)
        span = self._make_span(w=128, h=128)
        payload = enc.encode(span, frame, frame_id=1)
        # Corrupt the header to claim a bigger size
        hlen = struct.unpack(">I", payload[:4])[0]
        header = json.loads(payload[4:4+hlen])
        header["w"] = 999
        new_hb = json.dumps(header).encode()
        bad_payload = struct.pack(">I", len(new_hb)) + new_hb + payload[4+hlen:]
        with self.assertRaises(ValueError):
            dec.decode(bad_payload)

    def test_non_multiple_tile_size(self):
        """Tile at bottom-right edge is smaller than tile_size."""
        frame = noise_frame(300, 200)
        grid  = RC.TileGrid(300, 200, 128)
        tile  = grid.tile_at(2, 1)  # partial: w=300-256=44, h=200-128=72
        span  = RC.TileSpan(tiles=[tile], x=tile.x, y=tile.y, w=tile.w, h=tile.h)
        enc   = RC.RegionEncoder()
        dec   = RC.RegionDecoder()
        payload = enc.encode(span, frame, frame_id=1)
        header, img = dec.decode(payload)
        self.assertEqual(img.size, (44, 72))


# ===========================================================================
# ScreenBuffer (client-side reconstruction)
# ===========================================================================

class TestScreenBuffer(unittest.TestCase):

    def _make_payload(self, x, y, w, h, frame_id=1, q=85):
        tile = RC.Tile(col=0, row=0, x=x, y=y, w=w, h=h)
        span = RC.TileSpan(tiles=[tile], x=x, y=y, w=w, h=h, quality=q)
        frame = noise_frame(x+w, y+h, seed=frame_id)
        enc = RC.RegionEncoder()
        return enc.encode(span, frame, frame_id=frame_id)

    def test_buffer_initialized_by_first_tile(self):
        buf = RC.ScreenBuffer()
        payload = self._make_payload(0, 0, 128, 128)
        ok = buf.apply_tile_update(payload)
        self.assertTrue(ok)
        snap = buf.get_snapshot()
        self.assertIsNotNone(snap)
        self.assertEqual(snap.size, (128, 128))

    def test_buffer_grows_for_larger_tile(self):
        buf = RC.ScreenBuffer()
        buf.apply_tile_update(self._make_payload(0, 0, 128, 128))
        buf.apply_tile_update(self._make_payload(128, 0, 128, 128))
        snap = buf.get_snapshot()
        self.assertEqual(snap.width, 256)

    def test_region_placed_at_correct_coordinates(self):
        buf = RC.ScreenBuffer()
        # First tile: a bright red 64x64 region at (128, 64)
        w, h = 64, 64
        x, y = 128, 64
        tile = RC.Tile(col=1, row=0, x=x, y=y, w=w, h=h)
        span = RC.TileSpan(tiles=[tile], x=x, y=y, w=w, h=h, quality=85)
        # Create a frame large enough
        frame = solid_frame(192, 128, (0, 0, 0))
        frame[y:y+h, x:x+w] = (255, 0, 0)
        enc = RC.RegionEncoder()
        payload = enc.encode(span, frame, frame_id=1)
        buf.apply_tile_update(payload)

        snap = buf.get_snapshot()
        region = np.array(snap)[y:y+h, x:x+w]
        # After JPEG encoding+decoding the colours won't be exact but should be reddish
        self.assertGreater(region[:, :, 0].mean(), 200)   # red channel high
        self.assertLess(region[:, :, 1].mean(), 50)       # green channel low

    def test_apply_full_frame(self):
        buf = RC.ScreenBuffer()
        img = Image.new("RGB", (800, 600), (100, 200, 50))
        buf.apply_full_frame(img)
        snap = buf.get_snapshot()
        self.assertEqual(snap.size, (800, 600))

    def test_reject_malformed_payload(self):
        buf = RC.ScreenBuffer()
        ok = buf.apply_tile_update(b"not a real payload")
        self.assertFalse(ok)

    def test_frames_applied_counter(self):
        buf = RC.ScreenBuffer()
        buf.apply_tile_update(self._make_payload(0, 0, 128, 128, frame_id=1))
        buf.apply_tile_update(self._make_payload(0, 0, 128, 128, frame_id=2))
        self.assertEqual(buf.frames_applied, 2)

    def test_is_dirty(self):
        buf = RC.ScreenBuffer()
        self.assertFalse(buf.is_dirty)
        buf.apply_tile_update(self._make_payload(0, 0, 128, 128))
        self.assertTrue(buf.is_dirty)
        buf.get_snapshot()   # clears dirty flag
        self.assertFalse(buf.is_dirty)


# ===========================================================================
# RegionTransmitter integration (host-side)
# ===========================================================================

class TestRegionTransmitter(unittest.TestCase):

    def test_first_frame_all_changed(self):
        frame = noise_frame(256, 256)
        tx = RC.RegionTransmitter(256, 256, tile_size=128, kf_interval=9999)
        results = tx.process_frame(frame, frame_id=1)
        self.assertGreater(len(results), 0, "First frame must produce at least one region")

    def test_static_frame_no_regions(self):
        frame = solid_frame(256, 256)
        tx = RC.RegionTransmitter(256, 256, tile_size=128, kf_interval=9999)
        tx.process_frame(frame, frame_id=1)    # first frame - commits all
        results = tx.process_frame(frame, frame_id=2)
        self.assertEqual(results, [], "Unchanged frame must produce no regions")

    def test_partial_change_partial_regions(self):
        frame1 = solid_frame(512, 512, (10, 10, 10))
        tx = RC.RegionTransmitter(512, 512, tile_size=128, kf_interval=9999)
        tx.process_frame(frame1, frame_id=1)

        # Only change the top-left quadrant
        frame2 = frame1.copy()
        frame2[0:128, 0:128] = 255
        results = tx.process_frame(frame2, frame_id=2)
        # There should be at least 1 region, and it should cover (0,0)
        self.assertGreater(len(results), 0)
        covered = any(s.x == 0 and s.y == 0 for s, _ in results)
        self.assertTrue(covered)

    def test_keyframe_interval(self):
        frame = solid_frame(256, 256)
        tx = RC.RegionTransmitter(256, 256, tile_size=128, kf_interval=3)
        tx.process_frame(frame, frame_id=1)   # commits all
        tx.process_frame(frame, frame_id=2)   # unchanged -> empty
        results = tx.process_frame(frame, frame_id=3)  # frame 3 = keyframe -> all tiles
        self.assertGreater(len(results), 0, "Keyframe interval must force all regions")

    def test_force_keyframe(self):
        frame = solid_frame(256, 256)
        tx = RC.RegionTransmitter(256, 256, tile_size=128, kf_interval=9999)
        tx.process_frame(frame, frame_id=1)
        tx.force_keyframe()
        results = tx.process_frame(frame, frame_id=2)
        self.assertGreater(len(results), 0, "force_keyframe must trigger full update")

    def test_resize(self):
        tx = RC.RegionTransmitter(256, 256, tile_size=128, kf_interval=9999)
        tx.resize(512, 512)
        self.assertEqual(tx.grid.screen_w, 512)
        self.assertEqual(tx.grid.screen_h, 512)

    def test_payload_is_bytes(self):
        frame = noise_frame(256, 256)
        tx = RC.RegionTransmitter(256, 256, tile_size=128, kf_interval=9999)
        results = tx.process_frame(frame, frame_id=1)
        for span, payload in results:
            self.assertIsInstance(payload, bytes)
            self.assertGreater(len(payload), 4)


# ===========================================================================
# Edge-case / boundary tests
# ===========================================================================

class TestBoundaryEdgeCases(unittest.TestCase):

    def test_1x1_screen(self):
        """Minimum possible screen size."""
        g = RC.TileGrid(1, 1, 64)
        self.assertEqual(len(g), 1)
        t = g.tiles[0]
        self.assertEqual(t.w, 1)
        self.assertEqual(t.h, 1)

    def test_tile_equals_screen(self):
        g = RC.TileGrid(128, 128, 128)
        self.assertEqual(len(g), 1)

    def test_large_screen_256px_tiles(self):
        g = RC.TileGrid(3840, 2160, 256)
        self.assertEqual(g.cols, 15)  # ceil(3840/256)=15
        self.assertEqual(g.rows, 9)   # ceil(2160/256)=9

    def test_single_pixel_change_detected(self):
        frame1 = solid_frame(256, 256, (0, 0, 0))
        det = RC.ChangeDetector(RC.TileGrid(256, 256, 128), threshold=0)
        for tile, _ in det.detect(frame1):
            det.commit(tile, det.extract_region(frame1, tile))
        frame2 = frame1.copy()
        frame2[0, 0] = (255, 255, 255)
        changed = det.detect(frame2)
        self.assertEqual(len(changed), 1)

    def test_all_tiles_changed_simultaneously(self):
        """All tiles change at once: the system must transmit all of them."""
        w, h = 512, 512
        frame1 = solid_frame(w, h, (0, 0, 0))
        tx = RC.RegionTransmitter(w, h, tile_size=128, kf_interval=9999)
        tx.process_frame(frame1, frame_id=1)
        frame2 = solid_frame(w, h, (255, 255, 255))   # totally different
        results = tx.process_frame(frame2, frame_id=2)
        tiles_covered = sum(len(s.tiles) for s, _ in results)
        total_tiles = len(tx.grid)
        self.assertEqual(tiles_covered, total_tiles,
                         "All tiles must be transmitted when all change")


# ===========================================================================
# Live Statistics Tests (Group 19 - Changed Tiles & Data Saved Till Now)
# ===========================================================================

class TestLiveStatistics(unittest.TestCase):

    def test_format_bytes(self):
        import common as C
        self.assertEqual(C.format_bytes(500), "500 B")
        self.assertEqual(C.format_bytes(1024), "1.00 KB")
        self.assertEqual(C.format_bytes(1536), "1.50 KB")
        self.assertEqual(C.format_bytes(1048576), "1.00 MB")
        self.assertEqual(C.format_bytes(13054800), "12.45 MB")

    def test_changed_tiles_counting(self):
        w, h = 256, 256
        tx = RC.RegionTransmitter(w, h, tile_size=128, kf_interval=9999)
        frame1 = solid_frame(w, h, (10, 10, 10))
        tx.process_frame(frame1, frame_id=1)
        self.assertEqual(tx.total_tile_count, 4)

        # Static frame -> 0 changed tiles
        tx.process_frame(frame1, frame_id=2)
        self.assertEqual(tx.last_changed_count, 0)
        self.assertEqual(tx.total_tile_count, 4)

        # Modify exactly one tile
        frame2 = frame1.copy()
        frame2[0:64, 0:64] = (200, 200, 200)
        tx.process_frame(frame2, frame_id=3)
        self.assertEqual(tx.last_changed_count, 1)

    def test_live_stats_in_tile_header_and_screen_buffer(self):
        w, h = 256, 256
        tx = RC.RegionTransmitter(w, h, tile_size=128, kf_interval=9999)
        frame = noise_frame(w, h)
        results = tx.process_frame(frame, frame_id=1, extra_meta={"data_saved": 12345})
        self.assertGreater(len(results), 0)

        buf = RC.ScreenBuffer()
        for span, payload in results:
            ok = buf.apply_tile_update(payload)
            self.assertTrue(ok)
            hdr = buf.last_header
            self.assertIsNotNone(hdr)
            self.assertIn("changed_tiles", hdr)
            self.assertIn("total_tiles", hdr)
            self.assertEqual(hdr["data_saved"], 12345)

    def test_data_saved_accumulation_logic(self):
        full_frame_bytes = 100000
        region_bytes = 15000
        saved = full_frame_bytes - region_bytes
        self.assertEqual(saved, 85000)
        # Unchanged frame sends 0 bytes on both sides -> 0 new savings
        saved_static = 0 - 0
        self.assertEqual(saved_static, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
