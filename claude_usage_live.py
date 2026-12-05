#!/usr/bin/env python3
"""
claude_usage_live.py — dashboard terminal live untuk pemakaian token/credit Claude Code.

Sumber data: log lokal Claude Code (~/.claude/projects/**/*.jsonl). Setiap respons
model menyimpan `message.usage` (input, output, cache write 5m/1h, cache read).
Biaya dihitung sebagai *ekuivalen harga API* (USD) — bila Anda memakai langganan
Pro/Max, angka ini estimasi nilai pemakaian, bukan tagihan.

Pemakaian:
  python3 claude_usage_live.py              # live, refresh tiap 2 detik
  python3 claude_usage_live.py -i 5         # refresh tiap 5 detik
  python3 claude_usage_live.py --once       # cetak sekali lalu keluar
  python3 claude_usage_live.py --days 30    # baca log 30 hari terakhir (default 7)
Tombol: q = keluar.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import sys
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ----------------------------------------------------------------------------
# Harga per 1 juta token (USD): input, output, cache write 5m, cache write 1h, cache read
# Sumber: daftar harga Anthropic API (cache 2026-11). Ubah di sini bila berubah.
# ----------------------------------------------------------------------------
PRICES: dict[str, tuple[float, float, float, float, float]] = {
    "claude-fable-5-2":   (8.00, 40.00, 10.00, 16.00, 0.20),
    "claude-mythos-5-2":  (8.00, 40.00, 10.00, 16.00, 0.20),
    "claude-fable-5-1":   (10.00, 50.00, 12.50, 20.00, 0.25),
    "claude-mythos-5-1":  (10.00, 50.00, 12.50, 20.00, 0.25),
    "claude-fable-5":     (10.00, 50.00, 12.50, 20.00, 1.00),
    "claude-mythos-5":    (10.00, 50.00, 12.50, 20.00, 1.00),
    "claude-opus-5-5":    (4.00, 20.00, 5.00, 8.00, 0.20),
    "claude-opus-5":      (5.00, 25.00, 6.25, 10.00, 0.50),
    "claude-opus-4-8":    (5.00, 25.00, 6.25, 10.00, 0.50),
    "claude-opus-4-7":    (5.00, 25.00, 6.25, 10.00, 0.50),
    "claude-opus-4-6":    (5.00, 25.00, 6.25, 10.00, 0.50),
    "claude-opus-4-5":    (5.00, 25.00, 6.25, 10.00, 0.50),
    "claude-opus-4-1":    (15.00, 75.00, 18.75, 30.00, 1.50),
    "claude-opus-4":      (15.00, 75.00, 18.75, 30.00, 1.50),
    "claude-sonnet-5-5":  (2.00, 10.00, 2.50, 4.00, 0.10),
    "claude-sonnet-5":    (2.00, 10.00, 2.50, 4.00, 0.20),
    "claude-sonnet-4":    (3.00, 15.00, 3.75, 6.00, 0.30),   # 4, 4.5, 4.6
    "claude-haiku-5-5":   (0.10, 0.50, 0.125, 0.20, 0.01),   # prompt <=100K
    "claude-haiku-4-5":   (1.00, 5.00, 1.25, 2.00, 0.10),
    "claude-3-5-haiku":   (0.80, 4.00, 1.00, 1.60, 0.08),
}
HAIKU55_LONG = (0.50, 2.50, 0.625, 1.00, 0.05)  # prompt >100K
FAST_MULT = 2.0  # speed="fast" (Opus 5.5 / Fable 5.2): 2x harga standar


def price_for(model: str) -> tuple[float, float, float, float, float] | None:
    # cocokkan prefix terpanjang (mis. "claude-opus-5-5" sebelum "claude-opus-5")
    best = None
    for key in PRICES:
        if model.startswith(key) and (best is None or len(key) > len(best)):
            best = key
    return PRICES[best] if best else None


@dataclass
class Rec:
    ts: datetime
    model: str
    project: str
    inp: int
    out: int
    cw5: int
    cw1h: int
    cr: int
    cost: float
    priced: bool

    @property
    def total(self) -> int:
        return self.inp + self.out + self.cw5 + self.cw1h + self.cr


def compute_cost(model: str, u: dict) -> tuple[float, bool]:
    p = price_for(model)
    if p is None:
        return 0.0, False
    inp = u.get("input_tokens", 0) or 0
    out = u.get("output_tokens", 0) or 0
    cr = u.get("cache_read_input_tokens", 0) or 0
    cc = u.get("cache_creation") or {}
    cw5 = cc.get("ephemeral_5m_input_tokens")
    cw1h = cc.get("ephemeral_1h_input_tokens")
    if cw5 is None and cw1h is None:
        cw5, cw1h = u.get("cache_creation_input_tokens", 0) or 0, 0
    cw5, cw1h = cw5 or 0, cw1h or 0
    if model.startswith("claude-haiku-5-5") and inp + cr + cw5 + cw1h > 100_000:
        p = HAIKU55_LONG
    c = (inp * p[0] + out * p[1] + cw5 * p[2] + cw1h * p[3] + cr * p[4]) / 1e6
    if u.get("speed") == "fast":
        c *= FAST_MULT
    return c, True


def project_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root).parts[0]
    # folder proyek = path cwd dengan "/" diganti "-"; tampilkan bagian akhirnya saja
    for marker in ("-Documents-gobimbel-", "-Documents-", "-home-"):
        if marker in rel:
            rel = rel.split(marker, 1)[1]
            break
    return rel.lstrip("-") or "~"


class Collector:
    """Membaca file jsonl secara incremental (hanya baris baru sejak pembacaan terakhir)."""

    def __init__(self, roots: list[Path], days: int):
        self.roots = roots
        self.since = datetime.now(timezone.utc) - timedelta(days=days)
        self.offsets: dict[Path, int] = {}
        self.seen: set[str] = set()
        self.recs: list[Rec] = []
        self.unpriced: set[str] = set()

    def poll(self, paths: set[Path] | None = None) -> int:
        """Baca baris baru. `paths` = hanya file tertentu (dari inotify); None = scan semua."""
        added = 0
        if paths is None:
            for root in self.roots:
                for f in root.rglob("*.jsonl"):
                    added += self._read(f, root)
        else:
            for f in paths:
                root = next((r for r in self.roots if f.is_relative_to(r)), None)
                if root is not None:
                    added += self._read(f, root)
        if added:
            self.recs.sort(key=lambda r: r.ts)
        return added

    def _read(self, f: Path, root: Path) -> int:
        try:
            st = f.stat()
        except OSError:
            return 0
        if st.st_mtime < self.since.timestamp():
            return 0
        off = self.offsets.get(f, 0)
        if st.st_size < off:  # file dipotong/ditulis ulang
            off = 0
        if st.st_size == off:
            return 0
        try:
            with f.open("rb") as fh:
                fh.seek(off)
                data = fh.read()
        except OSError:
            return 0
        # simpan offset hanya sampai baris lengkap terakhir
        end = data.rfind(b"\n") + 1
        self.offsets[f] = off + end
        proj = project_name(f, root)
        return sum(self._parse(line, proj) for line in data[:end].splitlines())

    def _parse(self, line: bytes, proj: str) -> int:
        if b'"usage"' not in line:
            return 0
        try:
            d = json.loads(line)
        except ValueError:
            return 0
        m = d.get("message")
        if not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
            return 0
        model = m.get("model") or "?"
        if model == "<synthetic>":
            return 0
        # satu respons ditulis sebagai beberapa baris (per content block) dgn usage sama
        key = f"{m.get('id')}:{d.get('requestId')}"
        if key in self.seen:
            return 0
        self.seen.add(key)
        try:
            ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            return 0
        if ts < self.since:
            return 0
        u = m["usage"]
        cost, priced = compute_cost(model, u)
        if not priced:
            self.unpriced.add(model)
        cc = u.get("cache_creation") or {}
        cw1h = cc.get("ephemeral_1h_input_tokens") or 0
        cw5 = (u.get("cache_creation_input_tokens") or 0) - cw1h
        self.recs.append(Rec(
            ts=ts, model=model, project=proj,
            inp=u.get("input_tokens") or 0, out=u.get("output_tokens") or 0,
            cw5=max(cw5, 0), cw1h=cw1h, cr=u.get("cache_read_input_tokens") or 0,
            cost=cost, priced=priced,
        ))
        return 1


class Watcher:
    """Pantau folder log dengan inotify (Linux) via ctypes, tanpa library tambahan.
    Memberi tahu file .jsonl mana yang berubah begitu kernel melaporkan penulisan."""

    IN_MODIFY, IN_CLOSE_WRITE, IN_MOVED_TO, IN_CREATE = 0x2, 0x8, 0x80, 0x100
    IN_Q_OVERFLOW, IN_ISDIR, IN_NONBLOCK = 0x4000, 0x40000000, 0o4000
    MASK = IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE

    def __init__(self, roots: list[Path]):
        import ctypes
        import ctypes.util

        self.libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        self.fd = self.libc.inotify_init1(self.IN_NONBLOCK)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 gagal")
        self.dirs: dict[int, Path] = {}
        for root in roots:
            self._watch_tree(root)

    def _watch(self, d: Path) -> None:
        wd = self.libc.inotify_add_watch(self.fd, os.fsencode(str(d)), self.MASK)
        if wd >= 0:
            self.dirs[wd] = d

    def _watch_tree(self, d: Path) -> None:
        self._watch(d)
        for sub in d.rglob("*"):
            if sub.is_dir():
                self._watch(sub)

    def fileno(self) -> int:
        return self.fd

    def read(self) -> set[Path] | None:
        """File yang berubah; None = antrean kernel penuh (perlu scan ulang semua)."""
        import struct

        changed: set[Path] = set()
        full = False
        while True:
            try:
                buf = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            i = 0
            while i < len(buf):
                wd, mask, _cookie, ln = struct.unpack_from("iIII", buf, i)
                name = buf[i + 16:i + 16 + ln].rstrip(b"\0").decode(errors="replace")
                i += 16 + ln
                if mask & self.IN_Q_OVERFLOW:
                    full = True
                    continue
                d = self.dirs.get(wd)
                if d is None or not name:
                    continue
                p = d / name
                if mask & self.IN_ISDIR:
                    if mask & (self.IN_CREATE | self.IN_MOVED_TO):
                        self._watch_tree(p)  # folder sesi/subagent baru
                        changed.update(p.rglob("*.jsonl"))
                elif name.endswith(".jsonl"):
                    changed.add(p)
        return None if full else changed


# ----------------------------------------------------------------------------
# Limit akun (sama dengan /usage): diambil dari server Anthropic
# ----------------------------------------------------------------------------
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
LIMIT_LABELS = {
    "session": "Sesi 5 jam", "weekly_all": "Mingguan", "weekly_opus": "Mingguan Opus",
    "weekly_sonnet": "Mingguan Sonnet",
}


def credentials_path() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(env.split(",")[0]) if env else Path.home() / ".claude"
    return base / ".credentials.json"


class LimitFetcher(threading.Thread):
    """Ambil persentase limit akun (gabungan semua perangkat + claude.ai) secara berkala.
    Token login hanya dibaca dari file kredensial Claude Code: tidak ditampilkan,
    tidak disimpan, dan tidak di-refresh (refresh tetap urusan Claude Code)."""

    def __init__(self, every: float):
        super().__init__(daemon=True)
        self.every = every
        self.data: dict | None = None
        self.fetched_at: float | None = None
        self.error: str | None = None
        self.wake = threading.Event()

    def run(self) -> None:
        delay = self.every
        while True:
            delay = self.every if self._fetch() else min(delay * 2, 600)
            self.wake.wait(delay)
            self.wake.clear()

    def _token(self) -> str | None:
        p = credentials_path()
        try:
            o = json.loads(p.read_text())["claudeAiOauth"]
        except FileNotFoundError:
            self.error = f"{p} tidak ada (di macOS token ada di Keychain)"
            return None
        except (ValueError, KeyError, OSError):
            self.error = "file kredensial tidak terbaca"
            return None
        if (o.get("expiresAt") or 0) / 1000 < time.time():
            self.error = "token login kedaluwarsa — buka/jalankan Claude Code sekali untuk memperbarui"
            return None
        return o.get("accessToken")

    def _fetch(self) -> bool:
        tok = self._token()
        if not tok:
            return False
        req = urllib.request.Request(USAGE_URL, headers={
            "Authorization": f"Bearer {tok}", "anthropic-beta": "oauth-2025-04-20",
            "Accept": "application/json", "User-Agent": "claude-usage-live/1.0",
        })
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                self.data = json.load(r)
            self.fetched_at = time.time()
            self.error = None
            return True
        except urllib.error.HTTPError as e:
            self.error = {401: "token ditolak (401) — buka Claude Code untuk login ulang",
                          429: "dibatasi server (429), mencoba lagi nanti"}.get(e.code, f"HTTP {e.code}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.error = f"gagal terhubung: {getattr(e, 'reason', e)}"
        return False


def parse_limits(d: dict) -> list[tuple[str, float, datetime | None]]:
    """[(label, persen, reset_at)] dari respons /api/oauth/usage."""
    def ts(v):
        try:
            return datetime.fromisoformat(v) if v else None
        except ValueError:
            return None
    rows = []
    for it in d.get("limits") or []:
        pct = it.get("percent_precise", it.get("percent"))
        if pct is None:
            continue
        kind = it.get("kind") or "?"
        label = LIMIT_LABELS.get(kind, kind.replace("_", " ").capitalize())
        if it.get("scope"):
            label += f" ({it['scope']})"
        rows.append((label, float(pct), ts(it.get("resets_at"))))
    if not rows:  # format lama
        for key, label in (("five_hour", "Sesi 5 jam"), ("seven_day", "Mingguan"),
                           ("seven_day_opus", "Mingguan Opus"), ("seven_day_sonnet", "Mingguan Sonnet")):
            v = d.get(key)
            if isinstance(v, dict) and v.get("utilization") is not None:
                rows.append((label, float(v.get("utilization_precise", v["utilization"])), ts(v.get("resets_at"))))
    return rows


HARI = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]


def fmt_left(delta: timedelta) -> str:
    s = max(0, int(delta.total_seconds()))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    return f"{d}h {h}j" if d else f"{h}j {m}m" if h else f"{m}m"


def render_limits(lf: LimitFetcher, now: datetime) -> list[str]:
    out = [f" {BOLD}Limit akun{RESET} {DIM}(semua perangkat + claude.ai, sama dengan /usage){RESET}"]
    if lf.data is None:
        out.append(f"   {RED}{lf.error}{RESET}" if lf.error else f"   {DIM}mengambil data…{RESET}")
        return out
    for label, pct, reset in parse_limits(lf.data):
        color = GREEN if pct < 60 else YELLOW if pct < 85 else RED
        if reset:
            lr = reset.astimezone()
            rs = f"reset {HARI[lr.weekday()]} {lr:%H:%M} ({fmt_left(reset - now)} lagi)"
        else:
            rs = ""
        out.append(f"   {label:<16}{bar(pct / 100, 30)} {color}{pct:5.1f}%{RESET} terpakai · "
                   f"sisa {100 - pct:.1f}%  {DIM}{rs}{RESET}")
    ex = lf.data.get("extra_usage") or {}
    if ex.get("is_enabled") and ex.get("utilization") is not None:
        out.append(f"   {'Extra usage':<16}{bar(ex['utilization'] / 100, 30)} {ex['utilization']:5.1f}%")
    rows = ((lf.data.get("seven_day_breakdown") or {}).get("rows")) or []
    parts = [f"{r['display_name']} {r['percent_of_limit']}%" for r in rows if r.get("percent_of_limit")]
    age = int(time.time() - lf.fetched_at) if lf.fetched_at else 0
    note = f"diperbarui {age} dtk lalu" + (f" · {RED}{lf.error}{RESET}{DIM}" if lf.error else "")
    out.append(f"   {DIM}{'Mingguan per sumber: ' + ', '.join(parts) + ' · ' if parts else ''}{note}{RESET}")
    return out


# ----------------------------------------------------------------------------
# Tampilan
# ----------------------------------------------------------------------------
RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
CYAN, GREEN, YELLOW, RED, MAG = "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[35m"
SPARK = " ▁▂▃▄▅▆▇█"


def fmt_tok(n: float) -> str:
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}"
    return f"{int(n)}"


def fmt_usd(x: float) -> str:
    return f"${x:,.2f}" if x >= 0.995 else f"${x:.3f}"


def short_model(m: str) -> str:
    return m.replace("claude-", "")


def sum_recs(rs) -> dict:
    t = defaultdict(float)
    for r in rs:
        t["n"] += 1
        t["inp"] += r.inp
        t["out"] += r.out
        t["cw"] += r.cw5 + r.cw1h
        t["cr"] += r.cr
        t["tok"] += r.total
        t["cost"] += r.cost
    return t


def five_hour_block(recs: list[Rec], now: datetime):
    """Blok 5 jam ala batas Claude: mulai di jam bulat pesan pertama, ganti blok bila
    lewat 5 jam atau ada jeda >= 5 jam. Mengembalikan (start, end, recs) blok aktif."""
    start = None
    last = None
    block: list[Rec] = []
    for r in recs:
        if start is None or r.ts >= start + timedelta(hours=5) or (last and r.ts - last >= timedelta(hours=5)):
            start = r.ts.replace(minute=0, second=0, microsecond=0)
            block = []
        block.append(r)
        last = r.ts
    if start is None or now >= start + timedelta(hours=5):
        return None
    return start, start + timedelta(hours=5), block


def bar(frac: float, width: int) -> str:
    frac = max(0.0, min(1.0, frac))
    full = int(frac * width)
    color = GREEN if frac < 0.6 else YELLOW if frac < 0.85 else RED
    return color + "█" * full + DIM + "░" * (width - full) + RESET


def render(c: Collector, mode: str, lf: LimitFetcher | None = None) -> str:
    now = datetime.now(timezone.utc)
    local_now = now.astimezone()
    cols = shutil.get_terminal_size((100, 40)).columns
    W = max(60, min(cols, 120))
    out: list[str] = []
    line = DIM + "─" * W + RESET

    out.append(f"{BOLD}{CYAN} Claude Code — pemakaian live{RESET}   "
               f"{DIM}{local_now:%Y-%m-%d %H:%M:%S}  ·  {mode}  ·  q keluar · r refresh limit{RESET}")
    out.append(line)
    if lf is not None:
        out += render_limits(lf, now)
        out.append(line)

    recs = c.recs
    today0 = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    week0 = today0 - timedelta(days=6)
    today = sum_recs(r for r in recs if r.ts >= today0)
    week = sum_recs(r for r in recs if r.ts >= week0)
    last10 = [r for r in recs if r.ts >= now - timedelta(minutes=10)]
    s10 = sum_recs(last10)
    burn_tok = s10["tok"] / 10  # token / menit
    burn_usd = s10["cost"] * 6  # USD / jam

    # Ringkasan
    out.append(f" {BOLD}{'':<12}{'Request':>9}{'Input':>9}{'Output':>9}{'CacheW':>9}{'CacheR':>9}{'Total':>9}{'Biaya':>11}{RESET}")
    for label, t in (("Hari ini", today), ("7 hari", week), ("10 mnt", s10)):
        out.append(f" {label:<12}{int(t['n']):>9}{fmt_tok(t['inp']):>9}{fmt_tok(t['out']):>9}"
                   f"{fmt_tok(t['cw']):>9}{fmt_tok(t['cr']):>9}{fmt_tok(t['tok']):>9}"
                   f"{GREEN}{fmt_usd(t['cost']):>11}{RESET}")
    out.append(f" {BOLD}Burn rate{RESET}: {YELLOW}{fmt_tok(burn_tok)} tok/mnt{RESET} · "
               f"{YELLOW}{fmt_usd(burn_usd)}/jam{RESET} {DIM}(rata-rata 10 menit terakhir){RESET}")
    out.append(line)

    # Blok 5 jam
    blk = five_hour_block(recs, now)
    if blk:
        bstart, bend, brecs = blk
        bs = sum_recs(brecs)
        elapsed = (now - bstart).total_seconds()
        remain = bend - now
        frac = elapsed / (5 * 3600)
        proj_cost = bs["cost"] / frac if frac > 0.02 else bs["cost"]
        h, rem = divmod(int(remain.total_seconds()), 3600)
        out.append(f" {BOLD}Blok 5 jam (log lokal){RESET}  {bstart.astimezone():%H:%M}–{bend.astimezone():%H:%M}  "
                   f"{bar(frac, 30)}  sisa {h}j {rem // 60}m")
        out.append(f"   {int(bs['n'])} request · {fmt_tok(bs['tok'])} token · {GREEN}{fmt_usd(bs['cost'])}{RESET}"
                   f"  {DIM}→ proyeksi akhir blok ≈ {fmt_usd(proj_cost)}{RESET}")
    else:
        out.append(f" {BOLD}Blok 5 jam (log lokal){RESET}: {DIM}tidak ada blok aktif{RESET}")
    out.append(line)

    # Sparkline per menit, 60 menit terakhir
    buckets = [0.0] * 60
    for r in recs:
        age = (now - r.ts).total_seconds() / 60
        if 0 <= age < 60:
            buckets[59 - int(age)] += r.cost
    mx = max(buckets) or 1
    spark = "".join(SPARK[min(8, int(round(v / mx * 8)))] if v else DIM + "·" + RESET for v in buckets)
    out.append(f" {BOLD}Biaya per menit (60 mnt){RESET}  puncak {fmt_usd(max(buckets))}/mnt")
    out.append(f"  {MAG}{spark}{RESET}")
    out.append(f"  {DIM}-60m{' ' * 52}now{RESET}")
    out.append(line)

    # Per model & per proyek (hari ini)
    todays = [r for r in recs if r.ts >= today0]
    by_model: dict[str, list[Rec]] = defaultdict(list)
    by_proj: dict[str, list[Rec]] = defaultdict(list)
    for r in todays:
        by_model[r.model].append(r)
        by_proj[r.project].append(r)
    half = W // 2
    left = [f"{BOLD}Model (hari ini){RESET}"]
    for m, rs in sorted(by_model.items(), key=lambda kv: -sum_recs(kv[1])["cost"])[:6]:
        t = sum_recs(rs)
        mark = "" if rs[0].priced else f"{RED}?{RESET}"
        left.append(f"{short_model(m)[:18]:<18}{fmt_tok(t['tok']):>8}{fmt_usd(t['cost']):>10}{mark}")
    right = [f"{BOLD}Proyek (hari ini){RESET}"]
    for p, rs in sorted(by_proj.items(), key=lambda kv: -sum_recs(kv[1])["cost"])[:6]:
        t = sum_recs(rs)
        right.append(f"{p[:24]:<24}{fmt_tok(t['tok']):>8}{fmt_usd(t['cost']):>10}")
    ansi = re.compile(r"\033\[[0-9;]*m")
    for i in range(max(len(left), len(right))):
        lft = left[i] if i < len(left) else ""
        pad = half - len(ansi.sub("", lft))
        out.append(" " + lft + " " * max(pad, 1) + (right[i] if i < len(right) else ""))
    out.append(line)

    # Request terbaru
    out.append(f" {BOLD}Request terbaru{RESET}")
    out.append(f" {DIM}{'Waktu':<9}{'Model':<16}{'Proyek':<22}{'In':>7}{'Out':>7}{'CacheW':>8}{'CacheR':>8}{'Biaya':>9}{RESET}")
    rows = max(3, shutil.get_terminal_size((100, 40)).lines - len(out) - 3)
    for r in list(reversed(recs))[:rows]:
        fresh = (now - r.ts).total_seconds() < 5
        hl = BOLD + YELLOW if fresh else ""
        out.append(f" {hl}{r.ts.astimezone():%H:%M:%S} {short_model(r.model)[:15]:<16}{r.project[:21]:<22}"
                   f"{fmt_tok(r.inp):>7}{fmt_tok(r.out):>7}{fmt_tok(r.cw5 + r.cw1h):>8}{fmt_tok(r.cr):>8}"
                   f"{fmt_usd(r.cost):>9}{RESET}")
    if c.unpriced:
        out.append(f" {RED}Model tanpa harga (biaya dihitung 0): {', '.join(sorted(c.unpriced))}{RESET}")
    out.append(f" {DIM}Biaya = ekuivalen harga API (USD), bukan tagihan langganan.{RESET}")
    return "\n".join(out)


def default_roots() -> list[Path]:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    cands = [Path(p) / "projects" for p in env.split(",")] if env else []
    cands += [Path.home() / ".claude" / "projects", Path.home() / ".config" / "claude" / "projects"]
    seen, roots = set(), []
    for p in cands:
        if p.is_dir() and p.resolve() not in seen:
            seen.add(p.resolve())
            roots.append(p)
    return roots


def main() -> None:
    ap = argparse.ArgumentParser(description="Dashboard live pemakaian token/credit Claude Code")
    ap.add_argument("-i", "--interval", type=float, default=1.0,
                    help="detik antar redraw jam/grafik; juga jeda scan bila inotify tidak ada (default 1)")
    ap.add_argument("--days", type=int, default=7, help="rentang log yang dibaca, hari (default 7)")
    ap.add_argument("--once", action="store_true", help="cetak sekali lalu keluar")
    ap.add_argument("--no-inotify", action="store_true", help="paksa mode polling biasa")
    ap.add_argument("--no-limit", action="store_true",
                    help="jangan ambil limit akun dari server Anthropic (hanya log lokal, tanpa jaringan)")
    ap.add_argument("--limit-interval", type=float, default=60.0,
                    help="detik antar pengambilan limit akun (default 60, minimum 30)")
    args = ap.parse_args()

    roots = default_roots()
    if not roots:
        sys.exit("Folder log Claude Code tidak ditemukan (~/.claude/projects).")
    c = Collector(roots, args.days)
    c.poll()

    lf = None
    if not args.no_limit:
        lf = LimitFetcher(max(30.0, args.limit_interval))
        if args.once or not sys.stdout.isatty():
            lf._fetch()
        else:
            lf.start()

    if args.once or not sys.stdout.isatty():
        print(render(c, "sekali cetak", lf))
        return

    watcher = None
    if not args.no_inotify and sys.platform.startswith("linux"):
        try:
            watcher = Watcher(roots)
        except (OSError, AttributeError):
            watcher = None
    mode = f"{GREEN}● realtime{RESET}{DIM} (inotify)" if watcher else f"polling {args.interval:g}s"
    RESCAN = 30.0  # scan penuh berkala sebagai jaring pengaman

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd) if sys.stdin.isatty() else None
    sys.stdout.write("\033[?1049h\033[?25l")  # layar alternatif, sembunyikan kursor
    try:
        if old:
            tty.setcbreak(fd)
        last_scan = time.time()
        while True:
            frame = render(c, mode, lf)
            sys.stdout.write("\033[H" + frame.replace("\n", "\033[K\n") + "\033[K\033[J")
            sys.stdout.flush()

            # tunggu: tombol, event file (inotify), atau tick jam berikutnya
            srcs = ([sys.stdin] if old else []) + ([watcher] if watcher else [])
            ready, _, _ = select.select(srcs, [], [], args.interval) if srcs else ([], [], time.sleep(args.interval))
            if old and sys.stdin in ready:
                key = sys.stdin.read(1).lower()
                if key == "q":
                    return
                if key == "r" and lf:
                    lf.wake.set()  # ambil limit akun sekarang
            now = time.time()
            if watcher and watcher in ready:
                time.sleep(0.03)  # gabungkan tulisan beruntun jadi satu redraw
                changed = watcher.read()
                c.poll(changed)  # None (overflow) -> scan penuh
                if changed is None:
                    last_scan = now
            if not watcher or now - last_scan >= RESCAN:
                c.poll()
                last_scan = now
    except KeyboardInterrupt:
        pass
    finally:
        if old:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\033[?25h\033[?1049l")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
