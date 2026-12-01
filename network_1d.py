import numpy as np
import pandas as pd
import math

try:
    from scipy.stats import chi2
    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False


def adjust_1d_network(
    df: pd.DataFrame,
    bm_name: str,
    bm_height: float,
    instrument_std: float = 0.003
) -> dict:
    """
    StarNet-Aligned Parametric 1D Least Squares Leveling Network Adjustment Engine.
    Supports:
      - From, To, Diff Height (m), Distance (m) [optional]
      - From, To, Backsight / BS (m), Foresight / FS (m), Distance (m) [optional]
    """
    df = df.copy()

    # --- Detect column names ---
    bs_col = next(
        (c for c in df.columns if 'back' in str(c).lower() or str(c).lower().strip() in ('bs', 'bs (m)', 'bs(m)')),
        None
    )
    fs_col = next(
        (c for c in df.columns if 'fore' in str(c).lower() or str(c).lower().strip() in ('fs', 'fs (m)', 'fs(m)')),
        None
    )
    dh_col = next(
        (c for c in df.columns
         if 'diff' in str(c).lower()
         or 'dh' in str(c).lower()
         or 'delta' in str(c).lower()
         or ('elev' in str(c).lower() and 'diff' in str(c).lower())
         or ('height' in str(c).lower() and 'diff' in str(c).lower())),
        None
    )
    dist_col = next(
        (c for c in df.columns if 'dist' in str(c).lower() or str(c).lower().strip() in ('d', 'd (m)', 'd(m)', 'length', 'len')),
        None
    )
    std_col = next(
        (c for c in df.columns if 'std' in str(c).lower() or 'sigma' in str(c).lower() or 'error' in str(c).lower()),
        None
    )

    from_col = df.columns[0]
    to_col = df.columns[1]

    # Determine whether valid Backsight & Foresight values were provided
    has_bs_fs = bool(
        bs_col and fs_col
        and pd.to_numeric(df[bs_col], errors='coerce').notnull().all()
        and pd.to_numeric(df[fs_col], errors='coerce').notnull().all()
    )

    # --- Compute observed elevation differences (prioritize full-precision BS - FS like STAR*NET) ---
    if has_bs_fs:
        df['Computed_dH'] = pd.to_numeric(df[bs_col], errors='coerce') - pd.to_numeric(df[fs_col], errors='coerce')
        obs_dh_col = 'Computed_dH'
    elif dh_col and pd.to_numeric(df[dh_col], errors='coerce').notnull().all():
        obs_dh_col = dh_col
    else:
        obs_dh_col = df.columns[2]

    # --- Clean station names ---
    df[from_col] = df[from_col].astype(str).str.strip()
    df[to_col] = df[to_col].astype(str).str.strip()

    # --- Build station lists ---
    all_stations = sorted(list(set(df[from_col]).union(set(df[to_col]))))
    bm_name = bm_name.strip()

    if bm_name not in all_stations:
        bm_name = all_stations[0]

    unknown_stations = [s for s in all_stations if s != bm_name]
    num_obs = len(df)
    num_unknowns = len(unknown_stations)
    num_stations = len(all_stations)
    dof = num_obs - num_unknowns

    if dof < 0:
        raise ValueError(
            f"Under-constrained network: Observations ({num_obs}) < Unknowns ({num_unknowns}). DOF = {dof}."
        )

    stn_idx = {name: i for i, name in enumerate(unknown_stations)}

    # --- Build Design Matrix A, Observation Vector L, Weight Matrix P ---
    A = np.zeros((num_obs, num_unknowns), dtype=np.float64)
    L = pd.to_numeric(df[obs_dh_col], errors='coerce').values.astype(np.float64)
    P = np.eye(num_obs, dtype=np.float64)
    obs_std_errs = np.zeros(num_obs, dtype=np.float64)
    obs_dists = np.zeros(num_obs, dtype=np.float64)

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

        # --- StarNet Weight Model: StdErr = C * sqrt(D_km) ---
        if std_col and pd.notnull(df.iloc[i][std_col]):
            val = float(df.iloc[i][std_col])
            if val > 0:
                std_m = val / 1000.0
                obs_std_errs[i] = std_m
                P[i, i] = 1.0 / (std_m ** 2)
                obs_dists[i] = float(df.iloc[i][dist_col]) if (dist_col and pd.notnull(df.iloc[i][dist_col])) else 1.0
        else:
            # Default Distance = 1.0 m if Distance column is omitted or empty (matches Manual Key-in)
            dist_m = 1.0
            if dist_col and pd.notnull(df.iloc[i][dist_col]):
                parsed_dist = float(df.iloc[i][dist_col])
                if parsed_dist > 0:
                    dist_m = parsed_dist

            obs_dists[i] = dist_m
            dist_km = dist_m / 1000.0
            std_err = instrument_std * math.sqrt(dist_km)
            obs_std_errs[i] = std_err
            P[i, i] = 1.0 / (std_err ** 2)

    # --- Form and Solve Normal Equations ---
    N = A.T @ P @ A
    U = A.T @ P @ L

    cond_num = np.linalg.cond(N)
    if cond_num > 1e12:
        raise ValueError(
            f"Ill-conditioned Normal Matrix (Condition No: {cond_num:.2e}). Check benchmark constraints."
        )

    X, _, _, _ = np.linalg.lstsq(N, U, rcond=None)
    Qxx = np.linalg.pinv(N)
    V = (A @ X) - L

    # --- Statistical Summary ---
    vTpv = float(V.T @ P @ V)
    sigma0_sq = vTpv / dof if dof > 0 else 0.0
    sigma0 = math.sqrt(sigma0_sq) if sigma0_sq >= 0 else 0.0

    # --- Standard Errors (StarNet Prior Format) ---
    prior_se = np.sqrt(np.diag(Qxx))

    # 95% Confidence Intervals (StarNet z = 1.95996)
    z_95 = 1.95996
    ci_95_prior = prior_se * z_95

    # --- Chi-Square Test (STAR*NET Error Factor Bounds Format) ---
    alpha = 0.05
    if dof > 0 and HAS_SCIPY:
        chi2_raw_lower = float(chi2.ppf(alpha / 2, dof))
        chi2_raw_upper = float(chi2.ppf(1 - alpha / 2, dof))
        chi2_lower = math.sqrt(chi2_raw_lower / dof)
        chi2_upper = math.sqrt(chi2_raw_upper / dof)

        if vTpv < chi2_raw_lower or sigma0 < chi2_lower:
            chi2_status = "Passed (Over-Consistent)"
        elif sigma0 <= chi2_upper:
            chi2_status = "Passed"
        else:
            chi2_status = "Failed"
    else:
        chi2_lower = 0.0
        chi2_upper = 0.0
        chi2_status = "N/A"

    # --- Closure checks ---
    observed_closure = float(np.sum(L))
    adjusted_closure = float(np.sum(V + L))

    # ===============================
    # STATIONS OUTPUT DATAFRAME
    # ===============================
    stations_list = [{
        "Station": bm_name,
        "Adjusted RL (m)": float(np.round(bm_height, 4)),
        "Std Dev (m)": 0.0,
        "95% CI (m)": 0.0,
        "Status": "Fixed (Known Point)"
    }]
    for s_name, idx in stn_idx.items():
        stations_list.append({
            "Station": s_name,
            "Adjusted RL (m)": float(np.round(X[idx], 4)),
            "Std Dev (m)": float(np.round(prior_se[idx], 6)),
            "95% CI (m)": float(np.round(ci_95_prior[idx], 6)),
            "Status": "Adjusted (Observed Point)"
        })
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
        if has_bs_fs:
            bs_val = float(df.iloc[i][bs_col])
            fs_val = float(df.iloc[i][fs_col])
            row_dict["Backsight (m)"] = float(np.round(bs_val, 4))
            row_dict["Foresight (m)"] = float(np.round(fs_val, 4))

        row_dict["Diff in Height (m)"] = float(np.round(df.iloc[i][obs_dh_col], 4))
        row_dict["Distance (m)"] = float(np.round(obs_dists[i], 4))
        row_dict["StdErr (m)"] = float(np.round(obs_std_errs[i], 4))
        row_dict["Residual (m)"] = res_val
        residuals_list.append(row_dict)

    df_residuals = pd.DataFrame(residuals_list)

    return {
        "stations": df_stations,
        "residuals": df_residuals,
        "has_bs_fs": has_bs_fs,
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
        "stations_list": all_stations,
    }
