# Localization design (better-localization)

Goal: a position and a zone for every BLE device, from RSSI measured by 3 or more ESP32 nodes placed freely
(any layout, set in Admin > Nodes). This document is the specification: every formula, its symbols, the defaults and the reason.
The code follows it; the tests check it.

Notation: node `i` stands at `p_i = (x_i, y_i)` metres (front-left corner of the hall = origin, x to the right, y to the back).
The device is at `x = (x, y)`. All per-hall values are stored in the `halls` table and edited in Admin > Halls.

## 1. What a node sends (firmware env `node`)

In one scan window (`scan_seconds`, default 3 s) a node hears the same device many times. It keeps all samples and sends

```
rssi = median(samples)      n = number of samples      max = max(samples)
```

**Why the median and not the mean:** BLE RSSI has deep fades (a body in the way, multipath). A fade of -15 dB in one of
eight samples moves the mean by about 2 dB, which is 25 % of distance at n = 2.5; the median ignores it.
`n` is sent so the server can trust a link with 12 samples more than one with 1.

The server keeps the existing 1D Kalman filter per (device, node) on the sequence of window medians
(`q = 0.5`, `r = 8.0`, global settings, unchanged).

## 2. RSSI to distance

```
d_i = 10 ^ ((P0 - RSSI_i) / (10 n))                       RSSI_i = Kalman-filtered median
```

| Symbol | Meaning | Default | Where |
|---|---|---|---|
| `P0` | RSSI at 1 m (dBm), measured by hand with a real phone | -60 | per hall (`rssi_at_1m`) |
| `n` | path loss exponent (2 free space, 2.5 to 4 indoors) | 2.5 | per hall (`path_loss_n`) |

Both can be typed by hand. `n` can also be fitted automatically (section 8). `P0` is never changed automatically:
the node-to-node beacons use a different antenna and TX power than a student's phone, so only the slope is transferable.

## 3. Gating and outlier rejection

For one device at one tick:

1. **Fresh links only.** Use node `i` only if it heard the device within `stale_s` seconds (default 15, global) and is enabled in this hall.
2. **Neighbourhood.** The strongest node `s` (largest RSSI) is the anchor of the search. Take `s` and its two geometrically nearest usable nodes.
   The solution is limited to the bounding box of these three nodes, grown by `max(2 m, 1.25 d_s)`.
   The start point is the weight-centroid of the nodes (section 4), which lies next to `s`.
   This is a helper against false minima of the circle equations, not a weight: nodes outside the neighbourhood still take part in the fit.
3. **Outliers.** After the first solve, with `r_i = | ||x - p_i|| - d_i |`:
   drop the node with the largest `r_i` if `r_i > max(1.5 m, ratio * median(r_j for the other nodes))`, then solve again.
   Repeat while at least 4 nodes remain (3 nodes fit exactly, so a bad one cannot be told apart).
   `ratio` = `outlier_ratio`, per hall, default **3.0**. The 1.5 m floor stops it from dropping nodes over small noise.
4. **Fewer than 3 usable nodes:** no x,y solve (it would be a guess). The position is the strongest node's position and
   the point is marked **approximate** (hollow marker, uncertainty = `d_s`). The zone is the zone of that node's position.

## 4. Position: weighted least squares

```
x* = argmin_x  sum_i  w_i ( ||x - p_i|| - d_i )^2          w_i = k_i / max(d_i, 0.3)^2
```

`k_i` = number of samples behind the median (more samples, more trust). `1 / d_i^2` because RSSI noise of a fixed size (dB) is a
distance error proportional to `d_i`: far links are less accurate, so they weigh less (stronger signal = higher weight).
The 0.3 m floor stops a node at 0 m from taking all the weight.

**Solver:** damped Gauss-Newton (Levenberg-Marquardt), the idea of Yazan's patch on the Pi. With `J` the Jacobian
(`J_i = (x - p_i) / ||x - p_i||`), `r_i = ||x - p_i|| - d_i`, `W = diag(w)`:

```
step = (J^T W J + lambda I)^-1 J^T W r          x_new = x - step
accept if cost drops: lambda *= 0.3 (min 1e-6)  else: lambda *= 10 (max 1e6)       lambda starts at 0.01, max 25 iterations
```

The damping keeps the step finite when `J^T W J` is nearly singular (nodes in a line, start point on the line).
x is clipped to the region of section 3 after each accepted step; the final position is clamped to the hall for drawing,
the unclamped value is kept to decide "outside the hall".
**Collinear nodes:** the solver returns a point on the line (the mirror position cannot be known); the result is marked
`collinear` and its uncertainty is at least 2 m. Place nodes so that they are not all on one line.

Fit quality (used below): `rms = sqrt( sum w_i r_i^2 / sum w_i )`; the reported error is `max(0.5 m, rms)`.

## 5. Smoothing over time: Kalman filter on (x, y, vx, vy)

Constant-velocity model, one filter per device. The position is updated **once per scan cycle** (`scan_seconds`), or at once when
another node starts to hear the device. It is not updated on every 1 s tick: that would count the same readings three times.
`zone_confirm` therefore counts scans. A device that rotates its MAC (section 9) keeps its filter and zone. `dt` = time between updates:

```
state s = [x, y, vx, vy]      s_k = F s_{k-1} + w,   F = [[1,0,dt,0],[0,1,0,dt],[0,0,1,0],[0,0,0,1]]
Q (per axis) = sigma_a^2 * [[dt^4/4, dt^3/2],[dt^3/2, dt^2]]           (random acceleration)
measurement z = [x_wls, y_wls],   H = [[1,0,0,0],[0,1,0,0]],   R = (sigma_m^2 + rms^2) * I
```

| Symbol | Meaning | Default | Where |
|---|---|---|---|
| `sigma_a` | how fast a person may change speed (m/s^2) | 0.3 | per hall `pos_q` |
| `sigma_m` | base measurement noise (m) | 1.0 | per hall `pos_r` |

`rms` comes from the WLS fit of that tick, so a tick with inconsistent circles counts less. The filter is reset if the
device was unseen for longer than `3 stale_s`, and for an approximate fix.

## 6. Zones

The hall is cut into a grid of `rows x cols` cells (rows along y from the front, columns along x). Per hall; `0` means automatic:
`cols = max(1, round(width / 3))`, `rows = max(1, round(height / 3))` (cells of about 3 x 3 m). Name: `Row r, Col c` (1-based).
A position outside the hall is the zone `Outside`.

**Hysteresis** (stops a device on a cell border from flipping every tick). A device keeps its zone until the filtered position
is **at least `zone_margin_m` (0.5) inside the new cell** (distance to the nearest edge of the new cell; for `Outside`, that far outside),
**or** has been in the same new cell for **`zone_confirm` (3) consecutive updates**. Both per hall. The first zone of a device is taken at once.

Alerts keep the existing rule (near a node or located inside the hall, and persistent in scan cycles, minus whitelist)
evaluated on the filtered position; the alert, the device list, the CSV and the JSON carry the zone. The map shows x,y and the zone grid.

## 7. Method per hall: `wls` (default) or `fingerprint`

Fingerprinting (survey page, Admin > Survey): the admin stands at known points `(x, y)` and records the RSSI vector over the
hall's nodes; a node that heard nothing is `-100 dBm`. Position = weighted kNN in RSSI space:

```
dist_j = sqrt( sum_i (v_i - f_ji)^2 )            take the k nearest points (k = knn_k, default 3)
x* = sum_j (1/(dist_j + 1)) x_j / sum_j (1/(dist_j + 1))
```

It learns walls and furniture that the path loss model cannot, but needs a survey of that hall and is only as good as its point spacing.
The survey page evaluates both methods on the recorded points with **leave-one-out** (each point is predicted from the others;
WLS uses the hall model on the same vector): mean error in metres and zone accuracy. The hall then uses the method you choose.

## 8. Auto-calibration of n from node beacons

Each node advertises a short non-connectable BLE beacon (manufacturer data: company id `0xFFFF`, `"BH"`, node id) about once per
1.5 s, and reports the beacons it hears (median RSSI, count) in its scan message. For every heard pair `(i hears j)` the server knows the
real distance `D_ij` from the node positions of the active hall. Linear regression:

```
RSSI_ij = A - 10 n log10(D_ij)        x = -10 log10 D_ij, y = mean RSSI_ij  ->  n = slope,  R^2 = 1 - SS_res / SS_tot
```

Only the slope `n` is used (`A` differs from `P0`, see section 2). Needs 3 or more pairs at 2 or more different distances, and the result is
saved only if `1 <= n <= 6` and `R^2 >= 0.5`; otherwise the hall keeps its value and the message says why. The numbers (n, R^2, pairs) are
shown in Admin > Halls. A manual override of `n` and `P0` is always possible.

**Advertising vs scanning:** the beacon is non-connectable, 4 to 8 ms of airtime per second at most, and the scan window stays 90 of 100 ms.
Anyone can advertise the beacon payload, so a node never hides it: the beacon is also reported as a normal device. The server trusts a
beacon (for the fit of n) and removes it from the device list only when it comes from the node's **own BLE address**, which the node
sends in its heartbeat (`ble_mac`). A forged beacon is therefore just another device, and cannot hide a cheater or bend the fit.

## 9. MAC randomization

Phones and earbuds change their random MAC every few minutes. The server keeps one **track** per physical device. A new MAC with a
random address is joined to an older track when all hold: the old MAC was last heard `1 s` to `stitch_window_s` (15 s) ago and
stopped about when the new one started; both are in the **same zone**; and the advertised features match (same name, or
same manufacturer id and type, or same appearance, with no conflict and at least one match). The new MAC then inherits the track:
first-seen time, persistence history and "already alerted" (one alert per track). **The whitelist is never inherited**:
it applies to the real MAC only, because name and manufacturer data are trivially copied by an attacker; a whitelisted device that
rotates its MAC must be whitelisted again. Alerts are therefore based on location + persistence,
and a MAC change does not reset the persistence clock or raise a second alert.

**Limits:** devices that advertise nothing identifying (no name, no manufacturer data, no appearance) cannot be stitched; two
identical phones in the same zone can be confused; a device that stays silent longer than the window starts a new track;
the first minutes after a rotation can show two entries until they match.

## 10. Known limitation: devices that do not advertise

Passive BLE scanning only sees devices that **transmit advertisements**. A device with Bluetooth off, a phone in flight mode,
or earbuds that are connected and no longer advertise (some models stop advertising when connected, or advertise rarely)
**cannot be detected** by this system. This is inherent to passive BLE sniffing, not a bug; it must be stated in the report.

## 11. Parameter summary

| Parameter | Scope | Default | Range |
|---|---|---|---|
| `rssi_at_1m` (P0) | hall | -60 | -100 to -10 |
| `path_loss_n` | hall | 2.5 | 1 to 6 |
| `outlier_ratio` | hall | 3.0 | 1.5 to 10 |
| `pos_q` (sigma_a) | hall | 0.3 | 0.01 to 5 |
| `pos_r` (sigma_m) | hall | 1.0 | 0.1 to 10 |
| `zone_rows`, `zone_cols` | hall | 0 (auto, about 3 m) | 0 to 50 |
| `zone_margin_m` | hall | 0.5 | 0 to 3 |
| `zone_confirm` | hall | 3 | 1 to 20 |
| `knn_k` | hall | 3 | 1 to 10 |
| `method` | hall | `wls` | `wls`, `fingerprint`, `probability` |
| `min_p_inside` | hall | 0 (automatic, section 13) | 0 to 0.95 |
| RSSI Kalman `q`, `r`; `stale_s` | global | 0.5, 8, 15 | (unchanged) |

## 12. Accuracy

Same simulated data for the old pipeline (mean RSSI, old solver, exponential smoothing; `localization.py` before this branch) and
the new one. 600 still devices per row, 10 scan windows of 7 samples, per-link shadowing 2 dB, noise 4 dB, 5 % deep fades;
"blocked link" = one node's link is 12 dB weaker. Reproduce:

```
git show 4a35001:server/bluehanded/localization.py > old_localization.py
python server/tools/bench_localization.py --baseline old_localization.py --trials 600
```

| Layout | Blocked link | Mean error old / new (m) | p90 old / new (m) | Zone accuracy old / new |
|---|---|---|---|---|
| 4 corners 12x8 | no | 1.11 / 1.23 | 1.93 / 2.15 | 59 % / 56 % |
| 4 corners 12x8 | yes | 2.42 / 2.12 | 4.76 / 4.90 | 32 % / 42 % |
| 5 nodes, irregular 12x8 | no | 0.83 / 0.86 | 1.51 / 1.55 | 70 % / 70 % |
| 5 nodes, irregular 12x8 | yes | 1.62 / 1.19 | 3.20 / 2.47 | 47 % / 60 % |
| 6 nodes 18x10 | no | 1.22 / 1.19 | 2.19 / 2.11 | 59 % / 61 % |
| 6 nodes 18x10 | yes | 1.66 / 1.53 | 3.25 / 2.89 | 52 % / 54 % |

**Reading:** with clean links the new pipeline is about as accurate as the old one (slightly worse with 4 corner nodes: the median uses
Gaussian noise less efficiently than the mean, and only one node can be dropped before the fit becomes exact). The gain is **robustness**:
when one link is blocked, error drops by up to 27 % (5 nodes) and zone accuracy rises by up to 13 points. More nodes help more than any
algorithm: use 5 or more. These are simulator numbers; confirm them on the real hall (Step 8).

## 13. Method `probability`: a probability map for any number of nodes

WLS assumes that every device transmits like the phone used for `P0`. An earbud or a phone in a pocket is weaker, so every circle is
too large. It also ignores the nodes that hear nothing. This method keeps the same path loss model and asks another question:
**how likely are all these readings, and these silences, if the device were in this cell?**

The hall plus 3 m around it is cut into cells `c` (0.4 m, larger in very large halls). `t` is the unknown transmit offset of the device in dB:

```
mu_i(c, t) = P0 + t - wall(c) - 10 n log10( max(||c - p_i||, 0.3) )        wall = 4 dB outside the hall, else 0
heard node:   L_i = Student-t( (RSSI_i - mu_i) / 5 dB ; nu = 4 )
silent node:  L_i = 0.1 + 0.9 * P( signal below node_min_rssi | mu_i )
P(c) ~ sum over t of  prior(c) * N(t; 0, 6 dB) * product_i L_i            t = -18 ... +12 dB, step 3; prior(c) = 0.3 outside
```

- **Any number of nodes.** Nothing is dropped and there is no minimum: with few nodes the map is wide and the error circle is large.
- **Outliers:** the heavy tails of the Student-t make one blocked link bend the map instead of deciding it.
- **Silent** = enabled, sent a scan recently and after the device appeared, and has not heard it for `stale_s`.
- **Result:** the mean of the inside part (or the best outside cell), the radius that holds 68 % of the probability, the three most
  probable zones (shown in the alert and the device details) and `P(inside)`, smoothed over fixes. The position then goes through
  sections 5 and 6, with the spread of the map as measurement noise.
- **Alert rule:** `P(inside)` must reach `min_p_inside` (this replaces "near a node or inside the hall"). 0 = automatic from the enabled
  nodes: 0.75 with nodes on the walls only, 0.6 with one node in the middle, 0.5 with two or more. With nodes on the walls only, a weak device inside
  and a strong one in the corridor give nearly the same readings, so **put at least one node, better two, in the middle**.

**Simulated accuracy, whole engine** (`tools/bench_engine.py --halls 10 --seed 3`, 12 x 8 m; the assumed conditions are in the header of the script).
`main` = WLS before this branch; "alert" = share of the devices that end up suspicious:

| Nodes | Mean error main / new (m) | Zone ok main / new | Alert, inside main / new | Alert, corridor main / new |
|---|---|---|---|---|
| 3 | 4.04 / 2.55 | 10 / 20 % | 27 / 28 % | 4 / 3 % |
| 4 corners | 3.40 / 1.99 | 14 / 31 % | 51 / 62 % | 10 / 15 % |
| 4, one in the middle | 3.10 / 2.30 | 17 / 26 % | 58 / 72 % | 4 / 4 % |
| 5, one in the middle | 2.95 / 1.90 | 21 / 34 % | 54 / 79 % | 8 / 13 % |
| 6 on the walls | 3.02 / 1.66 | 18 / 40 % | 58 / 62 % | 18 / 12 % |
| 6, two in the middle | 2.53 / 1.78 | 24 / 33 % | 58 / 84 % | 8 / 10 % |
| 8, two in the middle | 2.38 / 1.27 | 27 / 52 % | 62 / 82 % | 12 / 8 % |

**When WLS is better:** if every device really transmits like the calibration phone (`--ideal`), WLS wins with few nodes (4 corners: 1.21 against
1.48 m) and ties with 8. **These are simulator numbers whose conditions were assumed, and the constants above were chosen with the same simulator.**
Record known points in the real hall (Admin > Halls > Survey) with a phone *and* an earbud: the page compares the three methods on them. On that page
WLS and the map use the hall model; the map is also told that the point is inside the hall.

## 14. Method `nearest`: one node per table

The device is at the node that hears it best. No distances, no path loss model: a weak earbud lowers the signal at every node by the same
amount, so the strongest node stays the same. The zone is the label of that node (name the table there), and the three strongest nodes are
listed with a rough share. Another node takes over only when it is 4 dB stronger for `zone_confirm` updates in a row. "Inside the
hall?" still comes from the probability map (section 13). It cannot place a device between tables or at a table without a node.

Simulated, still device within 1 m of a table that has a node (7 nodes, 9 x 10 m, single readings with 4 dB noise): right table 93 % (probability map 88 %, WLS 89 %) with
n = 2.5; 80 % (75 %, 70 %) with n = 1.5.

## 15. Method `combined`: the map drawn towards the strong nodes

`nearest` names the right table but puts everything on it; the map (section 13) uses all nodes but drifts where the signal is flat. This
method multiplies the inside part of the map with a soft pull and takes the mean:

```
w_i = exp( (RSSI_i - max RSSI) / 3 dB ), normalised        pull(c) = 0.05 + sum_i w_i exp( -||c - p_i||^2 / (2 * 1.5^2) )
P(c) ~ map(c) * pull(c)
```

Every node counts, by how strong it is; nothing is fixed to a node, and a device between two tables is shown between them. The table name is
the node that most of the probability is nearest to; it changes only when another one leads by 0.1 twice in a row. The point is smoothed as in
section 5, but starts again from the new place when it is more than 1.5 m away twice in a row, so it is calm at rest and quick after a move.

Simulated on the 7-node layout of the lab (9 x 10 m, devices within 0.7 m per axis of a table node, 30 devices that move once, `scan_seconds` 1):

| Method | Mean error (m) | Right table | Jitter at rest (m) | Reaches a new place in (median) |
|---|---|---|---|---|
| `wls` | 1.15 | 90 % | 0.20 | 6 s |
| `probability` | 1.02 | 86 % | 0.12 | 10 s |
| `nearest` | 0.78 | 90 % | 0.01 | 6 s |
| `combined`, RSSI Kalman q 0.5 / r 15 | 0.81 | 93 % | 0.09 | 7 s |
| `combined`, RSSI Kalman q 1 / r 8 | 0.81 | 92 % | 0.10 | 3 s |

The pull constants were chosen on the same simulator. Not verified with measured points yet.
