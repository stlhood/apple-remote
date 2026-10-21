#!/usr/bin/env python3
"""Group touch packets from a probe.py log into gestures and decode positions."""
import re, sys

def s12(v):
    return v - 4096 if v & 0x800 else v

pk, seen = [], set()
for l in open(sys.argv[1]):
    m = re.match(r'\s*([\d.]+) hid0023 len=\s*(\d+) (.*)', l)
    if not m:
        continue
    d = bytes.fromhex(m[3].replace(' ', ''))
    if d in seen:
        continue
    seen.add(d)
    pk.append((float(m[1]), d))
segs, cur = [], []
for t, d in pk:
    if cur and t - cur[-1][0] > 0.8:
        segs.append(cur); cur = []
    cur.append((t, d))
if cur:
    segs.append(cur)
for i, s in enumerate(segs):
    kinds = sorted({len(d) for _, d in s}); btn = sorted({d[1] for _, d in s})
    xs, ys = [], []
    for _, d in s:
        if len(d) >= 13 and d[5] & 1 and d[9]:
            xs.append(s12(d[6] | (d[7] & 0xf) << 8)); ys.append(s12(d[7] >> 4 | d[8] << 4))
    rng = lambda a: f'{min(a):6d}..{max(a):6d} first {a[0]:6d} last {a[-1]:6d}' if a else '-'
    print(f'#{i} {s[0][0]:5.1f}-{s[-1][0]:5.1f}s n={len(s):3d} lens={kinds} btn={[hex(b) for b in btn]}\n     X {rng(xs)}\n     Y {rng(ys)}')
