import math
import numpy as np
import pandas as pd

try:
    from scipy.stats import chi2
    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False


def adjust_1d_network(
    df: pd.DataFrame,
    bm_name: str,
    bm_height: float,
    instrument_std: float = 0.003,
    weight_mode: str = "auto",
    setup_std_mm: float | None = None,
    enable_chi2: bool = True,
) -> dict:
    """
    StarNet-Aligned Parametric 1D Least Squares Leveling Network Adjustment Engine.
    Supports:
      - From, To, Diff Height (m), Distance (m) [optional]
      - From, To, Backsight / BS (m), Foresight / FS (m), Distance (m) [optional]
    When Distance is omitted and weight_mode is 'auto' or 'equal', uses equal weights (P = I).
    """
    df = df.copy()
    if not math.isfinite(float(bm_height)):
        raise ValueError("Benchmark RL must be finite.")

    # --- Detect column names ---
    bs_col = next(
        (c for c in df.columns if "back" in str(c).lower() or str(c).lower().strip() in ("bs", "bs (m)", "bs(m)")),
        None,
    )
    fs_col = next(
        (c for c in df.columns if "fore" in str(c).lower() or str(c).lower().strip() in ("fs", "fs (m)", "fs(m)")),
        None,
    )
    dh_col = next(
        (
            c
            for c in df.columns
            if "diff" in str(c).lower()
            or "dh" in str(c).lower()
            or "delta" in str(c).lower()
            or ("elev" in str(c).lower() and "diff" in str(c).lower())
            or ("height" in str(c).lower() and "diff" in str(c).lower())
        ),
        None,
    )
    dist_col = next(
        (c for c in df.columns if "dist" in str(c).lower() or str(c).lower().strip() in ("d", "d (m)", "d(m)", "length", "len")),
        None,
    )
    std_col = next(
        (c for c in df.columns if "std" in str(c).lower() or "sigma" in str(c).lower() or "error" in str(c).lower()),
        None,
    )

    if len(df.columns) < 2:
        raise ValueError("Input data must contain at least From and To station columns.")

    from_col = df.columns[0]
    to_col = df.columns[1]

    # Determine whether valid Backsight & Foresight values were provided
    has_bs_fs = bool(
        bs_col
        and fs_col
        and pd.to_numeric(df[bs_col], errors="coerce").notnull().all()
        and pd.to_numeric(df[fs_col], errors="coerce").notnull().all()
    )

    # --- Compute observed elevation differences (prioritize full-precision BS - FS like STAR*NET) ---
    if has_bs_fs:
        df["Computed_dH"] = pd.to_numeric(df[bs_col], errors="coerce") - pd.to_numeric(df[fs_col], errors="coerce")
        obs_dh_col = "Computed_dH"
    elif dh_col and pd.to_numeric(df[dh_col], errors="coerce").notnull().all():
        obs_dh_col = dh_col
    elif bs_col or fs_col or dh_col:
        raise ValueError("Incomplete BS/FS or height difference data.")
    elif len(df.columns) >= 3:
        obs_dh_col = df.columns[2]
    else:
        raise ValueError("Missing height difference (dH) or Backsight/Foresight (BS/FS) columns.")

    # --- Clean station names & filter valid observations ---
    df[from_col] = df[from_col].astype(str).str.strip()
    df[to_col] = df[to_col].astype(str).str.strip()
    df[obs_dh_col] = pd.to_numeric(df[obs_dh_col], errors="coerce")
    original_count = len(df)
    df = df[
        (df[from_col] != "")
        & (df[to_col] != "")
        & (df[from_col].str.lower() != "nan")
        & (df[to_col].str.lower() != "nan")
        & df[obs_dh_col].notnull()
    ].reset_index(drop=True)

    if len(df) != original_count:
        raise ValueError("Invalid station names or height differences; no observations were silently discarded.")
    if len(df) == 0:
        raise ValueError("No valid levelling observations found after cleaning input rows.")

    # Check if valid positive distances exist across all rows
    has_valid_distances = False
    if dist_col is not None:
        parsed_dists_all = pd.to_numeric(df[dist_col], errors="coerce")
        has_valid_distances = bool(np.isfinite(parsed_dists_all).all() and (parsed_dists_all > 0).all())

    setup_col = next((c for c in df.columns if str(c).strip().lower() in ("setups", "number of setups", "setup count")), None)
    mode_norm = (weight_mode or "auto").strip().lower()
    if mode_norm == "auto":
        if std_col and pd.to_numeric(df[std_col], errors="coerce").gt(0).any():
            effective_weight_mode = "std_col"
        elif has_valid_distances:
            effective_weight_mode = "distance"
        else:
            effective_weight_mode = "equal"
    elif mode_norm in ("equal", "distance", "setup"):
        if mode_norm == "distance" and not has_valid_distances:
            raise ValueError(
                "Distance-based weighting was selected, but valid positive distances are missing for one or more rows. "
                "Switch Weighting Mode to 'Equal Weights (W = I)' or 'Auto' to run LSA without distances."
            )
        effective_weight_mode = mode_norm
    else:
        raise ValueError(f"Unsupported weight_mode: '{weight_mode}'. Use 'auto', 'equal', 'distance', or 'setup'.")

    # --- Build station lists ---
    all_stations = sorted(list(set(df[from_col]).union(set(df[to_col]))))
    bm_name = str(bm_name).strip()

    if bm_name not in all_stations:
        raise ValueError(f"Fixed benchmark {bm_name!r} is not in the observations.")

    if (df[from_col] == df[to_col]).any() or not np.isfinite(df[obs_dh_col]).all():
        raise ValueError("Invalid height difference or identical From/To stations.")
    if effective_weight_mode == "distance" and (instrument_std is None or not math.isfinite(instrument_std) or instrument_std <= 0):
        raise ValueError("Enter the instrument standard error for distance-based weighting (positive m/√km).")
    if effective_weight_mode == "std_col":
        stds = pd.to_numeric(df[std_col], errors="coerce")
        if not (np.isfinite(stds).all() and (stds > 0).all()):
            raise ValueError("All observation standard deviations must be positive (mm).")
    if effective_weight_mode == "setup":
        if setup_col is None:
            raise ValueError("Setup weighting requires a Setups column.")
        counts = pd.to_numeric(df[setup_col], errors="coerce").to_numpy()
        if not (np.isfinite(counts).all() and (counts > 0).all() and (counts == np.floor(counts)).all()):
            raise ValueError("Setups must be positive integers for every observation.")
    if setup_std_mm is not None and (not math.isfinite(setup_std_mm) or setup_std_mm <= 0):
        raise ValueError("A priori precision must be positive and finite.")
    absolute_weights = effective_weight_mode in ("distance", "std_col") or setup_std_mm is not None
    unknown_stations = [s for s in all_stations if s != bm_name]
    num_obs = len(df)
    num_unknowns = len(unknown_stations)
    num_stations = len(all_stations)
    dof = num_obs - num_unknowns

    if num_unknowns == 0:
        raise ValueError("No unknown stations to adjust; all stations match the fixed benchmark.")

    if dof < 0:
        raise ValueError(
            f"Under-constrained network: Observations ({num_obs}) < Unknowns ({num_unknowns}). DOF = {dof}."
        )

    stn_idx = {name: i for i, name in enumerate(unknown_stations)}

    # --- Build Design Matrix A, Observation Vector L, Weight Matrix P ---
    A = np.zeros((num_obs, num_unknowns), dtype=np.float64)
    L = df[obs_dh_col].values.astype(np.float64)
    P = np.eye(num_obs, dtype=np.float64)
    obs_std_errs = np.full(num_obs, np.nan, dtype=np.float64)
    obs_dists = np.full(num_obs, np.nan, dtype=np.float64)

    for i in range(num_obs):
        from_stn = df.iloc[i][from_col]
        to_stn = df.iloc[i][to_col]

        if from_stn in stn_idx:
            A[i, stn_idx[from_stn]] = -1.0
        else:
            L[i] += bm_height

        if to_stn in stn_idx:
            A[i, stn_idx[to_stn]] = 1.0
        else:
            L[i] -= bm_height

        raw_d = pd.to_numeric(df.iloc[i][dist_col], errors="coerce") if dist_col else np.nan
        if pd.notnull(raw_d) and math.isfinite(float(raw_d)) and float(raw_d) > 0:
            obs_dists[i] = float(raw_d)

        if effective_weight_mode == "std_col" and std_col and pd.notnull(df.iloc[i][std_col]) and float(df.iloc[i][std_col]) > 0:
            std_m = float(df.iloc[i][std_col]) / 1000.0
            obs_std_errs[i] = std_m
            P[i, i] = 1.0 / (std_m ** 2)
        elif effective_weight_mode == "distance":
            dist_m = obs_dists[i]
            dist_km = dist_m / 1000.0
            std_err = instrument_std * math.sqrt(dist_km)
            obs_std_errs[i] = std_err
            P[i, i] = 1.0 / (std_err ** 2)
        else:
            # Equal weighting (P = I) when distance is absent or equal mode is selected
            count = counts[i] if effective_weight_mode == "setup" else 1.0
            P[i, i] = 1.0 / count
            if setup_std_mm is not None:
                obs_std_errs[i] = setup_std_mm / 1000.0 * math.sqrt(count)
                P[i, i] = 1.0 / obs_std_errs[i] ** 2

    # --- Form and Solve Normal Equations ---
    N = A.T @ P @ A
    U = A.T @ P @ L

    cond_num = np.linalg.cond(N)
    if not np.isfinite(cond_num) or cond_num > 1e12 or np.linalg.matrix_rank(A) < num_unknowns:
        raise ValueError(
            f"Ill-conditioned Normal Matrix (Condition No: {cond_num:.2e}). Check benchmark constraints and network loops."
        )

    X, _, _, _ = np.linalg.lstsq(N, U, rcond=None)
    Qxx = np.linalg.pinv(N)
    V = (A @ X) - L

    # --- Statistical Summary ---
    vTpv = float(V.T @ P @ V)
    sigma0_sq = vTpv / dof if dof > 0 else float("nan")
    sigma0 = math.sqrt(sigma0_sq)

    # --- Standard Errors & 95% Confidence Intervals ---
    prior_se = np.sqrt(np.maximum(np.diag(Qxx), 0.0))
    z_95 = 1.95996
    if not absolute_weights:
        prior_se *= sigma0
        if dof > 0 and HAS_SCIPY:
            from scipy.stats import t
            z_95 = float(t.ppf(0.975, dof))
        else:
            z_95 = float("nan")
    ci_95_prior = prior_se * z_95

    # --- Chi-Square Test (STAR*NET Error Factor Bounds Format) ---
    alpha = 0.05
    if enable_chi2 and absolute_weights and dof > 0 and HAS_SCIPY:
        chi2_raw_lower = float(chi2.ppf(alpha / 2, dof))
        chi2_raw_upper = float(chi2.ppf(1 - alpha / 2, dof))
        chi2_lower = math.sqrt(chi2_raw_lower / dof)
        chi2_upper = math.sqrt(chi2_raw_upper / dof)

        if vTpv < chi2_raw_lower or sigma0 < chi2_lower:
            chi2_status = "Failed (Below Lower Bound)"
        elif sigma0 <= chi2_upper:
            chi2_status = "Passed"
        else:
            chi2_status = "Failed"
    else:
        chi2_lower = 0.0
        chi2_upper = 0.0
        chi2_status = "Not Evaluated"

    # --- Closure checks ---
    observed_closure = float(df[obs_dh_col].sum())
    adjusted_closure = float(np.sum(V + df[obs_dh_col].to_numpy()))

    # ===============================
    # STATIONS OUTPUT DATAFRAME
    # ===============================
    stations_list = [
        {
            "Station": bm_name,
            "Adjusted RL (m)": float(np.round(bm_height, 4)),
            "Std Dev (m)": 0.0,
            "95% CI (m)": 0.0,
            "Status": "Fixed (Known Point)",
        }
    ]
    for s_name, idx in stn_idx.items():
        stations_list.append(
            {
                "Station": s_name,
                "Adjusted RL (m)": float(np.round(X[idx], 4)),
                "Std Dev (m)": float(np.round(prior_se[idx], 6)),
                "95% CI (m)": float(np.round(ci_95_prior[idx], 6)),
                "Status": "Adjusted (Observed Point)",
            }
        )
    df_stations = pd.DataFrame(stations_list)

    # ===============================
    # RESIDUALS OUTPUT DATAFRAME
    # ===============================
    residuals_list = []
    for i in range(num_obs):
        res_val = float(np.round(V[i], 4))
        if abs(res_val) < 1e-12:
            res_val = 0.0

        row_dict = {
            "From": df.iloc[i][from_col],
            "To": df.iloc[i][to_col],
        }
        if bs_col and fs_col:
            bs_val = float(df.iloc[i][bs_col]) if pd.notna(df.iloc[i][bs_col]) else float("nan")
            fs_val = float(df.iloc[i][fs_col]) if pd.notna(df.iloc[i][fs_col]) else float("nan")
            row_dict["Backsight (m)"] = float(np.round(bs_val, 4))
            row_dict["Foresight (m)"] = float(np.round(fs_val, 4))

        row_dict["Diff in Height (m)"] = float(np.round(df.iloc[i][obs_dh_col], 4))
        row_dict["Distance (m)"] = float(np.round(obs_dists[i], 4)) if np.isfinite(obs_dists[i]) else None
        row_dict["StdErr (m)"] = float(np.round(obs_std_errs[i], 6))
        row_dict["Residual (m)"] = res_val
        if effective_weight_mode == "setup":
            row_dict["Setups"] = int(counts[i])
        residuals_list.append(row_dict)

    df_residuals = pd.DataFrame(residuals_list)

    return {
        "stations": df_stations,
        "residuals": df_residuals,
        "has_bs_fs": bool(bs_col and fs_col and df[bs_col].notna().any()),
        "has_distances": has_valid_distances,
        "weight_mode": effective_weight_mode,
        "sigma0_sq": sigma0_sq,
        "sigma0": sigma0,
        "error_factor": sigma0,
        "vTpv": vTpv,
        "dof": dof,
        "chi2_status": chi2_status,
        "chi2_lower": chi2_lower,
        "chi2_upper": chi2_upper,
        "chi2_bounds_format": "error_factor",
        "num_stations": num_stations,
        "num_obs": num_obs,
        "num_unknowns": num_unknowns,
        "observed_closure": observed_closure,
        "adjusted_closure": adjusted_closure,
        "instrument_std": instrument_std,
        "absolute_weights": absolute_weights,
        "precision_label": (f"{instrument_std:g} m/√km" if effective_weight_mode == "distance" else "Per-observation SD (mm)" if effective_weight_mode == "std_col" else f"{setup_std_mm:g} mm per setup/observation" if setup_std_mm is not None else "Not specified; relative weights"),
        "chi2_reason": ("Disabled by user" if not enable_chi2 else "No a priori precision" if not absolute_weights else "No redundancy" if dof <= 0 else "SciPy unavailable" if not HAS_SCIPY else "Two-sided 95% test"),
        "stations_list": all_stations,
    }
