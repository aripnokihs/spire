#!/usr/bin/env python3
"""
logdiff_aligned.py - Per-entry, timestamp-aligned diff of two SCADA YAML logs.

Unlike an aggregate field comparison, this pairs up individual messages between two
logs by matching their timestamps as closely as possible, then reports the field
differences *within each matched pair*. Entries that have no good counterpart in the
other file are reported as insertions/deletions.

TIME SOURCE
    Each entry is keyed by a large integer that is a microsecond epoch timestamp
    (e.g. 1782851836489741 -> 2026-06-30 ...). This is ~1e6x finer than the
    human-readable `Timestamp:` field (1-second resolution, which ties entries that
    occur in the same second), so it is used by default. Priority:
        1. --time-field PATH   (a dotted field you specify)
        2. the numeric entry-ID key, interpreted as epoch microseconds
        3. the `Timestamp` string, parsed as '%a %b %d %H:%M:%S %Y'

ALIGNMENT
    An order-preserving optimal alignment (Needleman-Wunsch) minimises the total
    time skew between matched entries. Two entries are only matched if their skew is
    within --max-skew (default: no cap). Unmatched entries appear as "only in A/B".
    Computation is banded: only cells within --band (default 1000) positions of the
    diagonal are considered, giving O(n*k) time/memory instead of O(n*m). If the two
    logs differ in length by more than k, k is auto-widened to the minimum feasible.

Usage:
    python3 logdiff_aligned.py conf4.yaml conf6.yaml
    python3 logdiff_aligned.py conf4.yaml conf6.yaml --max-skew 0.5     # 500 ms cap
    python3 logdiff_aligned.py a.yaml b.yaml --show-identical --ignore Timestamp
    python3 logdiff_aligned.py a.yaml b.yaml --time-field Timestamp
    python3 logdiff_aligned.py conf4.yaml conf6.yaml \
        --alias 'data_stream=RTU_PROXY_SHADOW_MSG,RTU_PROXY_MAIN_MSG' \
        --alias 'from.system_ID=conf4,conf6'
"""

import argparse
import math
import os
import statistics
import sys
import time as _time
import yaml

TS_FORMAT = "%a %b %d %H:%M:%S %Y"
INF = float("inf")


# ----------------------------- loading / time -------------------------------

def load_entries(path):
    """Return list of (id_key, body) preserving file order."""
    with open(path) as fh:
        doc = yaml.safe_load(fh)
    if doc is None:
        return []
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: expected a top-level mapping of id -> entry")
    return list(doc.items())


def get_dotted(body, dotted):
    cur = body
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def parse_ts_string(s):
    try:
        return _time.mktime(_time.strptime(str(s).strip("'\" "), TS_FORMAT))
    except (ValueError, OverflowError):
        return None


def entry_time(id_key, body, time_field):
    """Return epoch seconds (float) for an entry, or None if undetermined."""
    if time_field:
        raw = get_dotted(body, time_field)
        if isinstance(raw, (int, float)):
            # Heuristic: large integers are epoch micro/nano seconds.
            return _scale_epoch(float(raw))
        parsed = parse_ts_string(raw)
        if parsed is not None:
            return parsed
        return None
    # Default: the numeric id key as epoch microseconds.
    try:
        return _scale_epoch(float(int(id_key)))
    except (TypeError, ValueError):
        pass
    return parse_ts_string(get_dotted(body, "Timestamp"))


def _scale_epoch(v):
    """Normalise a large epoch integer to seconds (handles s / ms / us / ns)."""
    a = abs(v)
    if a >= 1e17:      # nanoseconds
        return v / 1e9
    if a >= 1e14:      # microseconds
        return v / 1e6
    if a >= 1e11:      # milliseconds
        return v / 1e3
    return v           # seconds


# ----------------------------- flatten / field diff -------------------------

def flatten(obj, prefix=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            child = f"{prefix}.{k}" if prefix else str(k)
            yield from flatten(v, child)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from flatten(v, f"{prefix}[{i}]")
    else:
        yield prefix, obj


def alias_key(field, value, aliases):
    """
    Comparison key for a field value, collapsing user-defined equivalence groups.

    If `value` (as a string) belongs to an alias group for `field`, every member of
    that group returns the same key, so they compare equal. Otherwise the key is the
    value's repr (preserving type-aware comparison for non-aliased fields).
    """
    for group in aliases.get(field, ()):
        if str(value) in group:
            return group          # frozensets compare by content -> group members match
    return repr(value)


def field_diff(body_a, body_b, ignore, aliases):
    """Return (differences, only_a, only_b) between two entry bodies."""
    fa = {p: v for p, v in flatten(body_a) if p not in ignore}
    fb = {p: v for p, v in flatten(body_b) if p not in ignore}
    diffs = []
    for p in sorted(set(fa) & set(fb)):
        if alias_key(p, fa[p], aliases) != alias_key(p, fb[p], aliases):
            diffs.append((p, fa[p], fb[p]))
    only_a = sorted(set(fa) - set(fb))
    only_b = sorted(set(fb) - set(fa))
    return diffs, only_a, only_b


# ----------------------------- alignment ------------------------------------

def align(times_a, times_b, max_skew, band):
    """
    Order-preserving optimal alignment minimising total |Δt| (banded Needleman-Wunsch).

    Only cells within |i - j| <= k of the main diagonal are computed, where k is the
    band half-width (`band`). This makes the cost O(n*k) in time and memory instead of
    O(n*m), on the assumption that matched entries stay within k positions of each
    other. If the two logs differ in length by more than `band`, no complete in-band
    path exists, so k is widened to the minimum feasible value (|n - m|) and the
    caller is told via the returned `bumped_to`.

    Returns (pairs, k_used, bumped_to) where pairs is a list of (i, j) with i or j
    possibly None (unmatched). Entries with undetermined time (None) never match;
    if max_skew is set, pairs beyond it are disallowed.
    """
    n, m = len(times_a), len(times_b)
    cap = max_skew if max_skew is not None else INF
    finite = [t for t in (times_a + times_b) if t is not None]
    span = (max(finite) - min(finite)) if len(finite) > 1 else 1.0
    gap = (cap if max_skew is not None else max(span, 1.0)) + 1.0

    # A complete path from (0,0) to (n,m) must absorb |n-m| net gaps, so the band
    # can never be narrower than that. Widen if the user's k is too small.
    k = max(band, abs(n - m))
    bumped_to = k if k > band else None

    # Banded storage: row i holds only columns jlo[i]..jhi[i].
    jlo = [max(0, i - k) for i in range(n + 1)]
    jhi = [min(m, i + k) for i in range(n + 1)]
    D = [[INF] * (jhi[i] - jlo[i] + 1) for i in range(n + 1)]
    Bm = [[-1] * (jhi[i] - jlo[i] + 1) for i in range(n + 1)]  # 0=diag,1=skipA,2=skipB
    for j in range(jhi[0] + 1):            # row 0: skip j leading B entries
        D[0][j] = j * gap
        if j > 0:
            Bm[0][j] = 2

    # Hot loop: neighbours are looked up inline (no per-cell function calls), which
    # matters because this runs O(n*k) times.
    for i in range(1, n + 1):
        lo, hi = jlo[i], jhi[i]
        Drow, Brow = D[i], Bm[i]
        Dprev, lop = D[i - 1], jlo[i - 1]
        lenp = len(Dprev)
        ta_prev = times_a[i - 1]
        for j in range(lo, hi + 1):
            best, mv = INF, -1
            if j > 0:                       # diagonal: match A[i-1] with B[j-1]
                p = j - 1 - lop
                if 0 <= p < lenp:
                    dv = Dprev[p]
                    if dv != INF:
                        tb_ = times_b[j - 1]
                        if ta_prev is not None and tb_ is not None:
                            d = ta_prev - tb_
                            if d < 0:
                                d = -d
                            if d <= cap and dv + d < best:
                                best, mv = dv + d, 0
            p = j - lop                     # up: skip A[i-1]
            if 0 <= p < lenp:
                uv = Dprev[p]
                if uv != INF and uv + gap < best:
                    best, mv = uv + gap, 1
            if j > 0:                        # left: skip B[j-1] (same row, done already)
                q = j - 1 - lo
                if q >= 0:
                    lv = Drow[q]
                    if lv != INF and lv + gap < best:
                        best, mv = lv + gap, 2
            Drow[j - lo] = best
            Brow[j - lo] = mv

    pairs, i, j = [], n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0:
            mv = Bm[i][j - jlo[i]]
        else:
            mv = 1 if i > 0 else 2
        if mv == 0:
            pairs.append((i - 1, j - 1)); i -= 1; j -= 1
        elif mv == 1:
            pairs.append((i - 1, None)); i -= 1
        elif mv == 2:
            pairs.append((None, j - 1)); j -= 1
        else:
            break  # unreachable after the k widening above; guard against a loop
    pairs.reverse()
    return pairs, k, bumped_to


# ----------------------------- output ---------------------------------------

class C:
    def __init__(self, on): self.on = on
    def _w(self, code, s): return f"\033[{code}m{s}\033[0m" if self.on else s
    def red(self, s):    return self._w("31", s)
    def green(self, s):  return self._w("32", s)
    def yellow(self, s): return self._w("33", s)
    def cyan(self, s):   return self._w("36", s)
    def dim(self, s):    return self._w("2", s)
    def bold(self, s):   return self._w("1", s)


def fmt_skew(seconds):
    if seconds is None:
        return "n/a"
    a = abs(seconds)
    if a < 1e-3:
        return f"{seconds * 1e6:.0f} us"
    if a < 1.0:
        return f"{seconds * 1e3:.3f} ms"
    return f"{seconds:.3f} s"


def render(pairs, ea, eb, ta, tb, name_a, name_b, ignore, aliases, c,
           show_identical, band_note=None):
    print(c.bold("=" * 72))
    print(c.bold("  PER-ENTRY ALIGNED DIFF"))
    print(c.bold("=" * 72))
    print(f"  A = {name_a}   ({len(ea)} entries)")
    print(f"  B = {name_b}   ({len(eb)} entries)")
    if band_note:
        print(c.dim(f"  {band_note}"))
    print()

    n_changed = n_ident = 0
    matched, unmatched_a, unmatched_b = [], [], []
    for i, j in pairs:
        if i is not None and j is not None:
            matched.append((i, j))
        elif i is not None:
            unmatched_a.append(i)
        else:
            unmatched_b.append(j)

    idx = 0
    skews = []
    for i, j in matched:
        idx += 1
        skew = None
        if ta[i] is not None and tb[j] is not None:
            skew = ta[i] - tb[j]
            skews.append(skew)
        diffs, oa, ob = field_diff(ea[i][1], eb[j][1], ignore, aliases)
        header = (f"Pair #{idx}   "
                  + c.cyan(f"skew={fmt_skew(skew)}"))
        if not diffs and not oa and not ob:
            n_ident += 1
            if show_identical:
                print(header + c.green("   [identical]"))
                print(c.dim(f"    A id={ea[i][0]}  B id={eb[j][0]}"))
                print()
            continue
        n_changed += 1
        print(header)
        print(c.dim(f"    A id={ea[i][0]}  ts={get_dotted(ea[i][1],'Timestamp')}"))
        print(c.dim(f"    B id={eb[j][0]}  ts={get_dotted(eb[j][1],'Timestamp')}"))
        if diffs:
            w = max(len(p) for p, _, _ in diffs)
            for p, va, vb in diffs:
                print(f"    {c.yellow(p.ljust(w))}  "
                      f"A={c.bold(repr(va))}  B={c.bold(repr(vb))}")
        for p in oa:
            print(f"    {c.red(p)}  only in A ({name_a})")
        for p in ob:
            print(f"    {c.red(p)}  only in B ({name_b})")
        print()

    if unmatched_a:
        print(c.red(f"── Only in A ({name_a})  ({len(unmatched_a)}) ──"))
        for i in unmatched_a:
            print(f"    id={ea[i][0]}  ts={get_dotted(ea[i][1],'Timestamp')}  "
                  f"stream={get_dotted(ea[i][1],'data_stream')}")
        print()
    if unmatched_b:
        print(c.red(f"── Only in B ({name_b})  ({len(unmatched_b)}) ──"))
        for j in unmatched_b:
            print(f"    id={eb[j][0]}  ts={get_dotted(eb[j][1],'Timestamp')}  "
                  f"stream={get_dotted(eb[j][1],'data_stream')}")
        print()

    nA, nB, M = len(ea), len(eb), len(matched)
    print(c.bold("  Summary:  ")
          + c.yellow(f"{n_changed} pairs differ") + " | "
          + c.green(f"{n_ident} identical") + " | "
          + c.red(f"{len(unmatched_a)} only-A, {len(unmatched_b)} only-B"))
    if nA and nB:
        cov = f"matched {M}/{nA} A ({M/nA:.0%}), {M}/{nB} B ({M/nB:.0%})"
    else:
        cov = "n/a"
    print(c.bold("  Coverage: ") + cov)
    if skews:
        abs_sk = [abs(s) for s in skews]
        avg = statistics.fmean(skews)
        std = statistics.pstdev(skews) if len(skews) > 1 else 0.0
        print(c.bold("  Skew (A−B):  ")
              + c.cyan(f"avg={fmt_skew(avg)}") + " | "
              + c.cyan(f"min={fmt_skew(min(skews))}") + " | "
              + c.cyan(f"max={fmt_skew(max(skews))}") + " | "
              + c.cyan(f"std={fmt_skew(std)}")
              + c.dim(f"  (n={len(skews)})"))
        print(c.bold("  |Skew| dist: ")
              + c.cyan(f"closest={fmt_skew(min(abs_sk))}") + " | "
              + c.cyan(f"median={fmt_skew(statistics.median(abs_sk))}") + " | "
              + c.cyan(f"farthest={fmt_skew(max(abs_sk))}"))
        a_later = sum(1 for s in skews if s > 0)
        b_later = sum(1 for s in skews if s < 0)
        tied = sum(1 for s in skews if s == 0)
        print(c.bold("  Direction:   ")
              + f"A later {a_later} | B later {b_later} | tied {tied}")
    print()
    return n_changed, unmatched_a, unmatched_b


# ----------------------------- CDF plot -------------------------------------

def _skew_unit(maxabs):
    if maxabs < 1e-3:
        return 1e6, "us"
    if maxabs < 1.0:
        return 1e3, "ms"
    return 1.0, "s"


def _num(x):
    ax = abs(x)
    if ax and (ax < 0.01 or ax >= 1e4):
        return f"{x:.2e}"
    return f"{x:.3g}"


def write_cdf_svg(skews, path, signed=True):
    """
    Write a dependency-free SVG showing the empirical CDF of the matched-pair skews.

    signed=True  -> CDF of skew (A-B), showing bias and spread.
    signed=False -> CDF of |skew|, i.e. "fraction of pairs matched within x".
    """
    data = list(skews) if signed else [abs(s) for s in skews]
    n = len(data)
    if n == 0:
        return False
    vals = sorted(data)
    maxabs = max((abs(v) for v in vals), default=1.0) or 1.0
    factor, unit = _skew_unit(maxabs)
    xs = [v * factor for v in vals]
    xmin, xmax = xs[0], xs[-1]
    if xmin == xmax:
        pad = abs(xmin) * 0.1 or 1.0
    else:
        pad = (xmax - xmin) * 0.05
    xmin -= pad
    xmax += pad

    W, H, L, Rm, Tm, Bm = 720, 440, 72, 30, 52, 62
    pw, ph = W - L - Rm, H - Tm - Bm

    def X(x):
        return L + (x - xmin) / (xmax - xmin) * pw

    def Y(f):
        return Tm + (1 - f) * ph

    # Empirical CDF as a step path.
    pts = [(X(xmin), Y(0.0))]
    for i, x in enumerate(xs):
        pts.append((X(x), Y(i / n)))
        pts.append((X(x), Y((i + 1) / n)))
    pts.append((X(xmax), Y(1.0)))
    step = " ".join(f"{px:.1f},{py:.1f}" for px, py in pts)

    med = statistics.median(vals) * factor
    p95 = vals[min(n - 1, int(math.ceil(0.95 * n)) - 1)] * factor

    def xtick(i):
        return xmin + (xmax - xmin) * i / 4.0

    parts = []
    parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
        f'viewBox="0 0 {W} {H}" font-family="sans-serif">')
    parts.append(f'<rect width="{W}" height="{H}" fill="white"/>')
    title = ("Skew (A−B) CDF" if signed else "|Skew| CDF (matched within x)")
    parts.append(f'<text x="{W/2:.0f}" y="26" text-anchor="middle" '
                 f'font-size="16" font-weight="bold">{title} — {n} pairs</text>')
    # y gridlines + labels
    for f in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = Y(f)
        parts.append(f'<line x1="{L}" y1="{y:.1f}" x2="{L+pw}" y2="{y:.1f}" '
                     f'stroke="#e0e0e0" stroke-width="1"/>')
        parts.append(f'<text x="{L-8}" y="{y+4:.1f}" text-anchor="end" '
                     f'font-size="11" fill="#444">{f:.2f}</text>')
    # x ticks + labels
    for i in range(5):
        xv = xtick(i)
        x = X(xv)
        parts.append(f'<line x1="{x:.1f}" y1="{Tm+ph}" x2="{x:.1f}" y2="{Tm+ph+5}" '
                     f'stroke="#444" stroke-width="1"/>')
        parts.append(f'<text x="{x:.1f}" y="{Tm+ph+18:.1f}" text-anchor="middle" '
                     f'font-size="11" fill="#444">{_num(xv)}</text>')
    # axes
    parts.append(f'<line x1="{L}" y1="{Tm}" x2="{L}" y2="{Tm+ph}" '
                 f'stroke="#444" stroke-width="1.5"/>')
    parts.append(f'<line x1="{L}" y1="{Tm+ph}" x2="{L+pw}" y2="{Tm+ph}" '
                 f'stroke="#444" stroke-width="1.5"/>')
    # median marker (p50)
    mx = X(med)
    parts.append(f'<line x1="{mx:.1f}" y1="{Y(0.0):.1f}" x2="{mx:.1f}" y2="{Y(0.5):.1f}" '
                 f'stroke="#d1495b" stroke-width="1.2" stroke-dasharray="4 3"/>')
    parts.append(f'<line x1="{L}" y1="{Y(0.5):.1f}" x2="{mx:.1f}" y2="{Y(0.5):.1f}" '
                 f'stroke="#d1495b" stroke-width="1.2" stroke-dasharray="4 3"/>')
    parts.append(f'<text x="{mx+4:.1f}" y="{Y(0.5)-6:.1f}" font-size="11" '
                 f'fill="#d1495b">median={_num(med)} {unit}</text>')
    # p95 marker
    px = X(p95)
    parts.append(f'<line x1="{px:.1f}" y1="{Y(0.0):.1f}" x2="{px:.1f}" y2="{Y(0.95):.1f}" '
                 f'stroke="#8a6d3b" stroke-width="1" stroke-dasharray="2 3"/>')
    parts.append(f'<text x="{px+4:.1f}" y="{Y(0.95)+12:.1f}" font-size="10" '
                 f'fill="#8a6d3b">p95={_num(p95)} {unit}</text>')
    # the CDF step curve
    parts.append(f'<polyline points="{step}" fill="none" stroke="#2b6cb0" '
                 f'stroke-width="2"/>')
    # axis titles
    xlab = ("skew A−B" if signed else "|skew|") + f" ({unit})"
    parts.append(f'<text x="{L+pw/2:.0f}" y="{H-16}" text-anchor="middle" '
                 f'font-size="12">{xlab}</text>')
    parts.append(f'<text x="18" y="{Tm+ph/2:.0f}" text-anchor="middle" font-size="12" '
                 f'transform="rotate(-90 18 {Tm+ph/2:.0f})">cumulative fraction</text>')
    parts.append('</svg>')

    with open(path, "w") as fh:
        fh.write("\n".join(parts))
    return True


# ----------------------------- main -----------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Per-entry, timestamp-aligned diff of two SCADA YAML logs.")
    ap.add_argument("file_a")
    ap.add_argument("file_b")
    ap.add_argument("--time-field", metavar="PATH",
                    help="dotted field to use as the timestamp "
                         "(default: numeric entry-id key, else 'Timestamp')")
    ap.add_argument("--max-skew", type=float, metavar="SECONDS", default=None,
                    help="max time difference for two entries to be matched "
                         "(default: no cap)")
    ap.add_argument("--band", type=int, metavar="K", default=1000,
                    help="band half-width in entries: only align entries within K "
                         "positions of each other, giving O(n*K) instead of O(n*m) "
                         "(default: 1000). Set very large (>= max entry count) for the "
                         "exhaustive full-grid alignment.")
    ap.add_argument("--ignore", action="append", default=[], metavar="PATH",
                    help="dotted field path to ignore when diffing (repeatable)")
    ap.add_argument("--alias", action="append", default=[], metavar="FIELD=V1,V2,...",
                    help="treat the listed values of FIELD as equivalent, so they are "
                         "not reported as differences (repeatable; repeat the same "
                         "FIELD for separate groups). e.g. "
                         "--alias 'data_stream=RTU_PROXY_SHADOW_MSG,RTU_PROXY_MAIN_MSG'")
    ap.add_argument("--show-identical", action="store_true",
                    help="also list matched pairs that are identical")
    ap.add_argument("--cdf", nargs="?", const="skew_cdf.svg", default=None,
                    metavar="PATH",
                    help="write an SVG plot of the empirical CDF of matched-pair skew "
                         "(default file: skew_cdf.svg). Dependency-free, no matplotlib.")
    ap.add_argument("--cdf-abs", action="store_true",
                    help="plot the CDF of |skew| ('fraction matched within x') instead "
                         "of signed skew")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args(argv)

    c = C(on=not args.no_color and sys.stdout.isatty())
    ignore = set(args.ignore)

    aliases = {}
    for spec in args.alias:
        if "=" not in spec:
            print(f"error: --alias must be FIELD=V1,V2,...  (got: {spec!r})",
                  file=sys.stderr)
            return 2
        field, values = spec.split("=", 1)
        field = field.strip()
        members = frozenset(v.strip() for v in values.split(",") if v.strip())
        if len(members) < 2:
            print(f"error: --alias for {field!r} needs at least two values",
                  file=sys.stderr)
            return 2
        aliases.setdefault(field, []).append(members)

    try:
        ea = load_entries(args.file_a)
        eb = load_entries(args.file_b)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    ta = [entry_time(k, b, args.time_field) for k, b in ea]
    tb = [entry_time(k, b, args.time_field) for k, b in eb]

    if any(t is None for t in ta + tb):
        n_bad = sum(1 for t in ta + tb if t is None)
        print(c.yellow(f"warning: {n_bad} entr(y/ies) had no parseable timestamp; "
                       "they will not be matched."), file=sys.stderr)

    if args.band < 0:
        print("error: --band must be >= 0", file=sys.stderr)
        return 2

    pairs, k_used, bumped_to = align(ta, tb, args.max_skew, args.band)
    if bumped_to is not None:
        print(c.yellow(f"warning: band k={args.band} too narrow for a length gap of "
                       f"{abs(len(ea) - len(eb))}; widened to k={k_used}"),
              file=sys.stderr)
        band_note = f"band: k={k_used} entries (auto-widened from {args.band})"
    else:
        band_note = f"band: k={k_used} entries"

    n_changed, ua, ub = render(pairs, ea, eb, ta, tb,
                               os.path.basename(args.file_a),
                               os.path.basename(args.file_b),
                               ignore, aliases, c, args.show_identical,
                               band_note=band_note)

    if args.cdf is not None:
        skews = [ta[i] - tb[j] for i, j in pairs
                 if i is not None and j is not None
                 and ta[i] is not None and tb[j] is not None]
        if write_cdf_svg(skews, args.cdf, signed=not args.cdf_abs):
            print(f"  CDF plot written to {args.cdf}  ({len(skews)} pairs)")
        else:
            print(c.yellow("  no matched pairs with timestamps; CDF not written"),
                  file=sys.stderr)

    return 1 if (n_changed or ua or ub) else 0


if __name__ == "__main__":
    sys.exit(main())
