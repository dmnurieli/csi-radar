#!/usr/bin/env python3
"""2D top-down Wi-Fi CSI body radar.

Reads CSI_DATA CSV lines from the ESP32-S2 firmware over USB serial
(or a replay file, or a built-in simulator) and renders a classic
green-sweep radar. Dots represent MOTION in the board's sensing zone,
not access points. One ESP32-S2 is one zone: this is presence/motion
intensity, not a multi-person X/Y map.

The firmware is standalone SoftAP (SSID CSI-RADAR, password csiradar1).
It never joins a home network and there is no WIFI console command.
Join CSI-RADAR from a phone, then launch this viewer over USB.

Usage:
  python radar.py --sim
  python radar.py --sim --headless --seconds 3
  python radar.py --port /dev/cu.usbmodemXXXX
  python radar.py --replay capture.txt
"""
from __future__ import annotations

import argparse
import csv
import io
import math
import os
import random
import sys
import time
from collections import deque
from typing import Iterator, Optional

import numpy as np

# ---------------------------------------------------------------------------
# CSI parsing
# ---------------------------------------------------------------------------

# Official csi_recv_router header for ESP32 / S2 / C3 / S3 (not C5/C6).
HEADER_FIELDS = [
    "type", "id", "mac", "rssi", "rate", "sig_mode", "mcs", "bandwidth",
    "smoothing", "not_sounding", "aggregation", "stbc", "fec_coding", "sgi",
    "noise_floor", "ampdu_cnt", "channel", "secondary_channel",
    "local_timestamp", "ant", "sig_len", "rx_format", "len", "first_word",
    "data",
]


def _parse_iq_list(raw: str) -> Optional[np.ndarray]:
    raw = raw.strip()
    if raw.startswith('"') and raw.endswith('"'):
        raw = raw[1:-1]
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if not raw.strip():
        return None
    try:
        vals = np.fromstring(raw, sep=",", dtype=np.float64)
    except ValueError:
        return None
    if vals.size < 8:
        return None
    return vals


def parse_csi_line(line: str) -> Optional[dict]:
    """Parse one CSI_DATA CSV line into amplitude + metadata.

    Imaginary/real pairs follow the official esp-csi README (I first, then Q
    is actually documented as imaginary then real). Amplitude = hypot(I, Q).
    """
    line = line.strip()
    if not line or not line.startswith("CSI_DATA"):
        return None
    # csv handles the quoted data field that contains commas
    try:
        row = next(csv.reader(io.StringIO(line)))
    except Exception:
        return None
    if len(row) < 5:
        return None
    # Last field is the I/Q data array; everything before is metadata.
    data_raw = row[-1]
    iq = _parse_iq_list(data_raw)
    if iq is None:
        return None
    # If first_word is invalid, the first pair can be junk — drop it.
    first_word_invalid = False
    if len(row) >= 2:
        try:
            first_word_invalid = int(row[-2]) == 1
        except ValueError:
            pass
    if first_word_invalid and iq.size >= 4:
        iq = iq[2:]
    if iq.size % 2 == 1:
        iq = iq[:-1]
    imag = iq[0::2]
    real = iq[1::2]
    amp = np.hypot(imag, real)
    # Guard/DC bins are often 0; keep them as NaN so they don't dominate.
    amp = np.where(amp > 0, amp, np.nan)
    if np.count_nonzero(np.isfinite(amp)) < 8:
        return None

    def _field(idx: int, default=None, typ=str):
        if idx >= len(row):
            return default
        try:
            return typ(row[idx])
        except (TypeError, ValueError):
            return default

    # Indices match HEADER_FIELDS. Type=0, id=1, mac=2, rssi=3, ...
    return {
        "seq": _field(1, 0, int),
        "mac": _field(2, ""),
        "rssi": _field(3, None, int),
        "channel": _field(16, None, int),
        "timestamp": _field(18, None, int),
        "amp": amp,
        "raw_line": line,
    }


# ---------------------------------------------------------------------------
# Motion metric
# ---------------------------------------------------------------------------

class MotionDetector:
    """Empty-room baseline + short-term variance -> a 0..1 motion score."""

    def __init__(self, calib_seconds: float = 8.0, window: int = 40):
        self.calib_seconds = calib_seconds
        self.window = window
        self.amps: deque[np.ndarray] = deque(maxlen=window)
        self.calib_samples: list[np.ndarray] = []
        self.baseline: Optional[np.ndarray] = None
        self.t0: Optional[float] = None
        self.calibrated = False
        self.score = 0.0          # smoothed raw metric
        self.intensity = 0.0      # 0..1 after calibration
        self.packets = 0
        self.rssi: Optional[int] = None
        self.mac = ""
        self.channel: Optional[int] = None
        self.pps = 0.0
        self._pkt_times: deque[float] = deque(maxlen=80)
        # Adaptive scale, filled after calibration from baseline residual.
        self._scale = 0.02

    @staticmethod
    def _normalize(amp: np.ndarray) -> np.ndarray:
        mu = np.nanmean(amp)
        if not np.isfinite(mu) or mu < 1e-6:
            return amp
        out = amp / mu
        return np.nan_to_num(out, nan=0.0)

    @staticmethod
    def _match(a: np.ndarray, n: int) -> np.ndarray:
        if a.size == n:
            return a
        if a.size > n:
            return a[:n]
        out = np.zeros(n, dtype=np.float64)
        out[: a.size] = a
        return out

    def push(self, parsed: dict, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        amp = self._normalize(parsed["amp"])
        self.packets += 1
        self.rssi = parsed.get("rssi", self.rssi)
        self.mac = parsed.get("mac", self.mac) or self.mac
        self.channel = parsed.get("channel", self.channel)
        self._pkt_times.append(now)
        if len(self._pkt_times) >= 2:
            dt = self._pkt_times[-1] - self._pkt_times[0]
            if dt > 0:
                self.pps = (len(self._pkt_times) - 1) / dt

        if not self.calibrated:
            if self.t0 is None:
                self.t0 = now
            self.calib_samples.append(amp)
            elapsed = now - self.t0
            if elapsed >= self.calib_seconds and len(self.calib_samples) >= 15:
                n = int(np.median([s.size for s in self.calib_samples]))
                stacked = np.stack([self._match(s, n) for s in self.calib_samples])
                self.baseline = stacked.mean(axis=0)
                residual = stacked - self.baseline
                rms = float(np.sqrt(np.mean(residual * residual)))
                self._scale = max(rms * 6.0, 0.01)
                self.calibrated = True
                self.amps.clear()
            return

        assert self.baseline is not None
        amp = self._match(amp, self.baseline.size)
        self.amps.append(amp)
        dev = float(np.mean((amp - self.baseline) ** 2))
        if len(self.amps) >= 5:
            var = float(np.mean(np.var(np.stack(self.amps), axis=0)))
        else:
            var = 0.0
        raw = 0.35 * dev + 0.65 * var
        self.score = 0.72 * self.score + 0.28 * raw
        # Map into 0..1 with a soft knee. Quiet rooms stay near 0.
        self.intensity = float(1.0 - math.exp(-self.score / self._scale))

    @property
    def calib_progress(self) -> float:
        if self.calibrated or self.t0 is None:
            return 1.0 if self.calibrated else 0.0
        return min(1.0, (time.time() - self.t0) / max(self.calib_seconds, 0.1))


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------

def iter_serial(port: str, baud: int) -> Iterator[str]:
    import serial  # pyserial
    print(f"Opening {port} @ {baud} (baud is ignored on USB CDC)", flush=True)
    print("Firmware is standalone SoftAP SSID=CSI-RADAR password=csiradar1 — join it from a phone.", flush=True)
    print("The board never joins your home Wi-Fi. No WIFI command is needed.", flush=True)
    with serial.Serial(port, baud, timeout=1) as ser:
        # Give the CDC interface a moment after open (DTR can reset the S2).
        try:
            ser.dtr = True
            ser.rts = False
        except Exception:
            pass
        time.sleep(0.3)
        ser.reset_input_buffer()
        buf = b""
        while True:
            chunk = ser.read(4096)
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    yield line.decode("utf-8", errors="replace")
                except Exception:
                    continue


def iter_replay(path: str, realtime: bool = True, rate_hz: float = 50.0) -> Iterator[str]:
    period = 1.0 / max(rate_hz, 1.0)
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            yield line
            if realtime:
                time.sleep(period)


def _synthetic_amp(n_sc: int, t: float, motion: float) -> np.ndarray:
    """Stable multipath shape + a motion-dependent perturbation."""
    k = np.arange(n_sc, dtype=np.float64)
    base = 18.0 + 6.0 * np.sin(k / 5.5) + 2.0 * np.cos(k / 2.3)
    # Slow drift (air / gain), always present and small.
    base = base + 0.15 * np.sin(2 * math.pi * 0.07 * t + k / 8.0)
    if motion > 0:
        # A few subcarrier groups sway — typical of a body moving in the path.
        sway = (
            motion * 5.0 * np.sin(2 * math.pi * 1.7 * t + k / 4.0)
            + motion * 3.0 * np.sin(2 * math.pi * 3.1 * t + k / 2.2)
            + motion * 2.0 * np.cos(2 * math.pi * 0.9 * t + k / 7.0)
        )
        base = base + sway
    # Tiny noise so a still room isn't mathematically frozen.
    base = base + np.random.normal(0.0, 0.12, size=n_sc)
    return np.clip(base, 0.5, None)


def _amp_to_csi_line(seq: int, amp: np.ndarray, rssi: int, t_us: int) -> str:
    # Convert amplitude to a plausible I/Q pair (phase slowly rotating).
    phase = 0.4 * np.sin(seq / 40.0) + np.linspace(0, 1.3, amp.size)
    imag = np.rint(amp * np.sin(phase)).astype(int)
    real = np.rint(amp * np.cos(phase)).astype(int)
    iq = np.empty(amp.size * 2, dtype=int)
    iq[0::2] = imag
    iq[1::2] = real
    data = "[" + ",".join(str(int(x)) for x in iq) + "]"
    # Pad unused metadata with reasonable S2-looking values.
    return (
        f'CSI_DATA,{seq},aa:bb:cc:dd:ee:ff,{rssi},11,1,6,1,0,1,0,1,0,0,-93,0,'
        f'6,0,{t_us},0,67,1,{iq.size},0,"{data}"'
    )


def motion_profile(t: float, calib: float) -> float:
    """0 during calibration, then quiet / walk cycles."""
    if t < calib:
        return 0.0
    u = t - calib
    cycle = 12.0
    phase = u % cycle
    if 3.0 <= phase < 6.5:
        # walk in
        return 0.55 + 0.45 * math.sin(math.pi * (phase - 3.0) / 3.5)
    if 8.0 <= phase < 11.0:
        return 0.35 + 0.4 * math.sin(math.pi * (phase - 8.0) / 3.0)
    return 0.0


def iter_sim(calib_seconds: float, rate_hz: float = 50.0) -> Iterator[str]:
    period = 1.0 / rate_hz
    n_sc = 52
    seq = 0
    t0 = time.perf_counter()
    while True:
        t = time.perf_counter() - t0
        motion = motion_profile(t, calib_seconds)
        amp = _synthetic_amp(n_sc, t, motion)
        rssi = -42 - int(2 * motion) + random.randint(-1, 1)
        yield _amp_to_csi_line(seq, amp, rssi, int(t * 1e6))
        seq += 1
        # Keep roughly real-time; if we're behind, skip the sleep.
        target = t0 + seq * period
        remaining = target - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)


def autodetect_port() -> Optional[str]:
    import glob
    ports = [p for p in sorted(glob.glob("/dev/cu.usbmodem*")) if "blackmagic" not in p]
    if ports:
        return ports[0]
    # Linux fallback (in case this is ever run off the Mac).
    ports = sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
    return ports[0] if ports else None


# ---------------------------------------------------------------------------
# Radar renderer
# ---------------------------------------------------------------------------

BG = (4, 10, 6)
GREEN = (40, 220, 90)
GREEN_DIM = (20, 90, 40)
GREEN_GRID = (16, 70, 32)
GREEN_TEXT = (160, 255, 180)
RED = (255, 48, 36)
RED_GLOW = (255, 80, 50)
AMBER = (240, 190, 50)
WHITE = (230, 255, 230)


def _ensure_pygame(headless: bool):
    if headless:
        os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
        os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    import pygame
    pygame.init()
    pygame.display.set_caption("CSI body radar")
    return pygame


class RadarView:
    def __init__(self, pygame_mod, size: int = 760, headless: bool = False):
        self.pg = pygame_mod
        self.size = size
        flags = 0
        self.screen = pygame_mod.display.set_mode((size, size), flags)
        self.clock = pygame_mod.time.Clock()
        self.cx = size // 2
        self.cy = size // 2
        self.radius = int(size * 0.40)
        self.sweep = 0.0  # radians
        self.font = pygame_mod.font.SysFont("menlo,consolas,monaco,monospace", 16)
        self.font_sm = pygame_mod.font.SysFont("menlo,consolas,monaco,monospace", 13)
        self.font_lg = pygame_mod.font.SysFont("menlo,consolas,monaco,monospace", 22, bold=True)
        # Fading sweep trail: a persistent surface we darken each frame.
        self.trail = pygame_mod.Surface((size, size), pygame_mod.SRCALPHA)
        # One primary blip + a short fading history so motion leaves a wake.
        self.history: deque[tuple[float, float, float]] = deque(maxlen=24)
        self.blip_angle = -math.pi / 4  # stable "bearing" for this single zone
        self.headless = headless

    def _to_xy(self, angle: float, r_frac: float) -> tuple[int, int]:
        r = self.radius * max(0.0, min(1.0, r_frac))
        x = self.cx + r * math.cos(angle)
        y = self.cy + r * math.sin(angle)
        return int(x), int(y)

    def _draw_grid(self, surf) -> None:
        pg = self.pg
        # rings at 25/50/75/100%
        for frac, label in ((0.25, ""), (0.5, ""), (0.75, ""), (1.0, "")):
            pg.draw.circle(surf, GREEN_GRID, (self.cx, self.cy), int(self.radius * frac), 1)
        pg.draw.line(surf, GREEN_GRID, (self.cx - self.radius, self.cy),
                     (self.cx + self.radius, self.cy), 1)
        pg.draw.line(surf, GREEN_GRID, (self.cx, self.cy - self.radius),
                     (self.cx, self.cy + self.radius), 1)
        # tick marks
        for i in range(8):
            a = i * math.pi / 4
            p1 = self._to_xy(a, 1.0)
            p2 = self._to_xy(a, 1.04)
            pg.draw.line(surf, GREEN_DIM, p1, p2, 2)

    def _draw_sweep(self, dt: float) -> None:
        pg = self.pg
        # Fade the trail toward black each frame.
        self.trail.fill((0, 0, 0, 18), special_flags=pg.BLEND_RGBA_SUB)
        speed = 1.35  # rad/s
        self.sweep = (self.sweep + speed * dt) % (2 * math.pi)
        # Wedge of the sweep on the trail surface.
        points = [(self.cx, self.cy)]
        span = 0.22
        for i in range(8):
            a = self.sweep - span * (1 - i / 7)
            points.append(self._to_xy(a, 1.0))
        if len(points) >= 3:
            pg.draw.polygon(self.trail, (30, 180, 70, 70), points)
        # Bright leading edge
        tip = self._to_xy(self.sweep, 1.0)
        pg.draw.line(self.trail, (90, 255, 120, 200), (self.cx, self.cy), tip, 2)

    def _draw_blips(self, intensity: float, calibrated: bool, dt: float) -> None:
        pg = self.pg
        if not calibrated or intensity < 0.04:
            # Still draw a faint residual so the scope doesn't look broken.
            if calibrated and intensity > 0.0:
                pass
            else:
                return
        # Radius: strong motion -> closer to center, as requested.
        r_frac = 0.78 - 0.55 * intensity
        # A little wander so the contact isn't a dead pixel, but stays in-sector.
        self.blip_angle += 0.15 * dt * (0.4 + intensity) * math.sin(time.time() * 0.7)
        # Keep it in a loose sector so it feels like one zone, not a tour.
        center = -math.pi / 4
        self.blip_angle = center + 0.35 * math.sin(time.time() * 0.35)
        self.history.append((self.blip_angle, r_frac, intensity))

        # Wake
        for i, (ang, rf, inten) in enumerate(self.history):
            fade = (i + 1) / max(1, len(self.history))
            x, y = self._to_xy(ang, rf)
            rad = int(3 + 10 * inten * fade)
            alpha = int(40 * fade * inten)
            glow = pg.Surface((rad * 4, rad * 4), pg.SRCALPHA)
            pg.draw.circle(glow, (*RED_GLOW, alpha), (rad * 2, rad * 2), rad * 2)
            self.screen.blit(glow, (x - rad * 2, y - rad * 2))

        # Primary contact
        x, y = self._to_xy(self.blip_angle, r_frac)
        rad = int(5 + 16 * intensity)
        glow = pg.Surface((rad * 6, rad * 6), pg.SRCALPHA)
        pg.draw.circle(glow, (255, 40, 30, int(50 + 80 * intensity)),
                       (rad * 3, rad * 3), rad * 3)
        self.screen.blit(glow, (x - rad * 3, y - rad * 3))
        pg.draw.circle(self.screen, RED, (x, y), max(3, rad // 2))
        pg.draw.circle(self.screen, WHITE, (x, y), max(3, rad // 2), 1)

        # A soft pulse ring on strong motion
        if intensity > 0.35:
            pulse = (math.sin(time.time() * 6) + 1) * 0.5
            pr = int(rad + 8 + 18 * pulse)
            pg.draw.circle(self.screen, (255, 60, 40), (x, y), pr, 1)

    def _hud(self, det: MotionDetector, source: str) -> None:
        pg = self.pg
        if not det.calibrated:
            state = f"CALIBRATING  {int(det.calib_progress * 100):3d}%"
            color = AMBER
        elif det.intensity >= 0.28:
            state = "MOTION"
            color = RED
        elif det.intensity >= 0.12:
            state = "STIR"
            color = AMBER
        else:
            state = "QUIET"
            color = GREEN

        title = self.font_lg.render("CSI BODY RADAR", True, GREEN_TEXT)
        self.screen.blit(title, (18, 14))
        st = self.font_lg.render(state, True, color)
        self.screen.blit(st, (self.size - st.get_width() - 18, 14))

        rssi = "--" if det.rssi is None else f"{det.rssi} dBm"
        ch = "--" if det.channel is None else str(det.channel)
        lines = [
            f"source   {source}",
            f"packets  {det.packets}   {det.pps:4.1f} Hz",
            f"ap mac   {det.mac or '--'}",
            f"rssi     {rssi}    ch {ch}",
            f"score    {det.score:.4f}   intensity {det.intensity:.2f}",
            "one board = one zone; dots are motion, not devices",
        ]
        y = self.size - 18 - 16 * len(lines)
        for i, text in enumerate(lines):
            img = self.font_sm.render(text, True, GREEN_TEXT if i < 5 else GREEN_DIM)
            self.screen.blit(img, (18, y + i * 16))

        # Intensity bar
        bx, by, bw, bh = self.size - 28, 60, 10, self.size - 160
        pg.draw.rect(self.screen, GREEN_GRID, (bx, by, bw, bh), 1)
        fill = int(bh * det.intensity)
        if fill:
            pg.draw.rect(self.screen, RED if det.intensity >= 0.28 else AMBER,
                         (bx + 1, by + bh - fill, bw - 2, fill))

        if not det.calibrated:
            msg = "Keep the room still — capturing empty-room baseline"
            img = self.font.render(msg, True, AMBER)
            self.screen.blit(img, (self.cx - img.get_width() // 2, self.cy - 10))

    def pump(self, det: MotionDetector, source: str, dt: float) -> bool:
        """Draw one frame. Returns False if the user quit."""
        pg = self.pg
        if not self.headless:
            for ev in pg.event.get():
                if ev.type == pg.QUIT:
                    return False
                if ev.type == pg.KEYDOWN and ev.key in (pg.K_ESCAPE, pg.K_q):
                    return False
        self.screen.fill(BG)
        self._draw_sweep(dt)
        self.screen.blit(self.trail, (0, 0))
        self._draw_grid(self.screen)
        self._draw_blips(det.intensity, det.calibrated, dt)
        # Crosshair / scope center
        pg.draw.circle(self.screen, GREEN, (self.cx, self.cy), 3)
        self._hud(det, source)
        pg.display.flip()
        return True


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="CSI body radar (motion, not routers)")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--sim", action="store_true", help="synthetic CSI (no hardware)")
    src.add_argument("--replay", metavar="FILE", help="replay a capture of CSI_DATA lines")
    ap.add_argument("--port", help="serial port (default: auto-detect /dev/cu.usbmodem*)")
    ap.add_argument("--baud", type=int, default=115200, help="serial baud (ignored on USB CDC)")
    ap.add_argument("--calib-seconds", type=float, default=8.0, help="empty-room baseline length")
    ap.add_argument("--headless", action="store_true", help="dummy video driver, for smoke tests")
    ap.add_argument("--seconds", type=float, default=0.0, help="exit after N seconds (0 = run forever)")
    ap.add_argument("--rate", type=float, default=50.0, help="sim / replay packet rate, Hz")
    ap.add_argument("--size", type=int, default=760, help="window size in pixels")
    args = ap.parse_args(argv)

    source_name = "sim"
    if args.sim:
        lines = iter_sim(args.calib_seconds, args.rate)
    elif args.replay:
        if not os.path.isfile(args.replay):
            print(f"replay file not found: {args.replay}", file=sys.stderr)
            return 2
        lines = iter_replay(args.replay, realtime=not args.headless, rate_hz=args.rate)
        source_name = f"replay:{os.path.basename(args.replay)}"
    else:
        port = args.port or autodetect_port()
        if not port:
            print("No serial port found. Plug the board in, or pass --port, or try --sim.",
                  file=sys.stderr)
            return 2
        lines = iter_serial(port, args.baud)
        source_name = port

    pygame = _ensure_pygame(args.headless)
    view = RadarView(pygame, size=args.size, headless=args.headless)
    det = MotionDetector(calib_seconds=args.calib_seconds)

    t_end = time.time() + args.seconds if args.seconds > 0 else None
    last = time.time()
    # Non-blocking-ish: for sim/replay the iterator already paces itself.
    # We still want a steady frame rate even if packets pause.
    running = True
    pending = None
    import select  # only used conceptually; serial is blocking in its iterator

    # Drive the iterator in a side thread so the GUI keeps sweeping if
    # the serial port goes quiet.
    import threading
    q: deque[str] = deque(maxlen=2000)
    stop = threading.Event()

    def reader():
        try:
            for line in lines:
                if stop.is_set():
                    break
                q.append(line)
        except Exception as exc:
            q.append(f"__ERROR__ {exc}")

    th = threading.Thread(target=reader, daemon=True)
    th.start()

    max_intensity = 0.0
    parsed_ok = 0
    try:
        while running:
            now = time.time()
            dt = min(0.05, max(0.0, now - last))
            last = now
            # Drain newly arrived lines
            while q:
                line = q.popleft()
                if line.startswith("__ERROR__"):
                    print(line, file=sys.stderr)
                    running = False
                    break
                parsed = parse_csi_line(line)
                if not parsed:
                    continue
                parsed_ok += 1
                det.push(parsed, now)
            if det.intensity > max_intensity:
                max_intensity = det.intensity
            running = view.pump(det, source_name, dt) and running
            view.clock.tick(60)
            if t_end is not None and now >= t_end:
                break
    except KeyboardInterrupt:
        running = False
    finally:
        stop.set()
        pygame.quit()

    print(
        f"done: packets={det.packets} parsed={parsed_ok} "
        f"calibrated={det.calibrated} max_intensity={max_intensity:.3f} "
        f"final_intensity={det.intensity:.3f} pps={det.pps:.1f}",
        flush=True,
    )
    # Headless smoke test: we must have parsed some CSI and drawn frames.
    if args.headless and parsed_ok < 5:
        print("headless test failed: too few CSI lines parsed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
