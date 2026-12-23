"""Fingerprinting: weighted kNN in RSSI space, and a leave-one-out comparison with WLS
(design: docs/localization-design.md section 7)."""

from __future__ import annotations

import math

from .localization import Anchor, locate
from .probmap import locate_map
from .rssi import PathLossModel
from .tracking import zone_at

MISSING_DBM = -100.0  # a node that heard nothing


def _vec(v: dict, node_ids: list[str]) -> list[float]:
    return [float(v.get(n, MISSING_DBM)) for n in node_ids]


def knn_locate(rssi: dict, points: list[dict], k: int = 3) -> tuple[float, float] | None:
    """Position = mean of the k nearest survey points, weighted by 1/(distance + 1).

    `rssi` is {node_id: dBm}; each point is {"x", "y", "vector": {node_id: dBm}}. Missing nodes count as -100 dBm.
    """
    if not points:
        return None
    ids = sorted(set(rssi) | {n for p in points for n in p["vector"]})
    q = _vec(rssi, ids)
    scored = sorted(((math.dist(q, _vec(p["vector"], ids)), p) for p in points),
                    key=lambda t: t[0])[:max(1, k)]
    w = [1.0 / (d + 1.0) for d, _ in scored]
    return (sum(wi * p["x"] for wi, (_, p) in zip(w, scored)) / sum(w),
            sum(wi * p["y"] for wi, (_, p) in zip(w, scored)) / sum(w))


def wls_from_vector(rssi: dict, nodes: dict[str, tuple[float, float]], model: PathLossModel,
                    width: float, height: float, outlier_ratio: float = 3.0) -> tuple[float, float] | None:
    anchors = [Anchor(n, nodes[n][0], nodes[n][1], model.distance(r), r)
               for n, r in rssi.items() if n in nodes and r > MISSING_DBM]
    pos = locate(anchors, width, height, outlier_ratio)
    return (pos.x, pos.y) if pos else None


def evaluate(points: list[dict], nodes: dict[str, tuple[float, float]], model: PathLossModel,
             width: float, height: float, rows: int, cols: int, k: int = 3,
             outlier_ratio: float = 3.0, floor_dbm: float = -90.0) -> dict:
    """Leave-one-out: each point is predicted from the others (kNN) or from its own vector (WLS, probability map)."""
    out = {"points": len(points)}
    for name in ("fingerprint", "wls", "probability", "nearest", "combined"):
        errs, hits = [], 0
        for i, p in enumerate(points):
            if name == "fingerprint":
                est = knn_locate(p["vector"], points[:i] + points[i + 1:], k)
            elif name in ("probability", "combined"):
                heard = {n: r for n, r in p["vector"].items() if n in nodes and r > MISSING_DBM}
                silent = [n for n, r in p["vector"].items() if n in nodes and r <= MISSING_DBM]
                fix = locate_map(heard, silent, nodes, model, width, height, floor_dbm, inside_hint=True,
                                 pull=name == "combined")
                est = (fix.pos.x, fix.pos.y) if fix else None
            elif name == "nearest":
                heard = {n: r for n, r in p["vector"].items() if n in nodes and r > MISSING_DBM}
                est = nodes[max(heard, key=heard.get)] if heard else None
            else:
                est = wls_from_vector(p["vector"], nodes, model, width, height, outlier_ratio)
            if est is None:
                continue
            errs.append(math.dist(est, (p["x"], p["y"])))
            hits += zone_at(*est, width, height, rows, cols) == zone_at(p["x"], p["y"], width, height, rows, cols)
        out[name] = ({"mean_error_m": sum(errs) / len(errs), "zone_accuracy": hits / len(errs), "n": len(errs)}
                     if errs else None)
    return out
