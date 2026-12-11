"""Device localization from per-node distance estimates (report 4.5, design: docs/localization-design.md).

- 3+ nodes: weighted least squares  x* = argmin sum_i w_i (||x - p_i|| - d_i)^2,  w_i = k_i / d_i^2,
  solved with damped Gauss-Newton (Levenberg-Marquardt, the idea of Yazan's patch), inside the area around
  the strongest node, after dropping nodes whose residual is far above the others.
- Fewer than 3 usable nodes: no x,y solve. The result is the strongest node's position, marked approximate.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

D_FLOOR = 0.3  # m: a node at ~0 m must not take all the weight
OUTLIER_MIN_M = 1.5  # a node is only dropped if its residual is also larger than this
NEIGHBOURS = 2  # the strongest node plus this many nearest nodes bound the search area
REGION_PAD_M = 2.0
LM_ITERS = 25
COLLINEAR_RATIO = 0.05  # second/first singular value of the node layout below which nodes are "in a line"
COLLINEAR_MIN_ERROR_M = 2.0


@dataclass
class Anchor:
    node_id: str
    x: float
    y: float
    distance: float  # estimated distance from this node (m)
    rssi: float  # filtered RSSI: the strongest node is the start of the search
    count: int = 1  # samples behind the median of this link (k_i)


@dataclass
class Position:
    x: float
    y: float
    error: float  # rough uncertainty radius in metres
    method: str
    raw_x: float  # unclamped estimate, can be outside the room (used for the "inside" test)
    raw_y: float
    nearest_node: str
    nearest_distance: float
    approximate: bool = False  # True: fewer than 3 nodes, x,y is only the strongest node
    rms: float = 0.0  # weighted RMS residual of the fit (m); measurement noise of the position Kalman
    used: tuple = ()  # ids of the nodes that took part in the final fit


def weights(anchors: list[Anchor]) -> np.ndarray:
    """w_i = k_i / d_i^2: more samples and a stronger (closer) signal weigh more."""
    k = np.array([max(a.count, 1) for a in anchors], dtype=float)
    d = np.array([max(a.distance, D_FLOOR) for a in anchors])
    return k / d**2


def _search_box(anchors: list[Anchor]) -> tuple[float, float, float, float]:
    """Bounding box of the strongest node and its nearest nodes, grown by max(2 m, 1.25 d_strongest)."""
    s = max(anchors, key=lambda a: a.rssi)
    others = sorted((a for a in anchors if a is not s), key=lambda a: np.hypot(a.x - s.x, a.y - s.y))
    group = [s] + others[:NEIGHBOURS]
    pad = max(REGION_PAD_M, 1.25 * s.distance)
    xs, ys = [a.x for a in group], [a.y for a in group]
    return min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad


def _lm(p: np.ndarray, d: np.ndarray, w: np.ndarray, start: np.ndarray, box, iters: int = LM_ITERS) -> np.ndarray:
    """Damped Gauss-Newton (Levenberg-Marquardt) minimising sum w_i (||x - p_i|| - d_i)^2 inside `box`."""
    lo, hi = np.array(box[:2]), np.array(box[2:])

    def cost(pt: np.ndarray) -> float:
        r = np.linalg.norm(pt - p, axis=1) - d
        return float(np.sum(w * r * r))

    x = np.clip(start.astype(float), lo, hi)
    cur = cost(x)
    lam = 1e-2
    for _ in range(iters):
        diff = x - p
        ranges = np.maximum(np.linalg.norm(diff, axis=1), 1e-6)
        jac = diff / ranges[:, None]
        r = ranges - d
        jw = jac * w[:, None]
        try:
            step = np.linalg.solve(jac.T @ jw + lam * np.eye(2), jw.T @ r)
        except np.linalg.LinAlgError:
            lam *= 10.0
            continue
        cand = np.clip(x - step, lo, hi)
        c = cost(cand)
        if c < cur:
            moved = float(np.linalg.norm(cand - x))
            x, cur, lam = cand, c, max(lam * 0.3, 1e-6)
            if moved < 1e-4:
                break
        else:
            lam = min(lam * 10.0, 1e6)
    return x


def _collinear(p: np.ndarray) -> bool:
    s = np.linalg.svd(p - p.mean(axis=0), compute_uv=False)
    return s[0] < 1e-9 or s[1] / s[0] < COLLINEAR_RATIO


def _off_line_start(p: np.ndarray, start: np.ndarray) -> np.ndarray:
    """Collinear nodes: a start on their line can never leave it (the gradient across the line is 0),
    so nudge it sideways; the solver then finds the real distance from the line (the sign stays unknown)."""
    perp = np.linalg.svd(p - p.mean(axis=0))[2][1]
    return start + 0.5 * perp


def solve(anchors: list[Anchor], outlier_ratio: float = 3.0) -> tuple[np.ndarray, list[Anchor], float]:
    """WLS fit with outlier rejection. Returns (x, anchors used, weighted rms residual). Needs 3+ anchors."""
    box = _search_box(anchors)
    used = list(anchors)
    w = weights(used)
    p0 = np.array([[a.x, a.y] for a in used])
    start = np.average(p0, axis=0, weights=w)
    if _collinear(p0):
        start = _off_line_start(p0, start)
    x = _lm(p0, np.array([a.distance for a in used]), w, start, box)
    while len(used) > 3:
        p = np.array([[a.x, a.y] for a in used])
        d = np.array([a.distance for a in used])
        r = np.abs(np.linalg.norm(x - p, axis=1) - d)
        worst = int(np.argmax(r))
        rest = np.median(np.delete(r, worst))
        if r[worst] <= max(OUTLIER_MIN_M, outlier_ratio * max(rest, 0.3)):
            break
        del used[worst]
        p, d, w = np.delete(p, worst, axis=0), np.delete(d, worst), np.delete(w, worst)
        x = _lm(p, d, w, x, box)
    p = np.array([[a.x, a.y] for a in used])
    d = np.array([a.distance for a in used])
    w = weights(used)
    r = np.linalg.norm(x - p, axis=1) - d
    return x, used, float(np.sqrt(np.sum(w * r * r) / np.sum(w)))


def locate(anchors: list[Anchor], width: float, height: float, outlier_ratio: float = 3.0) -> Position | None:
    if not anchors:
        return None
    anchors = sorted(anchors, key=lambda a: a.distance)
    nearest = anchors[0]

    if len(anchors) < 3:
        strongest = max(anchors, key=lambda a: a.rssi)
        return Position(x=strongest.x, y=strongest.y, raw_x=strongest.x, raw_y=strongest.y,
                        error=max(strongest.distance, 1.0), method="approximate",
                        nearest_node=nearest.node_id, nearest_distance=float(nearest.distance),
                        approximate=True, used=(strongest.node_id,))

    sol, used, rms = solve(anchors, outlier_ratio)
    x, y = float(sol[0]), float(sol[1])
    err, method = max(0.5, rms), "trilateration"
    if _collinear(np.array([[a.x, a.y] for a in used])):
        # The mirror position across the line cannot be known: the point is on the line, the error is large.
        err, method = max(err, COLLINEAR_MIN_ERROR_M), "collinear"
    return Position(
        x=float(min(max(x, 0.0), width)), y=float(min(max(y, 0.0), height)),
        raw_x=x, raw_y=y, error=float(err), method=method,
        nearest_node=nearest.node_id, nearest_distance=float(nearest.distance),
        rms=rms, used=tuple(a.node_id for a in used))
