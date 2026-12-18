"""
benchmark.py  -  Implementation 1: Region-Based Screen Transmission Benchmark

Compares the existing full-frame approach (A) against the new region-based
approach (B) across five synthetic workloads without requiring a live network.

Usage:
    python benchmark.py [--frames N] [--tile-size T]

Output:
    benchmark_results.txt  (also printed to stdout)
"""

import argparse
import io
import json
import math
import os
import sys
import time
import zlib

import numpy as np
from PIL import Image

import region_coder as RC

# Optional: SSIM via scikit-image
try:
    from skimage.metrics import structural_similarity as _ssim
    HAS_SSIM = True
except ImportError:
    HAS_SSIM = False

# CPU monitoring (optional)
try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

SCREEN_W = 1920
SCREEN_H = 1080
JPEG_QUALITY_FULL = 75   # matches adaptation level 4 in the existing system
TILE_SIZE = 128


# ===========================================================================
# Synthetic workload generators
# ===========================================================================

def workload_static(n_frames, w=SCREEN_W, h=SCREEN_H):
    """All frames identical - completely static desktop."""
    frame = np.random.randint(50, 150, (h, w, 3), dtype=np.uint8)
    return [frame] * n_frames


def workload_small_edit(n_frames, w=SCREEN_W, h=SCREEN_H):
    """Base frame with small region changing (text cursor blink / small edit)."""
    base = np.random.randint(200, 240, (h, w, 3), dtype=np.uint8)
    frames = []
    for i in range(n_frames):
        f = base.copy()
        # Toggle a small ~80x20 region every other frame (blinking cursor)
        if i % 2 == 0:
            f[300:320, 400:480] = 30  # dark cursor
        frames.append(f)
    return frames


def workload_scroll(n_frames, w=SCREEN_W, h=SCREEN_H):
    """Content scrolling - shifts rows by 4px each frame."""
    base = np.zeros((h + 4 * n_frames, w, 3), dtype=np.uint8)
    # Random stripes to simulate text-like content
    rng = np.random.default_rng(7)
    for row in range(0, base.shape[0], 20):
        col_colour = rng.integers(0, 255, (3,), dtype=np.uint8)
        base[row:row+15, :] = col_colour
    frames = []
    for i in range(n_frames):
        offset = i * 4
        frames.append(base[offset:offset+h, :].copy())
    return frames


def workload_window_switch(n_frames, w=SCREEN_W, h=SCREEN_H):
    """Switch between two completely different screens every 30 frames."""
    screen_a = np.random.randint(0, 128, (h, w, 3), dtype=np.uint8)
    screen_b = np.random.randint(128, 256, (h, w, 3), dtype=np.uint8)
    frames = []
    for i in range(n_frames):
        frames.append((screen_a if (i // 30) % 2 == 0 else screen_b).copy())
    return frames


def workload_high_activity(n_frames, w=SCREEN_W, h=SCREEN_H):
    """Constantly changing content (video playback / animation)."""
    rng = np.random.default_rng(99)
    base = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
    frames = []
    for i in range(n_frames):
        noise = rng.integers(-20, 21, (h, w, 3), dtype=np.int16)
        f = np.clip(base.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        frames.append(f)
    return frames


WORKLOADS = [
    ("1. Static desktop",            workload_static),
    ("2. Small text editor changes",  workload_small_edit),
    ("3. Scrolling content",          workload_scroll),
    ("4. Window switch",              workload_window_switch),
    ("5. High-activity (video-like)", workload_high_activity),
]


# ===========================================================================
# Benchmark runners
# ===========================================================================

def _jpeg_encode(arr: np.ndarray, quality: int) -> bytes:
    img = Image.fromarray(arr, "RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def run_full_frame(frames, quality=JPEG_QUALITY_FULL):
    """Simulate the existing full-frame FRAME message transmission."""
    total_bytes    = 0
    encoded_frames = 0
    unchanged      = 0
    encode_times   = []
    last_crc       = None

    for frame in frames:
        t0 = time.perf_counter()
        data = _jpeg_encode(frame, quality)
        encode_times.append(time.perf_counter() - t0)
        crc = zlib.crc32(data)
        if crc == last_crc:
            unchanged += 1
            continue
        # Wire: 5-byte header (type 1B + len 4B) + 4-byte seq + JPEG
        wire = 5 + 4 + len(data)
        total_bytes += wire
        encoded_frames += 1
        last_crc = crc

    n = len(frames)
    avg_enc   = sum(encode_times) / max(len(encode_times), 1)
    avg_kbps  = (total_bytes * 8 / 1000) / max(n, 1)   # per-frame average kbit
    return {
        "approach":         "A: Full-frame (existing)",
        "total_bytes":      total_bytes,
        "avg_kbps_per_fr":  avg_kbps,
        "total_frames":     n,
        "encoded_frames":   encoded_frames,
        "unchanged_frames": unchanged,
        "avg_encode_ms":    avg_enc * 1000,
        "regions_sent":     encoded_frames,   # 1 region = whole screen
    }


def run_region_based(frames, tile_size=TILE_SIZE, quality=JPEG_QUALITY_FULL):
    """Simulate the new region-based TILE_UPDATE transmission."""
    tx = RC.RegionTransmitter(
        screen_w=SCREEN_W, screen_h=SCREEN_H,
        tile_size=tile_size,
        kf_interval=300,
        global_cap=quality,
    )

    total_bytes     = 0
    total_regions   = 0
    unchanged_frames = 0
    encode_times    = []

    for i, frame in enumerate(frames):
        t0 = time.perf_counter()
        results = tx.process_frame(frame, frame_id=i + 1)
        encode_times.append(time.perf_counter() - t0)

        if not results:
            unchanged_frames += 1
            continue

        for span, payload in results:
            # Wire: 5-byte protocol header (type 1B + len 4B) + payload
            total_bytes += 5 + len(payload)
            total_regions += 1

    n = len(frames)
    avg_enc  = sum(encode_times) / max(len(encode_times), 1)
    avg_kbps = (total_bytes * 8 / 1000) / max(n, 1)
    return {
        "approach":         "B: Region-based (new)",
        "total_bytes":      total_bytes,
        "avg_kbps_per_fr":  avg_kbps,
        "total_frames":     n,
        "encoded_frames":   n - unchanged_frames,
        "unchanged_frames": unchanged_frames,
        "avg_encode_ms":    avg_enc * 1000,
        "regions_sent":     total_regions,
    }


def compute_ssim_sample(frames_a, frames_b, tile_size=TILE_SIZE, max_samples=5):
    """Compute mean SSIM between original frames and decoded-region reconstructions."""
    if not HAS_SSIM:
        return None
    scores = []
    step = max(1, len(frames_a) // max_samples)
    buf = RC.ScreenBuffer()
    tx  = RC.RegionTransmitter(SCREEN_W, SCREEN_H, tile_size=tile_size, kf_interval=9999)

    for i, (fa, fb) in enumerate(zip(frames_a, frames_b)):
        results = tx.process_frame(fb, frame_id=i + 1)
        for _, payload in results:
            buf.apply_tile_update(payload)
        if i % step == 0:
            snap = buf.get_snapshot()
            if snap is not None:
                orig = Image.fromarray(fa).resize(snap.size, Image.Resampling.BILINEAR)
                orig_np = np.array(orig)
                snap_np = np.array(snap)
                s = _ssim(orig_np, snap_np, channel_axis=2,
                          data_range=255)
                scores.append(s)
    return sum(scores) / len(scores) if scores else None


# ===========================================================================
# Reporting
# ===========================================================================

def format_bytes(b):
    if b < 1024:
        return f"{b} B"
    if b < 1024**2:
        return f"{b/1024:.1f} KB"
    return f"{b/1024**2:.2f} MB"


def print_table(results_a, results_b, ssim_score, workload_name, out):
    keys = [
        ("total_bytes",       "Total bytes sent",      format_bytes),
        ("avg_kbps_per_fr",   "Avg kbit per frame",    lambda x: f"{x:.2f} kbit"),
        ("total_frames",      "Total captured frames", str),
        ("encoded_frames",    "Frames transmitted",    str),
        ("unchanged_frames",  "Unchanged (skipped)",   str),
        ("avg_encode_ms",     "Avg encode time",       lambda x: f"{x:.2f} ms"),
        ("regions_sent",      "Regions/messages sent", str),
    ]
    line = lambda s="": out.append(s)
    line(f"\n{'='*70}")
    line(f"  Workload: {workload_name}")
    line(f"{'='*70}")
    line(f"{'Metric':<30} {'A: Full-frame':>18} {'B: Region-based':>18}  {'Change':>10}")
    line("-" * 70)
    for key, label, fmt in keys:
        va = results_a[key]
        vb = results_b[key]
        sa, sb = fmt(va), fmt(vb)
        if isinstance(va, (int, float)) and va != 0:
            pct = (vb - va) / abs(va) * 100
            chg = f"{pct:+.1f}%"
        else:
            chg = "N/A"
        line(f"  {label:<28} {sa:>18} {sb:>18}  {chg:>10}")
    if ssim_score is not None:
        line(f"\n  SSIM (region vs. original): {ssim_score:.4f}  (1.0 = perfect)")
    elif not HAS_SSIM:
        line("\n  SSIM: scikit-image not installed; skipped")
    saving = results_a["total_bytes"] - results_b["total_bytes"]
    if saving > 0:
        pct = saving / results_a["total_bytes"] * 100
        line(f"\n  ** Region mode saves {format_bytes(saving)} ({pct:.1f}%) in this workload **")
    elif saving < 0:
        line(f"\n  Region mode uses {format_bytes(-saving)} MORE than full-frame in this workload")
    else:
        line("  No byte difference")
    line()


# ===========================================================================
# Main
# ===========================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Benchmark region-based vs full-frame screen transmission")
    parser.add_argument("--frames",    type=int, default=120,
                        help="Number of frames per workload (default 120)")
    parser.add_argument("--tile-size", type=int, default=TILE_SIZE,
                        choices=[64, 128, 256],
                        help="Tile size for region mode (default 128)")
    parser.add_argument("--quality",   type=int, default=JPEG_QUALITY_FULL,
                        help="JPEG quality for both modes (default 75)")
    parser.add_argument("--no-ssim",   action="store_true",
                        help="Skip SSIM computation (faster)")
    parser.add_argument("--out", default="benchmark_results.txt",
                        help="Output file (default: benchmark_results.txt)")
    args = parser.parse_args()

    lines = []
    lines.append("=" * 70)
    lines.append("  Implementation 1: Region-Based Screen Transmission Benchmark")
    lines.append(f"  Frames per workload : {args.frames}")
    lines.append(f"  Screen resolution   : {SCREEN_W} x {SCREEN_H}")
    lines.append(f"  Tile size           : {args.tile_size} px")
    lines.append(f"  JPEG quality        : {args.quality}")
    lines.append(f"  SSIM evaluation     : {'disabled' if args.no_ssim else ('enabled' if HAS_SSIM else 'unavailable (no scikit-image)')}")
    lines.append("=" * 70)

    if HAS_PSUTIL:
        proc = psutil.Process()

    for name, gen in WORKLOADS:
        print(f"\nGenerating workload: {name} ...", flush=True)
        frames = gen(args.frames)

        cpu_before = proc.cpu_times().user if HAS_PSUTIL else 0

        print("  Running full-frame mode ...", flush=True)
        res_a = run_full_frame(frames, quality=args.quality)

        print("  Running region-based mode ...", flush=True)
        res_b = run_region_based(frames, tile_size=args.tile_size, quality=args.quality)

        cpu_after = proc.cpu_times().user if HAS_PSUTIL else 0
        if HAS_PSUTIL:
            lines.append(f"  CPU user time for both runs: {cpu_after - cpu_before:.2f} s")

        ssim_score = None
        if not args.no_ssim and HAS_SSIM:
            print("  Computing SSIM ...", flush=True)
            ssim_score = compute_ssim_sample(frames, frames, tile_size=args.tile_size)

        print_table(res_a, res_b, ssim_score, name, lines)

    report = "\n".join(lines)
    print("\n" + report)

    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), args.out)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    print(f"\nResults written to: {out_path}")


if __name__ == "__main__":
    main()
