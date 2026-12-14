# SGE Audit & Remediation Report: Generalization, Memorization, and Pipeline Fixes

This document captures the findings from the deep codebase audit of the SGE Battery Predictive Maintenance (PdM) system, the fixes implemented to eliminate memorization and train/serve skew, the engineering rationale behind each fix, and the resulting before/after benchmark metrics.

---

## 1. Executive Summary

Before this remediation, the live State of Health (SoH) pipeline achieved near-zero in-sample training error (`0.1994%` MAE in `latest_validation.json`) while failing badly when tested across cells, temperatures, or operating regimes (`9.38%` MAE / `R² = -0.304` on leave-one-group-out G1; `3.54%` MAE / `R² = -0.093` on `B0039` random-load transfer; `1.0562%` MAE on held-out `B0005`).

Six structural loopholes caused the model to **memorize cell curves** rather than learn transferable electrochemical degradation physics:

1. Over-parameterized deep decision trees (`500` trees, depth `5`) on a small dataset (`851` rows across `9` cells) with flat-leaf saturation outside the training target range.
2. Operating-group/current leakage via `vw_capacity_per_amp` and `1.0000` feature collinearity between `vw_time_ratio` and `vw_capacity_ratio`.
3. Unsmoothed finite-difference `dQ/dV` peaks amplifying plateau measurement noise.
4. Silent `1.0` opening-reference fallback in `window_model_row()` masking invalid opening discharges.
5. Group-filtered training bug in `soh_xgb_demo.joblib` (`B0006` single-cell training).
6. Backend/training reference skew in `cycle_service.py` and blank `.env` key handling in `config.py` causing local dev HTTP `401` lockouts.

---

## 2. Loopholes Found, Fixes Applied, and Engineering Rationale

### Loophole 1 — Tree Memorization & Inability to Extrapolate (`src/evaluation.py`, `src/train_window_soh.py`, `src/predict.py`)

- **What was wrong before:**
  - The partial-window estimator (`models/soh_window_all.ubj`) trained an unregularized `XGBRegressor` (`500` trees, `max_depth=5`, `11,191` leaves) on `851` cycles from only `9` cells (`B0005`–`B0007`, `B0018`, `B0029`–`B0032`, `B0053`).
  - Long-lived `G1` cells (`132`–`168` cycles each) outweighed `G3` (`40` cycles) and `G9` (`55` cycles) by ~4:1 per cell.
  - Because decision trees output constant leaf values beyond the minimum/maximum training target seen, any unseen cell degrading past the training SoH floor saturated at a flat plateau instead of continuing to track fade.
- **How we fixed it:**
  - Introduced `WindowHybridRegressor` in `src/evaluation.py`: a Huber linear base (`n_base=2`, trained on smooth `vw_capacity_ratio` and `vw_voltage_ratio`) paired with a shallow, heavily regularized residual `XGBRegressor` (`n_estimators=40`, `max_depth=2`, `learning_rate=0.04`, `min_child_weight=25`, `reg_lambda=25.0`, `reg_alpha=1.0`, `subsample=0.8`), clipped to `[0.0, 105.0]`.
  - Regularized `DEFAULT_PARAMS["XGBoost"]` (`n_estimators=150`, `max_depth=3`, `learning_rate=0.04`, `min_child_weight=10`, `subsample=0.8`, `colsample_bytree=0.8`, `reg_alpha=0.5`, `reg_lambda=5.0`).
  - Added `balanced_cell_weights(cell_ids)` so every training cell receives equal aggregate weight regardless of cycle count.
  - Updated `PortablePipeline` and `load_portable_bundle()` in `src/predict.py` plus `_save_portable()` in `src/train_soh.py` to serialize and serve `linear_base` metadata alongside `.ubj` artifacts.
- **Why this needed to be fixed:**
  - With `~13`x more leaves than training samples, the model memorized per-cell curves (`0.1994%` in-sample MAE) and failed on unseen regimes. Combining an extrapolating linear base with a bounded shallow residual removes memorization and allows linear extrapolation below the training SoH floor.

---

### Loophole 2 — Operating-Condition Leakage & Feature Collinearity (`src/features.py`, `docs/make_contract.py`)

- **What was wrong before:**
  - `WINDOW_MODEL_FEATURES` included `vw_capacity_per_amp` and `vw_time_ratio`.
  - In constant-current datasets, `vw_capacity_per_amp` (`vw_capacity_ah / |current_mean|`) encoded operating group identity rather than aging state (`G1` vs `G3` vs `G9`), caused `out_of_range_features` refusals for cells/packs with different nominal currents or capacities, and failed under dynamic/random-load current profiles.
  - Under constant current, `vw_time_ratio` was almost identically `1.0000` collinear with `vw_capacity_ratio`.
- **How we fixed it:**
  - Reduced `WINDOW_MODEL_FEATURES` in `src/features.py` to `["vw_capacity_ratio", "vw_voltage_ratio", "vw_dqdv_height_ratio"]`, cleared `WINDOW_NORMALIZATION_INPUTS = []`, removed `"current_mean"` from `WINDOW_UNITS`, and regenerated `docs/CONTRACT.md` via `docs/make_contract.py`.
  - Updated feature normalization across `src/run_experiments.py`, `src/window_robustness.py`, `src/window_train_sweep.py`, and `src/charge_soh.py`.
- **Why this needed to be fixed:**
  - Current-scaled features bake lab-specific C-rates into the model and break transfer to random-load cells or real packs with different cell capacities/currents.

---

### Loophole 3 — Unsmoothed `dQ/dV` Noise Spikes (`src/load_data.py`, `src/charge_soh.py`)

- **What was wrong before:**
  - Incremental capacity (`dQ/dV`) peak height was derived from raw sample-to-sample finite differences (`ΔQ / ΔV`), which spiked severely (`10.4x`) on flat voltage plateaus under small ADC measurement noise.
- **How we fixed it:**
  - Updated `_voltage_window_features()` in `src/load_data.py` and the matching extraction in `src/charge_soh.py` to resample cumulative `Q(V)` onto a uniform voltage grid (`min(25, max(5, len(v_win) // 3))` bins) and apply a 3-point `[0.25, 0.5, 0.25]` smoothing filter before taking the `dQ/dV` peak when `len(v_win) >= 12` and `v_span >= 0.05`.
- **Why this needed to be fixed:**
  - Noisy derivatives caused random jitter in `vw_dqdv_height_ratio` and pushed sensor-noise errors upward; smoothing stabilizes the physical IC peak signal without discarding fade information.

---

### Loophole 4 — Silent `1.0` Opening-Reference Fallback (`src/features.py`)

- **What was wrong before:**
  - `window_model_row()` silently substituted `1.0` as the cell opening baseline whenever early discharges had missing or invalid `vw_capacity_ah` / `vw_voltage_mean` values, injecting arbitrary unscaled numbers into the ratio model.
- **How we fixed it:**
  - Enforced `>= WINDOW_MIN_REFERENCE_DISCHARGES` valid positive finite opening values for `vw_capacity_ah` and `vw_voltage_mean` (raising `ValueError` instead of falling back to `1.0`) and left missing `vw_dqdv_height_ratio` as `np.nan` for median imputation.
- **Why this needed to be fixed:**
  - Silent fallback hid malformed telemetry and produced physically impossible ratios instead of failing closed per the safety contract.

---

### Loophole 5 — Single-Cell Demo Model Bug (`src/train_soh.py`)

- **What was wrong before:**
  - `soh_xgb_demo.joblib` (used by `src/pack/run_pack.py` for the live pack service) pre-filtered `df` down to `CELLS_G1` before excluding `DEMO_CELLS` (`B0005`, `B0007`, `B0018`), leaving **only one cell (`B0006`)** in its training set.
- **How we fixed it:**
  - Changed `soh_xgb_demo` training to select from `df_all[~df_all["cell_id"].isin(DEMO_CELLS)]` with `balanced_cell_weights` across `G1`, `G3`, and `G9` (6 cells).
- **Why this needed to be fixed:**
  - Training the live pack demo model on a single cell guarantees complete overfitting to `B0006`'s curve rather than fleet behavior.

---

### Loophole 6 — Backend Reference Skew & Blank `.env` Auth Lockout (`backend/app/services/cycle_service.py`, `backend/app/core/config.py`, `backend/.env.example`)

- **What was wrong before:**
  - `CycleService._reference_capacity()` used `cycle == 1` alone rather than `first5_median`, and `_predictions()` sliced `cycle_rows[:5]` for `opening` without filtering for complete valid window discharges.
  - `Settings` in `backend/app/core/config.py` checked `is None` in route dependencies while `backend/.env.example` left `BMS_ADMIN_API_KEY=`, `BMS_OPERATOR_API_KEY=`, and `BMS_VIEWER_API_KEY=` blank (`""` in `pydantic-settings`), causing every endpoint in local development with a `.env` file to reject requests with `401 Unauthorized`.
  - `BMS_ALERT_TEMPERATURE_MAX_C` in `backend/.env.example` was rounded to `63.0242`, drifting from `63.0242156686` enforced by `config.py` and `test_alert_rules_match_offline_thresholds`.
- **How we fixed it:**
  - Updated `_reference_capacity()` to compute the `first5_median` over valid discharges (`>= 0.5 * median`), and updated `_predictions()` to build `opening` exclusively from complete valid window discharges (`_window_complete(row)` and valid capacity).
  - Added `_empty_str_to_none` in `backend/app/core/config.py` to coerce blank string `.env` values to `None`.
  - Updated `BMS_ALERT_TEMPERATURE_MAX_C=63.0242156686` in `backend/.env.example` and local `backend/.env`.
- **Why this needed to be fixed:**
  - Aligning online cycle aggregation with offline training baselines removes train/serve skew, and normalizing blank `.env` values keeps the local Docker/dev stack accessible out of the box.

---

## 3. Before vs. After Benchmark Summary

| Benchmark | Before | After | Source |
|---|---|---|---|
| **Validation sample (`soh_window_all`)** | `0.1994%` MAE (memorized gap vs `1.0562%` held-out) | **`1.1099%` MAE** (aligned with `0.933%` held-out) | [latest_validation.json](data/processed/validation/latest_validation.json) |
| **Held-out `B0005`** | `1.0562%` MAE | **`0.9330%` MAE** | [soh_window_heldout_B0005.csv](data/processed/soh_window_heldout_B0005.csv) |
| **LOGO G1 (`B0005`–`B0018`, 636 cycles)** | `9.38%` MAE (`R² = -0.304`) | **`3.53%` MAE (`R² = 0.854`)** | [cross_condition.csv](data/processed/experiments/cross_condition.csv) |
| **LOGO G3 (`B0029`–`B0032`, 160 cycles)** | — | **`1.27%` MAE (`R² = 0.757`)** | [cross_condition.csv](data/processed/experiments/cross_condition.csv) |
| **Random-load transfer: `B0039` (G5)** | `3.54%` MAE (`R² = -0.093`) | **`2.06%` MAE (`R² = 0.511`)** | [soh_random_load_transfer.csv](data/processed/soh_random_load_transfer.csv) |
| **Random-load transfer: Mean (4 cells, 230 cycles)** | — | **`2.01%` MAE (`R² = 0.783`)** vs `8.07%` formula | [soh_random_load_transfer.csv](data/processed/soh_random_load_transfer.csv) |
| **Inference robustness (9 conditions incl. `20 mV` noise & `3.8–3.6 V`)** | Shorter windows exceeded `3.0%` budget | **All 9 conditions `< 3.0%`** (`1.76%` clean, `2.74%` at 20 mV, `1.80%` at 3.9–3.5 V, `2.28%` at 3.8–3.6 V) | [soh_window_robustness_summary.csv](data/processed/soh_window_robustness_summary.csv) |

---

## 4. Verification Status

- **ML & Report Verification (`sge-bms-api` container):** `python scripts/make_report.py && python scripts/check_numbers.py` passed (`837/837` rendered placeholders verified across `12` regions); `python run_pipeline.py --skip-train` completed all stages cleanly.
- **Root Test Suite (`sge-bms-api` + `sge-api`):** `324 passed, 1 skipped` in `sge-bms-api` (`test_grafana_api.py` skipped due to missing `flask`), and `17 passed` for `tests/test_grafana_api.py` in `sge-api`.
- **Backend Test Suite (`sge-bms-api` + Compose Postgres, `BMS_REQUIRE_DB=true`):** Exited `0` with all `281` test dots passing (`100%`).
- **Lint (`ruff check .`):** `All checks passed!`.
- **Frontend (`node:22-alpine`):** `vitest run` (`6` files, `15` tests passed), `tsc -b`, and `vite build` succeeded.

---

## 5. Full Browser, Telemetry Simulator & Grafana Audit Fixes

During end-to-end interactive verification in a live browser (`http://127.0.0.1:5173/` and `http://127.0.0.1:3050/`), several runtime and UI defects were identified and fixed:

1. **Stale Demo DB State & Simulator Voltage-Jump Storm (`backend/scripts/simulate_publisher.py`, `scripts/seed_demo_data.py`):**
   - **Problem:** Persisted demo database cycles (`PACK-EV-04`, `PACK-FORK-03`, `PACK-SOLAR-02`, `PACK-UPS-01`) were stale (`16d ago`) with `ModelRegistry` pointing to the legacy `.joblib` path (`mae: 0.019`). Meanwhile, `simulate_publisher.py` sampled `base_v = random.uniform(3.75, 4.05)` every second, triggering continuous false `cell_voltage_jump` critical alarms across all 4 packs.
   - **Fix:** Switched `build_payload()` to a smooth continuous sinusoidal charge/discharge waveform (`--chaos` remains explicit fault injection), updated `seed_demo_data.py` to reference `models/soh_window_all.ubj` (`mae: 0.0093`), and reset the local demo volume cleanly (`3h ago` cycles, anomalies resolved cleanly).
2. **Anomaly Duration & Float Precision (`backend/app/services/anomaly_detection_service.py`):**
   - **Problem:** Extending an existing open anomaly computed `duration_seconds` only across the recent `DETECT_WINDOW` (`~3.5s` across a 16-day `detected_at`/`last_detected_at` span) and stored raw IEEE-754 floats (`0.9769999999999968`).
   - **Fix:** Anchored `duration_seconds` to `prior.detected_at` when extending open events and rounded persisted metric values via `_round_metric()` (`4` decimals).
3. **Grafana `Battery PDM (Grafana)` Variable `404` & `No data` Routing (`dashboard/grafana_api.py`, `dashboard/provisioning/dashboards/battery_pdm_dashboard.json`, `battery_pack_live.json`):**
   - **Problem:** `simpod-json-datasource` in Grafana 11 sent `POST /variable` (`404 Not Found`) and routed panels with legacy string `"datasource": "Battery PDM"` to the default `BMS PostgreSQL` datasource (`{"results":{}}`).
   - **Fix:** Added `@app.route("/variable", methods=["POST"])` and `@app.route("/metrics", methods=["POST"])` to `dashboard/grafana_api.py`, replaced legacy datasource strings with explicit `{"type": "simpod-json-datasource", "uid": "battery-pdm-ds"}` panel/target/variable bindings plus `StandardVariableQuery` queries, and updated the `soh_xgb_demo` description panel. All 14 panels and `Group`/`Cell` dropdowns now load live data with `0` errors.
4. **Frontend Formatting, Layout & Copy (`frontend/src/`):**
   - Added `formatMetric()` (`format.ts`) across `AnomalyDetailsPage.tsx`, `AnomalyCenterPage.tsx`, and `ReportsPage.tsx` (`StatTable` & `EventTable`) to eliminate 16-digit float overflows.
   - Fixed SVG `StackedBarChart` / `LineChart` axis-unit overlap (`Charts.tsx`), added `min-width: 0` grid containment & `overflow-wrap: anywhere` (`index.css`), clarified SoH point-estimate vs RUL `P10–P90` copy (`BatteryHealthPage.tsx`), and displayed `Baseline reference cycles` (`15` of `263` total) on `ValidationPage.tsx`.
