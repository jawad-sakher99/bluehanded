"""Position smoothing, zones and MAC stitching (design: docs/localization-design.md sections 5, 6, 9)."""

from __future__ import annotations

import math

import numpy as np

OUTSIDE = "Outside"
AUTO_CELL_M = 3.0


# ------------------------------------------------------------------ Kalman on (x, y, vx, vy)
class PositionKalman:
    """Constant-velocity Kalman filter. Measurement noise per update comes from the WLS fit quality."""

    def __init__(self, sigma_a: float = 0.3, sigma_m: float = 1.0, reset_after_s: float = 45.0):
        self.sigma_a, self.sigma_m, self.reset_after_s = sigma_a, sigma_m, reset_after_s
        self.s: np.ndarray | None = None  # [x, y, vx, vy]
        self.p = np.eye(4)
        self.t = 0.0

    def reset(self) -> None:
        self.s = None

    def update(self, t: float, x: float, y: float, rms: float = 0.0) -> tuple[float, float]:
        r = self.sigma_m**2 + rms**2
        if self.s is None or t - self.t > self.reset_after_s:
            self.s = np.array([x, y, 0.0, 0.0])
            self.p = np.diag([r, r, 1.0, 1.0])
        else:
            dt = max(t - self.t, 1e-3)
            f = np.eye(4)
            f[0, 2] = f[1, 3] = dt
            q1 = self.sigma_a**2 * np.array([[dt**4 / 4, dt**3 / 2], [dt**3 / 2, dt**2]])
            q = np.zeros((4, 4))
            q[np.ix_([0, 2], [0, 2])] = q1
            q[np.ix_([1, 3], [1, 3])] = q1
            self.s = f @ self.s
            self.p = f @ self.p @ f.T + q
            h = np.zeros((2, 4))
            h[0, 0] = h[1, 1] = 1.0
            gain = self.p @ h.T @ np.linalg.inv(h @ self.p @ h.T + r * np.eye(2))
            self.s = self.s + gain @ (np.array([x, y]) - h @ self.s)
            self.p = (np.eye(4) - gain @ h) @ self.p
        self.t = t
        return float(self.s[0]), float(self.s[1])


# ------------------------------------------------------------------ zones
def zone_grid(width: float, height: float, rows: int = 0, cols: int = 0) -> tuple[int, int]:
    """(rows, cols); 0 means automatic cells of about 3 x 3 m."""
    return (rows or max(1, round(height / AUTO_CELL_M)), cols or max(1, round(width / AUTO_CELL_M)))


def zone_name(row: int, col: int) -> str:
    return f"Row {row}, Col {col}"


def zone_cell(x: float, y: float, width: float, height: float, rows: int, cols: int) -> tuple[int, int] | None:
    """1-based (row, col) of a point, None if it is outside the hall."""
    if not (0 <= x <= width and 0 <= y <= height):
        return None
    return (min(rows, int(y / (height / rows)) + 1), min(cols, int(x / (width / cols)) + 1))


def zone_at(x: float, y: float, width: float, height: float, rows: int, cols: int) -> str:
    cell = zone_cell(x, y, width, height, rows, cols)
    return zone_name(*cell) if cell else OUTSIDE


def _margin(x: float, y: float, cell, width: float, height: float, rows: int, cols: int) -> float:
    """How far (m) the point is inside `cell` (for Outside: how far outside the hall)."""
    if cell is None:
        return max(-x, x - width, -y, y - height)
    row, col = cell
    cw, ch = width / cols, height / rows
    return min(x - (col - 1) * cw, col * cw - x, y - (row - 1) * ch, row * ch - y)


class ZoneTracker:
    """Zone of one device with hysteresis: it changes only when the point is `margin_m` inside the new
    cell, or after `confirm` consecutive updates in the same new cell."""

    def __init__(self, margin_m: float = 0.5, confirm: int = 3):
        self.margin_m, self.confirm = margin_m, confirm
        self.cell: tuple[int, int] | None = None
        self.started = False
        self._cand: tuple | None = None
        self._count = 0

    @property
    def name(self) -> str:
        return zone_name(*self.cell) if self.cell else OUTSIDE

    def update(self, x: float, y: float, width: float, height: float, rows: int, cols: int) -> str:
        cell = zone_cell(x, y, width, height, rows, cols)
        if not self.started or cell == self.cell:
            self.cell, self.started, self._cand, self._count = cell, True, None, 0
        else:
            self._count = self._count + 1 if cell == self._cand else 1
            self._cand = cell
            if (_margin(x, y, cell, width, height, rows, cols) >= self.margin_m
                    or self._count >= self.confirm):
                self.cell, self._cand, self._count = cell, None, 0
        return self.name

    def set_cell(self, cell: tuple[int, int] | None) -> None:
        """Used for approximate fixes: the zone of the strongest node, no hysteresis."""
        self.cell, self.started, self._cand, self._count = cell, True, None, 0


# ------------------------------------------------------------------ MAC stitching
def same_device(a: dict, b: dict) -> bool:
    """Do two advertisements look like the same physical device with a rotated MAC?

    Needs at least one matching feature and no conflicting one. Features: name, manufacturer
    (company_id + mfg_type) and appearance. A feature missing on either side is neutral.
    """
    matches = 0
    for key in ("name", "company_id", "mfg_type", "appearance"):
        va, vb = a.get(key), b.get(key)
        if va is None or vb is None:
            continue
        if va != vb:
            return False
        matches += 1
    return matches > 0


def dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])
