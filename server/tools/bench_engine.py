"""End-to-end accuracy of the whole engine (Kalman, position, zone, alert rule) for any number of nodes.

    python tools/bench_engine.py                                 # methods of this checkout
    python tools/bench_engine.py --server ../old/server --methods wls     # the same data on another checkout

Each run is one simulated hall with still devices, some inside and some in the corridor (behind a 6 dB wall). ASSUMED
conditions, not measured ones: each device transmits N(-4, 5) dB relative to the calibration phone, the true exponent is
2.2 to 3.0 while the hall uses 2.5, each board has a gain error of 2 dB, each link has 3.5 dB of shadowing and 30 % of the
devices have one link blocked by 12 dB. `--ideal` turns all of that off (2 dB shadowing stays). Real halls decide: use the survey page.
"""

import argparse
import copy
import math
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

W, H = 12.0, 8.0
LAYOUTS = {
    "3 nodes": [(0, 0), (12, 0), (6, 8)],
    "4 corners": [(0, 0), (12, 0), (0, 8), (12, 8)],
    "4 = 3 walls + 1 middle": [(0, 0), (12, 0), (6, 8), (6, 3.5)],
    "5 = corners + middle": [(0, 0), (12, 0), (0, 8), (12, 8), (6, 4)],
    "6 walls": [(0, 0), (6, 0), (12, 0), (0, 8), (6, 8), (12, 8)],
    "6 = corners + 2 middle": [(0, 0), (12, 0), (0, 8), (12, 8), (3.5, 4), (8.5, 4)],
    "8 = 6 walls + 2 middle": [(0, 0), (6, 0), (12, 0), (0, 8), (6, 8), (12, 8), (3.5, 4), (8.5, 4)],
}


def corridor(rng):
    t = rng.uniform(1, 3.5)
    return rng.choice([(-t, rng.uniform(0, H)), (W + t, rng.uniform(0, H)), (rng.uniform(0, W), -t),
                       (rng.uniform(0, W), H + t)])


def simulate(nodes, rng, ideal, inside, outside, windows):
    """[(true position, is inside, {(window, node): (median, count)})]"""
    n = 2.5 if ideal else rng.uniform(2.2, 3.0)
    gain = [0.0 if ideal else rng.gauss(0, 2) for _ in nodes]
    out = []
    for k in range(inside + outside):
        is_in = k < inside
        x, y = (rng.uniform(0.5, W - 0.5), rng.uniform(0.5, H - 0.5)) if is_in else corridor(rng)
        tx = 0.0 if ideal else rng.gauss(-4, 5)
        blocked = rng.randrange(len(nodes)) if not ideal and rng.random() < 0.3 else -1
        level = [-60 - 10 * n * math.log10(max(0.3, math.hypot(x - a, y - b))) + tx + gain[i]
                 + rng.gauss(0, 2 if ideal else 3.5) - (12 if i == blocked else 0) - (0 if is_in else 6)
                 for i, (a, b) in enumerate(nodes)]
        heard = {}
        for w in range(windows):
            for i, base in enumerate(level):
                s = [round(base + rng.gauss(0, 4) - (rng.uniform(8, 15) if rng.random() < 0.05 else 0)) for _ in range(7)]
                s = sorted(v for v in s if v >= -90)
                if s:
                    heard[w, i] = (s[(len(s) - 1) // 2], len(s))
        out.append(((x, y), is_in, heard))
    return out


def run(bh, nodes, method, devices, windows, folder):
    cfg = copy.deepcopy(bh["DEFAULTS"])
    cfg["room"].update(width=W, height=H)
    cfg["nodes"] = [{"id": f"n{i}", "label": "", "x": x, "y": y} for i, (x, y) in enumerate(nodes)]
    e = bh["Engine"](bh["Database"](str(Path(folder) / f"{time.time_ns()}.db")), cfg)
    if method != "wls":
        e.update_hall_params(e.hall["id"], method=method)
    e.db.conn.execute("PRAGMA synchronous=OFF")
    macs = [f"aa:00:00:00:{k // 256:02x}:{k % 256:02x}" for k in range(len(devices))]
    t0, spent = 1_000_000.0, 0.0
    for w in range(windows):
        for tick in range(3):
            for i in range(len(nodes)):
                if i % 3 == tick:  # the nodes are not synchronised
                    got = [{"mac": m, "rssi": d[2][w, i][0], "n": d[2][w, i][1], "addr_type": "public"}
                           for m, d in zip(macs, devices) if (w, i) in d[2]]
                    e.handle_scan(f"n{i}", {"seq": w, "devices": got}, ts=t0 + 3 * w + tick)
            s = time.perf_counter()
            e.tick(now=t0 + 3 * w + tick)
            spent += time.perf_counter() - s
    room = e.room
    res = []
    for m, (at, is_in, _) in zip(macs, devices):
        d = e.devices.get(m)
        pos = d.position if d else None
        zone = bh["zone_at"](*at, W, H, room["zone_rows"], room["zone_cols"])
        res.append((is_in, math.dist((pos["x"], pos["y"]), at) if pos else None, bool(pos) and d.zone == zone,
                    bool(d and d.suspicious), bool(pos) and math.dist((pos["x"], pos["y"]), at) <= pos["error"],
                    zone in [z for z, _ in (pos or {}).get("zones") or []]))
    return res, spent / (3 * windows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=str(Path(__file__).resolve().parents[1]), help="server folder of the checkout to test")
    ap.add_argument("--methods", nargs="+", default=["wls", "probability"])
    ap.add_argument("--halls", type=int, default=20, help="simulated halls per layout (40 devices inside, 20 in the corridor each)")
    ap.add_argument("--windows", type=int, default=15, help="scan windows of 3 s")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--layouts", nargs="+", default=[""], help="only layouts whose name contains one of these")
    ap.add_argument("--ideal", action="store_true")
    a = ap.parse_args()
    sys.path.insert(0, a.server)
    from bluehanded.config import DEFAULTS
    from bluehanded.db import Database
    from bluehanded.engine import Engine
    from bluehanded.tracking import zone_at
    bh = {"DEFAULTS": DEFAULTS, "Database": Database, "Engine": Engine, "zone_at": zone_at}
    print(f"{'layout':25}{'method':13}{'mean m':>7}{'median':>8}{'p90':>7}{'zone ok':>9}{'in top 3':>10}{'in circle':>11}"
          f"{'alert inside':>14}{'alert corridor':>16}{'tick ms':>9}")
    with tempfile.TemporaryDirectory() as folder:
        for name, nodes in LAYOUTS.items():
            if not any(k in name for k in a.layouts):
                continue
            for method in a.methods:
                rng, res, ms = random.Random(a.seed), [], []
                for _ in range(a.halls):
                    r, t = run(bh, nodes, method, simulate(nodes, rng, a.ideal, 40, 20, a.windows), a.windows, folder)
                    res += r
                    ms.append(1000 * t)
                ins = [r for r in res if r[0]]
                err = sorted(r[1] for r in ins if r[1] is not None)
                share = lambda rows, k: 100 * sum(r[k] for r in rows) / len(rows)  # noqa: E731
                print(f"{name:25}{method:13}{statistics.mean(err):7.2f}{statistics.median(err):8.2f}{err[int(0.9 * len(err))]:7.2f}"
                      f"{share(ins, 2):8.0f}%{share(ins, 5):9.0f}%{share(ins, 4):10.0f}%{share(ins, 3):13.0f}%"
                      f"{share([r for r in res if not r[0]], 3):15.0f}%{statistics.mean(ms):9.1f}", flush=True)


if __name__ == "__main__":
    main()
