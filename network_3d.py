import math
import numpy as np
import pandas as pd
from scipy.stats import chi2


def adjust_3d_network(
    df_input: pd.DataFrame,
    fixed_stations: dict | None = None,
    const_name: str = "SPGR",
    Ta=None,
    jns: int = 1,
    conf_level: float = 0.95,
    from_first: bool = False,
):
    """
    3D Geodetic Vector Network Least Squares Adjustment.
    Supports single or multiple constrained (fixed) stations.

    Parameters
    ----------
    df_input : pd.DataFrame
        Columns: [Col0, Col1, dX, dY, dZ, Var_dX, Cov_dXdY, Cov_dXdZ, Var_dY, Cov_dYdZ, Var_dZ]
        By default (from_first=False), matches existing GEOADJUST format: Col0 = To, Col1 = From.
        If from_first=True (e.g., RINEX baseline output), Col0 = From, Col1 = To.
    fixed_stations : dict[str, list[float]] | None
        Mapping of {Station_Name: [X, Y, Z]}. If None, falls back to single station (const_name, Ta).
    """
    if fixed_stations is None or len(fixed_stations) == 0:
        if Ta is None:
            Ta = [-1468840.404, 6203485.795, 200173.714]
        fixed_stations = {str(const_name).strip(): [float(Ta[0]), float(Ta[1]), float(Ta[2])]}

    # Normalize fixed station names and coordinates
    fixed_map = {
        str(k).strip(): np.array(v, dtype=float).reshape(3, 1)
        for k, v in fixed_stations.items()
    }

    # Auto-detect column order if headers explicitly say "From" and "To"
    col0_name = str(df_input.columns[0]).strip().lower()
    col1_name = str(df_input.columns[1]).strip().lower()
    if "from" in col0_name and "to" in col1_name:
        from_first = True
    elif "to" in col0_name and "from" in col1_name:
        from_first = False

    if from_first:
        from_list = df_input.iloc[:, 0].astype(str).str.strip().tolist()
        to_list = df_input.iloc[:, 1].astype(str).str.strip().tolist()
    else:
        to_list = df_input.iloc[:, 0].astype(str).str.strip().tolist()
        from_list = df_input.iloc[:, 1].astype(str).str.strip().tolist()

    num = df_input.iloc[:, 2:11].to_numpy(dtype=float)
    dx = num[:, 0]
    dy = num[:, 1]
    dz = num[:, 2]
    cv = num[:, 3:9]

    num_obs = len(dx)

    # Standardize Station List Order
    stn = []
    for station in from_list + to_list:
        if station not in stn:
            stn.append(station)

    # Validate that at least one fixed station exists in the network
    active_fixed = [s for s in fixed_map if s in stn]
    if not active_fixed:
        raise ValueError(
            f"None of the specified fixed stations ({', '.join(fixed_map.keys())}) exist in the network stations ({', '.join(stn)})."
        )

    num_stn = len(stn)

    # 1. Build Full Design Matrix (A)
    # Observation equation: dX_obs = X_to - X_from
    A_full = np.zeros((num_obs * 3, num_stn * 3))
    for i in range(num_obs):
        from_idx = stn.index(from_list[i])
        to_idx = stn.index(to_list[i])
        for v in range(3):
            row_idx = i * 3 + v
            A_full[row_idx, from_idx * 3 + v] = -1.0
            A_full[row_idx, to_idx * 3 + v] = 1.0

    # 2. Build Block Diagonal Covariance Matrix (C_l) & Weight Matrix (W)
    cov_matrix = np.zeros((num_obs * 3, num_obs * 3))
    for i in range(num_obs):
        idx = i * 3
        cov_block = np.array([
            [cv[i, 0], cv[i, 1], cv[i, 2]],
            [cv[i, 1], cv[i, 3], cv[i, 4]],
            [cv[i, 2], cv[i, 4], cv[i, 5]],
        ], dtype=float)
        # Ensure numerical stability for inversion
        cov_matrix[idx : idx + 3, idx : idx + 3] = cov_block

    W = np.linalg.inv(cov_matrix)

    # 3. Build Observation Vector (L)
    L_obs = np.zeros((num_obs * 3, 1))
    for i in range(num_obs):
        L_obs[i * 3 : i * 3 + 3, 0] = [dx[i], dy[i], dz[i]]

    # 4. Partition Fixed vs Unknown Stations (Supports Single or Multiple Fixed Stations)
    unk_stn = list(stn)
    fixed_indices = [stn.index(c) for c in active_fixed]

    cols_to_delete = []
    for f_idx in sorted(fixed_indices, reverse=True):
        cols_to_delete.extend([f_idx * 3, f_idx * 3 + 1, f_idx * 3 + 2])
        unk_stn.pop(f_idx)

    if len(unk_stn) == 0:
        raise ValueError("All stations in the network are fixed. Leave at least one unknown station to adjust.")

    A = np.delete(A_full, cols_to_delete, axis=1)

    # Adjust Observation Vector L with all fixed station coordinates
    # Since v = A*X_unk - (L_obs + X_from_fixed - X_to_fixed)
    L = L_obs.copy()
    for i in range(num_obs):
        if from_list[i] in fixed_map:
            L[i * 3 : i * 3 + 3] += fixed_map[from_list[i]]
        if to_list[i] in fixed_map:
            L[i * 3 : i * 3 + 3] -= fixed_map[to_list[i]]

    # 5. Least-Squares Solution: X = (A^T * W * A)^(-1) * (A^T * W * L)
    N = A.T @ W @ A
    N_inv = np.linalg.inv(N)
    U = A.T @ W @ L
    X = N_inv @ U

    # 6. Residuals & Precision Statistics
    V = A @ X - L
    vTpv = float((V.T @ W @ V)[0, 0])
    num_unknown_params = int(A.shape[1])
    num_obs_eqs = int(A.shape[0])
    dof = int(num_obs_eqs - num_unknown_params)
    dof_calc = max(dof, 1)

    sigma0_sq = vTpv / dof_calc
    sigma0 = float(np.sqrt(max(sigma0_sq, 0.0)))

    # StarNet-aligned Chi-Square 5% Test (Two-tailed alpha = 0.05)
    alpha = 1.0 - conf_level
    if dof > 0:
        c2_lo_raw = float(chi2.ppf(alpha / 2.0, dof))
        c2_hi_raw = float(chi2.ppf(1.0 - alpha / 2.0, dof))
        chi2_lower = math.sqrt(c2_lo_raw / dof)
        chi2_upper = math.sqrt(c2_hi_raw / dof)
        if chi2_lower <= sigma0 <= chi2_upper:
            chi2_status = "Passed"
        else:
            chi2_status = "Failed"
    else:
        chi2_lower = 0.0
        chi2_upper = 0.0
        chi2_status = "N/A (DOF = 0)"

    Cx = sigma0_sq * N_inv
    std_x = np.sqrt(np.maximum(np.diag(Cx), 0.0))

    num_unk = len(unk_stn)
    g = X.reshape((num_unk, 3), order="C")
    std_g = std_x.reshape((num_unk, 3), order="C")
    z_crit = 1.959963984540054  # 95% confidence multiplier

    # Build Output Station Coordinates & Error Propagation DataFrame
    stations_list = []
    for f_stn in active_fixed:
        coords_f = fixed_map[f_stn]
        stations_list.append({
            "Station": f_stn,
            "X (m)": float(coords_f[0, 0]),
            "Y (m)": float(coords_f[1, 0]),
            "Z (m)": float(coords_f[2, 0]),
            "σX (mm)": 0.000,
            "σY (mm)": 0.000,
            "σZ (mm)": 0.000,
            "95% CI 3D (mm)": 0.000,
            "Status": "Fixed Constraint",
        })

    for st in range(num_unk):
        sx_mm = float(std_g[st, 0] * 1000.0)
        sy_mm = float(std_g[st, 1] * 1000.0)
        sz_mm = float(std_g[st, 2] * 1000.0)
        ci_3d_mm = z_crit * math.sqrt(sx_mm ** 2 + sy_mm ** 2 + sz_mm ** 2)
        stations_list.append({
            "Station": unk_stn[st],
            "X (m)": float(g[st, 0]),
            "Y (m)": float(g[st, 1]),
            "Z (m)": float(g[st, 2]),
            "σX (mm)": sx_mm,
            "σY (mm)": sy_mm,
            "σZ (mm)": sz_mm,
            "95% CI 3D (mm)": ci_3d_mm,
            "Status": "Adjusted",
        })

    df_stations = pd.DataFrame(stations_list)

    # Build Output Residuals DataFrame (preserving baseline observations + residuals)
    residuals_list = []
    for i in range(num_obs):
        bl_len = math.sqrt(dx[i] ** 2 + dy[i] ** 2 + dz[i] ** 2)
        residuals_list.append({
            "From": from_list[i],
            "To": to_list[i],
            "dX (m)": float(dx[i]),
            "dY (m)": float(dy[i]),
            "dZ (m)": float(dz[i]),
            "Length (m)": bl_len,
            "V_dX (m)": float(V[i * 3, 0]),
            "V_dY (m)": float(V[i * 3 + 1, 0]),
            "V_dZ (m)": float(V[i * 3 + 2, 0]),
        })

    df_residuals = pd.DataFrame(residuals_list)

    return {
        "stations": df_stations,
        "residuals": df_residuals,
        "num_stations": num_stn,
        "num_obs": num_obs,
        "num_obs_eqs": num_obs_eqs,
        "num_unknowns": num_unknown_params,
        "sigma0_sq": sigma0_sq,
        "sigma0": sigma0,
        "dof": dof,
        "vTpv": vTpv,
        "chi2_status": chi2_status,
        "chi2_lower": chi2_lower,
        "chi2_upper": chi2_upper,
        "X": X,
        "A": A,
        "W": W,
    }
