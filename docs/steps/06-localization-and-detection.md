# Step 6: Localization and detection (how it works and how to tune it)

**Goal:** know exactly how a reading becomes an alert, so you can tune it and explain it to the jury.
**Report:** sections 4.3–4.6, Phase 3.

## 6.1 From packet to distance

For every (device, node) pair:

1. The node keeps every packet of the device during one scan window and sends the **median** RSSI, the sample count `n` and the maximum. The median ignores deep fades that would pull a mean by 2 dB or more.
2. The server runs a 1D Kalman filter (A = H = 1):
   ```
   predict:  P = P + Q
   gain:     K = P / (P + R)
   update:   x = x + K (z − x);   P = (1 − K) P
   ```
3. Distance `d = 10^((RSSI₀ − x) / (10 n))`.

## 6.2 From distances to a position (`localization.py`)

Nodes that heard the device in the last `stale_s` seconds are the anchors. Readings within 3 dB of the nodes' minimum RSSI are dropped when better ones exist, because near the sensitivity floor only the "lucky" strong packets get through and the distance is underestimated.

Full formulas, defaults and reasons: [localization-design.md](../localization-design.md). Summary:

1. **Gating.** Only nodes that heard the device in the last `stale_s` seconds are used. The strongest node anchors the search: the solution is limited to the box around it and its two nearest nodes.
2. **Position** = weighted least squares `argmin Σ wᵢ (‖x − pᵢ‖ − dᵢ)²` with `wᵢ = kᵢ / dᵢ²` (`kᵢ` = samples in the median), solved by damped Gauss-Newton (Levenberg-Marquardt, from Yazan's patch). It works for any node layout; nodes all on one line give a point on the line, marked `collinear`, with at least 2 m error.
3. **Outliers.** If a node's residual is more than `outlier_ratio` (3.0) times the median of the others, and above 1.5 m, it is dropped and the fit is repeated (needs 4 or more nodes).
4. **Fewer than 3 usable nodes:** no x,y. The dot is the strongest node, drawn hollow ("approximate"), and the zone is that node's zone.
5. **Smoothing.** A Kalman filter on (x, y, vx, vy); the fit quality of each tick sets its measurement noise (`pos_q`, `pos_r` per hall).
6. **Zones.** The hall is a grid (per hall; default cells of about 3 m). A device changes zone only when 0.5 m inside the new cell or after 3 consecutive updates. Alerts, the device list and the exports name the zone.

Per hall you can also choose the **probability map** (Admin → Halls → Method: `probability`): it estimates the transmit strength of each device, uses the nodes that hear nothing, and works with any number of nodes (design section 13).

Per hall you can also choose **fingerprinting** (Admin → Halls → Fingerprint survey): record the RSSI of a phone at known points, compare it with WLS by leave-one-out, and switch the method if it wins. It needs a survey of every hall.

The uncertainty circle on the map is the RMS of the range residuals (at least 0.5 m).

## 6.4 MAC randomisation

Phones and many earbuds change their MAC every ~15 minutes. Effects and how the system copes:

- The server keeps one **track** per physical device. A new random MAC joins a track that went silent 1 to 15 s earlier **in the same zone** with the same name, manufacturer data or appearance. It keeps the first-seen time, the persistence count and the "already alerted" flag, so a MAC change neither resets persistence nor raises a second alert.
- Alerts rest on **location and persistence**, not on identity (report 4.2).
- **The whitelist is not inherited** (a copied name must not be able to hide a device). Whitelist the real MAC; after a rotation, whitelist the new one, or turn Bluetooth off on invigilators' phones.
- Limits: devices that advertise no name, manufacturer data or appearance cannot be joined; two identical phones in one zone can be confused; a device silent for more than 15 s starts a new track.

## 6.5 Tuning guide

| Problem in the field | Try |
|---|---|
| Devices in the corridor alert | Raise `inside_margin_m` (1.0–1.5), lower `proximity_m`, raise node minimum RSSI (−85), add nodes near that wall, re-calibrate with people in the room |
| Hidden earbuds in the middle of the hall do not alert | Lower node minimum RSSI (−95), add a node in the middle (ceiling), check calibration, raise `proximity_m` |
| Alert too slow | Lower `scan_seconds` to 2, `persistence_cycles` to 2, raise Kalman Q |
| Dots jump around | Raise position Kalman r (Admin → Halls → Localization), add nodes |
| One node gives wild distances | Lower `outlier_ratio` (2.0), check that node is not behind metal; 5 or more nodes make the outlier rejection work |
| Zone flips on a border | Raise zone margin or confirmations |
| Too many alerts from students' phones in bags | Enable `audio_only` |

## 6.6 Known limitation (be honest in the report)

Simulation shows the geometry matters: with only four corner nodes and **no wall between the hall and the corridor** (open area), a device 4–6 m outside the hall is sometimes placed inside it. With a normal wall (about 6 dB loss) the false-alarm rate in the simulation drops to zero. The field test (Step 8) must measure this in the real hall.

## 6.7 Devices that do not advertise

Passive BLE scanning only sees devices that **transmit advertisements**. A device with Bluetooth off, a phone in flight mode, or earbuds that are connected and no longer advertise (some models advertise rarely or not at all once connected) **cannot be detected**. This is inherent to passive sniffing, not a bug. State it in the report, and combine the system with the human proctor and, if needed, a Bluetooth-off rule at the door.

## 6.8 Accuracy

Simulator comparison of the old and new pipeline (reproduce with `server/tools/bench_localization.py`): about equal with clean links; with one blocked link the mean error drops by up to 27 % and zone accuracy rises by up to 13 points (5 nodes). Table and caveats in [localization-design.md](../localization-design.md) section 12. Confirm on the real hall in Step 8.
