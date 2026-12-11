"""Accuracy of the old and the new localization pipeline on the same simulated data.

    python tools/bench_localization.py --baseline old_localization.py     # old = localization.py of an older commit

Per trial: a still device at a random point; 10 scan windows of 7 RSSI samples per node (log-normal shadowing fixed per
link, fast fading, 5 % deep fades, samples under -90 dBm dropped); optionally one link blocked by -12 dB.
Old: mean RSSI -> Kalman -> distance -> old solver -> exponential smoothing. New: median RSSI -> Kalman -> distance
(weights from the sample count) -> new solver -> position Kalman.
"""

import argparse
import importlib.util
import math
import random
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bluehanded import localization as new  # noqa: E402
from bluehanded.rssi import Kalman1D, PathLossModel  # noqa: E402
from bluehanded.tracking import PositionKalman, zone_at, zone_grid  # noqa: E402

LAYOUTS = {
    "4 corners 12x8": (12, 8, [(0, 0), (12, 0), (0, 8), (12, 8)]),
    "5 nodes, irregular 12x8": (12, 8, [(1, 0.5), (11, 1), (6, 7.5), (0.5, 5), (11.5, 6)]),
    "6 nodes 18x10": (18, 10, [(0, 0), (9, 0), (18, 0), (0, 10), (9, 10), (18, 10)]),
}


def load_old(path):
    spec = importlib.util.spec_from_file_location("old_localization", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses looks the module up
    spec.loader.exec_module(mod)
    return mod


def run(layout, old, trials, blocked, seed):
    w, h, nodes = layout
    model, rng = PathLossModel(-60, 2.5), random.Random(seed)
    rows, cols = zone_grid(w, h)
    res = {"old": [], "new": []}
    zone_ok = {"old": 0, "new": 0}
    for _ in range(trials):
        x, y = rng.uniform(0.5, w - 0.5), rng.uniform(0.5, h - 0.5)
        bad = rng.randrange(len(nodes))  # the node whose link is blocked in this trial
        bias = [rng.gauss(0, 2.0) - (12 if blocked and i == bad else 0) for i in range(len(nodes))]
        kal_o = [Kalman1D() for _ in nodes]
        kal_n = [Kalman1D() for _ in nodes]
        pk, ema = PositionKalman(), None
        ok_o = ok_n = False
        for t in range(10):
            a_old, a_new = [], []
            for i, (nx, ny) in enumerate(nodes):
                d = math.hypot(x - nx, y - ny)
                s = []
                for _ in range(7):
                    r = model.rssi(d) + bias[i] + rng.gauss(0, 4.0) - (rng.uniform(8, 15) if rng.random() < 0.05 else 0)
                    if round(r) >= -90:
                        s.append(round(r))
                if not s:
                    continue
                mean, med = sum(s) / len(s), statistics.median(s)
                fo, fn = kal_o[i].update(mean), kal_n[i].update(med)
                a_old.append(old.Anchor(f"n{i}", nx, ny, model.distance(fo), fo))
                a_new.append(new.Anchor(f"n{i}", nx, ny, model.distance(fn), fn, len(s)))
            if len(a_old) < 3:
                break
            po = old.locate(a_old, w, h)
            ema = (po.raw_x, po.raw_y) if ema is None else (0.3 * po.raw_x + 0.7 * ema[0], 0.3 * po.raw_y + 0.7 * ema[1])
            pn = new.locate(a_new, w, h)
            fx, fy = pk.update(3.0 * t, pn.raw_x, pn.raw_y, pn.rms)
            ok_o, ok_n = True, True
        if ok_o:
            res["old"].append(math.dist(ema, (x, y)))
            res["new"].append(math.dist((fx, fy), (x, y)))
            truth = zone_at(x, y, w, h, rows, cols)
            zone_ok["old"] += zone_at(*ema, w, h, rows, cols) == truth
            zone_ok["new"] += zone_at(fx, fy, w, h, rows, cols) == truth
    return res, zone_ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", required=True, help="old localization.py (e.g. git show <commit>:server/bluehanded/localization.py)")
    ap.add_argument("--trials", type=int, default=400)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    old = load_old(a.baseline)
    print(f"{'layout':26}{'blocked link':>13}{'method':>7}{'mean m':>8}{'median m':>9}{'p90 m':>7}{'zone ok':>9}")
    for name, layout in LAYOUTS.items():
        for blocked in (False, True):
            res, zok = run(layout, old, a.trials, blocked, a.seed)
            for k in ("old", "new"):
                e = sorted(res[k])
                print(f"{name:26}{('yes' if blocked else 'no'):>13}{k:>7}{statistics.mean(e):8.2f}{statistics.median(e):9.2f}"
                      f"{e[int(0.9 * len(e))]:7.2f}{100 * zok[k] / len(e):8.0f}%")


if __name__ == "__main__":
    main()
