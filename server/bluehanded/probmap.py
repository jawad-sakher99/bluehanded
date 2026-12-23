"""Probability map: position of a device as a probability over the hall floor (design: docs/localization-design.md section 13).

The hall and a margin around it are cut into cells. For every cell, and for several possible transmit strengths of the
device, the map asks: how likely are the RSSI values that the nodes report, and how likely is the silence of the nodes
that hear nothing? Works with any number of nodes: each one adds what it knows, and with few nodes the map
is simply wider (a larger error radius).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from .localization import D_FLOOR, Position
from .rssi import PathLossModel
from .tracking import zone_name

MARGIN_M = 3.0  # the map also covers this much around the hall, so a device in the corridor can be placed there
CELL_M = 0.4
MAX_CELLS = 6000  # large halls use larger cells: the Pi must keep up
OUTSIDE_PRIOR = 0.3  # a cell outside the hall is this likely relative to one inside, before any reading
TX_STEP_DB = 3.0
TX_RANGE_DB = (-18.0, 12.0)  # device weaker / stronger than the phone used for P0
TX_SIGMA_DB = 6.0
LINK_SIGMA_DB = 5.0  # shadowing and leftover noise of one link after the Kalman filter
STUDENT_NU = 4.0  # heavy tails: one blocked link bends the map a little instead of deciding it
WALL_DB = 4.0  # a device in the corridor arrives about this much weaker (its wall is unknown: kept low)
PULL_M = 1.5  # method "combined": how far the pull of a strong node reaches
PULL_DB = 3.0  # ...and how fast it fades for weaker nodes
PULL_FLOOR = 0.05  # ...so that a place far from every node stays possible
SILENT_FLOOR = 0.1  # chance that a node misses a device for another reason than distance


@dataclass
class Fix:
    pos: Position
    p_inside: float  # probability that the device is inside the hall
    spread: float  # standard deviation per axis (m): measurement noise for the position Kalman
    shares: dict  # method "combined": probability that each node is the nearest one
    zones: list  # the most probable zones: [(name, probability given that it is inside), ...]


@lru_cache(maxsize=4)
def _grid(width: float, height: float):
    area = (width + 2 * MARGIN_M) * (height + 2 * MARGIN_M)
    cell = max(CELL_M, math.sqrt(area / MAX_CELLS))
    xs = np.arange(-MARGIN_M + cell / 2, width + MARGIN_M, cell)
    ys = np.arange(-MARGIN_M + cell / 2, height + MARGIN_M, cell)
    gx, gy = (a.ravel() for a in np.meshgrid(xs, ys))
    inside = (gx >= 0) & (gx <= width) & (gy >= 0) & (gy <= height)
    return gx, gy, inside


def inside_threshold(nodes: list[tuple[float, float]], width: float, height: float) -> float:
    """P(inside) needed for an alert when the hall does not set one, from the node layout.

    With nodes on the walls only, a weak device inside and a strong one in the corridor look the same, so more
    certainty is needed. A node in the middle is far from every corridor and settles it.
    """
    depth = min(1.5, 0.2 * min(width, height))
    middle = sum(depth <= x <= width - depth and depth <= y <= height - depth for x, y in nodes)
    return 0.75 if middle == 0 else 0.6 if middle == 1 else 0.5


@lru_cache(maxsize=256)
def _log_distance(width: float, height: float, x: float, y: float) -> np.ndarray:
    gx, gy, _ = _grid(width, height)
    return np.log10(np.maximum(np.hypot(gx - x, gy - y), D_FLOOR))


def probability_map(heard: dict[str, float], silent: set[str] | list[str], nodes: dict[str, tuple[float, float]],
                    model: PathLossModel, width: float, height: float, floor_dbm: float) -> np.ndarray:
    """Probability of every map cell. `heard` = {node: filtered dBm}, `silent` = working nodes that hear nothing."""
    _, _, inside = _grid(width, height)
    wall = np.where(inside, 0.0, WALL_DB)[None, :]
    tx = np.arange(TX_RANGE_DB[0], TX_RANGE_DB[1] + 0.1, TX_STEP_DB)[:, None]
    logp = np.where(inside, 0.0, math.log(OUTSIDE_PRIOR))[None, :] - tx**2 / (2 * TX_SIGMA_DB**2)
    for nid, rssi in heard.items():
        mu = model.rssi_at_1m + tx - wall - 10.0 * model.n * _log_distance(width, height, *nodes[nid])[None, :]
        z = (rssi - mu) / LINK_SIGMA_DB
        logp = logp - (STUDENT_NU + 1) / 2 * np.log1p(z * z / STUDENT_NU)
    for nid in silent:
        mu = model.rssi_at_1m + tx - wall - 10.0 * model.n * _log_distance(width, height, *nodes[nid])[None, :]
        z = np.clip((floor_dbm - mu) / LINK_SIGMA_DB, -30, 30)
        below = 1.0 / (1.0 + np.exp(-1.702 * z))  # logistic approximation of the normal CDF
        logp = logp + np.log(SILENT_FLOOR + (1 - SILENT_FLOOR) * below)
    p = np.exp(logp - logp.max()).sum(axis=0)
    return p / p.sum()


def _pull(heard: dict[str, float], nodes: dict[str, tuple[float, float]], width: float, height: float) -> np.ndarray:
    """Soft preference for places near the nodes that hear the device best, by how strong each one is."""
    gx, gy, _ = _grid(width, height)
    best = max(heard.values())
    w = {nid: math.exp((r - best) / PULL_DB) for nid, r in heard.items()}
    total = sum(w.values())
    g = sum(w[nid] / total * np.exp(-((gx - nodes[nid][0]) ** 2 + (gy - nodes[nid][1]) ** 2) / (2 * PULL_M**2))
            for nid in heard)
    return g + PULL_FLOOR


def _shares(q: np.ndarray, nodes: dict[str, tuple[float, float]], width: float, height: float) -> dict[str, float]:
    gx, gy, _ = _grid(width, height)
    ids = list(nodes)
    nearest = np.argmin([np.hypot(gx - nodes[i][0], gy - nodes[i][1]) for i in ids], axis=0)
    mass = np.bincount(nearest, weights=q, minlength=len(ids))
    return {i: float(m) for i, m in zip(ids, mass)}


def _top_zones(p: np.ndarray, width: float, height: float, rows: int, cols: int, count: int = 3) -> list:
    gx, gy, inside = _grid(width, height)
    row = np.minimum(rows - 1, (gy[inside] / (height / rows)).astype(int))
    col = np.minimum(cols - 1, (gx[inside] / (width / cols)).astype(int))
    mass = np.bincount(row * cols + col, weights=p[inside], minlength=rows * cols) / max(p[inside].sum(), 1e-12)
    return [(zone_name(int(i) // cols + 1, int(i) % cols + 1), round(float(mass[i]), 3))
            for i in np.argsort(-mass)[:count]]


def locate_map(heard: dict[str, float], silent, nodes: dict[str, tuple[float, float]], model: PathLossModel,
               width: float, height: float, floor_dbm: float, grid: tuple[int, int] = (1, 1),
               inside_hint: bool | None = None, pull: bool = False) -> Fix | None:
    """Best position from the map; `grid` = zone (rows, cols). `inside_hint` forces the inside or the outside part (the engine smooths that choice)."""
    if not heard:
        return None
    gx, gy, inside = _grid(width, height)
    p = probability_map(heard, silent, nodes, model, width, height, floor_dbm)
    p_in = float(p[inside].sum())
    use_inside = p_in >= 0.5 if inside_hint is None else inside_hint
    q = np.where(inside == use_inside, p, 0.0)
    if pull and use_inside:
        q = q * _pull(heard, nodes, width, height)
    q /= q.sum()
    if use_inside:
        x, y = float(q @ gx), float(q @ gy)  # the mean has the smallest expected error
    else:
        best = int(q.argmax())  # the outside ring surrounds the hall: its mean could fall inside
        x, y = float(gx[best]), float(gy[best])
    r = np.hypot(gx - x, gy - y)
    order = np.argsort(r)
    radius = float(r[order][min(np.searchsorted(np.cumsum(q[order]), 0.68), len(r) - 1)])
    strongest = max(heard, key=heard.get)
    near = math.hypot(x - nodes[strongest][0], y - nodes[strongest][1])
    pos = Position(x=min(max(x, 0.0), width), y=min(max(y, 0.0), height), raw_x=x, raw_y=y,
                   error=max(0.5, radius), method="probability", nearest_node=strongest,
                   nearest_distance=near, used=tuple(heard))
    return Fix(pos, p_in, math.sqrt(float(q @ (r * r)) / 2),
               _shares(q, nodes, width, height) if pull and use_inside else {},
               _top_zones(p, width, height, *grid))
