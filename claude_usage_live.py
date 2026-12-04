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
import time
import tty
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

    def poll(self) -> int:
        added = 0
        cutoff = self.since.timestamp()
        for root in self.roots:
            for f in root.rglob("*.jsonl"):
                try:
                    st = f.stat()
                except OSError:
                    continue
                if st.st_mtime < cutoff:
                    continue
                off = self.offsets.get(f, 0)
                if st.st_size < off:  # file dipotong/ditulis ulang
                    off = 0
                if st.st_size == off:
                    continue
                with f.open("rb") as fh:
                    fh.seek(off)
                    data = fh.read()
                # simpan offset hanya sampai baris lengkap terakhir
                end = data.rfind(b"\n") + 1
                self.offsets[f] = off + end
                proj = project_name(f, root)
                for line in data[:end].splitlines():
                    added += self._parse(line, proj)
        if added:
            self.recs.sort(key=lambda r: r.ts)
        return added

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


def render(c: Collector, interval: float) -> str:
    now = datetime.now(timezone.utc)
    local_now = now.astimezone()
    cols = shutil.get_terminal_size((100, 40)).columns
    W = max(60, min(cols, 120))
    out: list[str] = []
    line = DIM + "─" * W + RESET

    out.append(f"{BOLD}{CYAN} Claude Code — pemakaian live{RESET}   "
               f"{DIM}{local_now:%Y-%m-%d %H:%M:%S}  ·  refresh {interval:g}s  ·  q = keluar{RESET}")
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
        out.append(f" {BOLD}Blok 5 jam aktif{RESET}  {bstart.astimezone():%H:%M}–{bend.astimezone():%H:%M}  "
                   f"{bar(frac, 30)}  sisa {h}j {rem // 60}m")
        out.append(f"   {int(bs['n'])} request · {fmt_tok(bs['tok'])} token · {GREEN}{fmt_usd(bs['cost'])}{RESET}"
                   f"  {DIM}→ proyeksi akhir blok ≈ {fmt_usd(proj_cost)}{RESET}")
    else:
        out.append(f" {BOLD}Blok 5 jam{RESET}: {DIM}tidak ada blok aktif{RESET}")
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
        fresh = (now - r.ts).total_seconds() < interval * 2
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
    ap.add_argument("-i", "--interval", type=float, default=2.0, help="detik antar refresh (default 2)")
    ap.add_argument("--days", type=int, default=7, help="rentang log yang dibaca, hari (default 7)")
    ap.add_argument("--once", action="store_true", help="cetak sekali lalu keluar")
    args = ap.parse_args()

    roots = default_roots()
    if not roots:
        sys.exit("Folder log Claude Code tidak ditemukan (~/.claude/projects).")
    c = Collector(roots, args.days)
    c.poll()

    if args.once or not sys.stdout.isatty():
        print(render(c, args.interval))
        return

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd) if sys.stdin.isatty() else None
    sys.stdout.write("\033[?1049h\033[?25l")  # layar alternatif, sembunyikan kursor
    try:
        if old:
            tty.setcbreak(fd)
        while True:
            frame = render(c, args.interval)
            sys.stdout.write("\033[H" + frame.replace("\n", "\033[K\n") + "\033[K\033[J")
            sys.stdout.flush()
            deadline = time.time() + args.interval
            while (wait := deadline - time.time()) > 0:
                if not old:
                    time.sleep(wait)
                    break
                r, _, _ = select.select([sys.stdin], [], [], wait)
                if r and sys.stdin.read(1).lower() == "q":
                    return
            c.poll()
    except KeyboardInterrupt:
        pass
    finally:
        if old:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\033[?25h\033[?1049l")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
