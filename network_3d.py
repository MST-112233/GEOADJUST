import re
import math
from datetime import datetime
from itertools import combinations
import numpy as np
import pandas as pd
from scipy.stats import chi2

# WGS84 / GPS Physical Constants
MU_EARTH = 3.986005e14          # Earth's gravitational constant (m^3/s^2)
OMEGA_EARTH = 7.2921151467e-5   # Earth rotation rate (rad/s)
C_LIGHT = 299792458.0           # Speed of light (m/s)
F_REL = -4.442807633e-10        # Relativistic correction constant (s/m^(1/2))


def extract_station_name_from_filename(filename: str) -> str:
    """
    Extracts clean station code from RINEX 2.x (e.g. MIRI1200.11O -> MIRI)
    or RINEX 3.x (e.g. MIRI00MYS_R_2024... -> MIRI) filenames.
    """
    base = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem = base.split(".")[0].strip().upper()
    if len(stem) >= 4:
        return stem[:4]
    return stem or "STN"


def _parse_rinex_float(s: str) -> float:
    s = s.strip().replace("D", "E").replace("d", "e")
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _datetime_to_gps_seconds(dt: datetime) -> tuple[int, float]:
    gps_epoch = datetime(1980, 1, 6, 0, 0, 0)
    total_sec = (dt - gps_epoch).total_seconds()
    week = int(total_sec // 604800)
    sow = total_sec - week * 604800
    return week, sow


def parse_rinex_nav(file_bytes: bytes) -> dict:
    """Parses RINEX 2.x and 3.x Broadcast Navigation files."""
    text = file_bytes.decode("utf-8", errors="ignore")
    lines = text.splitlines()

    version = 2.11
    header_end_idx = 0
    for idx, line in enumerate(lines):
        if "RINEX VERSION / TYPE" in line:
            try:
                version = float(line[:9].strip())
            except ValueError:
                pass
        if "END OF HEADER" in line:
            header_end_idx = idx + 1
            break

    ephemeris = {}
    i = header_end_idx
    n_lines = len(lines)

    while i < n_lines:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        if version >= 3.0:
            sat_id = line[:3].strip()
            if not sat_id or sat_id[0] not in ("G", "R", "E", "C", "J", "I", "S"):
                i += 1
                continue

            if sat_id.startswith("G") and i + 7 < n_lines:
                try:
                    year, month, day = int(line[4:8]), int(line[9:11]), int(line[12:14])
                    hour, minute, sec = int(line[15:17]), int(line[18:20]), float(line[21:23])
                    _, toc_sow = _datetime_to_gps_seconds(datetime(year, month, day, hour, minute, int(sec)))

                    af0, af1, af2 = _parse_rinex_float(line[23:42]), _parse_rinex_float(line[42:61]), _parse_rinex_float(line[61:80])
                    l1, l2, l3, l4, l5 = lines[i + 1], lines[i + 2], lines[i + 3], lines[i + 4], lines[i + 5]

                    ephemeris.setdefault(sat_id, []).append({
                        "sat": sat_id, "toc": toc_sow,
                        "af0": af0, "af1": af1, "af2": af2,
                        "iode": _parse_rinex_float(l1[4:23]), "crs": _parse_rinex_float(l1[23:42]),
                        "delta_n": _parse_rinex_float(l1[42:61]), "m0": _parse_rinex_float(l1[61:80]),
                        "cuc": _parse_rinex_float(l2[4:23]), "ecc": _parse_rinex_float(l2[23:42]),
                        "cus": _parse_rinex_float(l2[42:61]), "sqrt_a": _parse_rinex_float(l2[61:80]),
                        "toe": _parse_rinex_float(l3[4:23]), "cic": _parse_rinex_float(l3[23:42]),
                        "omega0": _parse_rinex_float(l3[42:61]), "cis": _parse_rinex_float(l3[61:80]),
                        "i0": _parse_rinex_float(l4[4:23]), "crc": _parse_rinex_float(l4[23:42]),
                        "omega": _parse_rinex_float(l4[42:61]), "omega_dot": _parse_rinex_float(l4[61:80]),
                        "idot": _parse_rinex_float(l5[4:23]), "week": _parse_rinex_float(l5[42:61]),
                    })
                except Exception:
                    pass
                i += 8
            elif sat_id[0] in ("R", "S"):
                i += 4
            else:
                i += 8
        else:
            if i + 7 >= n_lines:
                break
            try:
                prn_num = int(line[:2].strip())
                sat_id = f"G{prn_num:02d}"
                yr = int(line[3:5])
                year = 2000 + yr if yr < 80 else 1900 + yr
                month, day = int(line[6:8]), int(line[9:11])
                hour, minute, sec = int(line[12:14]), int(line[15:17]), float(line[17:22])
                _, toc_sow = _datetime_to_gps_seconds(datetime(year, month, day, hour, minute, int(sec)))

                af0, af1, af2 = _parse_rinex_float(line[22:41]), _parse_rinex_float(line[41:60]), _parse_rinex_float(line[60:79])
                l1, l2, l3, l4, l5 = lines[i + 1], lines[i + 2], lines[i + 3], lines[i + 4], lines[i + 5]

                ephemeris.setdefault(sat_id, []).append({
                    "sat": sat_id, "toc": toc_sow,
                    "af0": af0, "af1": af1, "af2": af2,
                    "iode": _parse_rinex_float(l1[3:22]), "crs": _parse_rinex_float(l1[22:41]),
                    "delta_n": _parse_rinex_float(l1[41:60]), "m0": _parse_rinex_float(l1[60:79]),
                    "cuc": _parse_rinex_float(l2[3:22]), "ecc": _parse_rinex_float(l2[22:41]),
                    "cus": _parse_rinex_float(l2[41:60]), "sqrt_a": _parse_rinex_float(l2[60:79]),
                    "toe": _parse_rinex_float(l3[3:22]), "cic": _parse_rinex_float(l3[22:41]),
                    "omega0": _parse_rinex_float(l3[41:60]), "cis": _parse_rinex_float(l3[60:79]),
                    "i0": _parse_rinex_float(l4[3:22]), "crc": _parse_rinex_float(l4[22:41]),
                    "omega": _parse_rinex_float(l4[41:60]), "omega_dot": _parse_rinex_float(l4[60:79]),
                    "idot": _parse_rinex_float(l5[3:22]), "week": _parse_rinex_float(l5[41:60]),
                })
                i += 8
            except Exception:
                i += 1

    return ephemeris


def compute_satellite_position(eph: dict, t_tx: float) -> tuple[np.ndarray, float]:
    a = eph["sqrt_a"] ** 2
    n0 = math.sqrt(MU_EARTH / (a ** 3))
    tk = t_tx - eph["toe"]
    if tk > 302400:
        tk -= 604800
    elif tk < -302400:
        tk += 604800

    n = n0 + eph["delta_n"]
    mk = eph["m0"] + n * tk

    ek = mk
    for _ in range(12):
        ek = mk + eph["ecc"] * math.sin(ek)

    sin_e, cos_e = math.sin(ek), math.cos(ek)
    nu_k = math.atan2(math.sqrt(1.0 - eph["ecc"] ** 2) * sin_e, cos_e - eph["ecc"])
    phi_k = nu_k + eph["omega"]

    sin_2phi, cos_2phi = math.sin(2.0 * phi_k), math.cos(2.0 * phi_k)
    du = eph["cus"] * sin_2phi + eph["cuc"] * cos_2phi
    dr = eph["crs"] * sin_2phi + eph["crc"] * cos_2phi
    di = eph["cis"] * sin_2phi + eph["cic"] * cos_2phi

    uk = phi_k + du
    rk = a * (1.0 - eph["ecc"] * cos_e) + dr
    ik = eph["i0"] + di + eph["idot"] * tk

    xk_prime = rk * math.cos(uk)
    yk_prime = rk * math.sin(uk)

    omega_k = eph["omega0"] + (eph["omega_dot"] - OMEGA_EARTH) * tk - OMEGA_EARTH * eph["toe"]
    cos_om, sin_om = math.cos(omega_k), math.sin(omega_k)
    cos_i, sin_i = math.cos(ik), math.sin(ik)

    x = xk_prime * cos_om - yk_prime * cos_i * sin_om
    y = xk_prime * sin_om + yk_prime * cos_i * cos_om
    z = yk_prime * sin_i

    dt_rel = F_REL * eph["ecc"] * eph["sqrt_a"] * sin_e
    tc = t_tx - eph["toc"]
    if tc > 302400:
        tc -= 604800
    elif tc < -302400:
        tc += 604800
    dt_sv = eph["af0"] + eph["af1"] * tc + eph["af2"] * (tc ** 2) + dt_rel

    return np.array([x, y, z], dtype=float), dt_sv


def parse_rinex_obs(file_bytes: bytes, filename: str = "") -> dict:
    """Parses RINEX 2.x and 3.x Observation files."""
    text = file_bytes.decode("utf-8", errors="ignore")
    lines = text.splitlines()

    version = 2.11
    station_name = extract_station_name_from_filename(filename)
    approx_xyz = np.zeros(3, dtype=float)
    obs_types_v2 = []
    obs_types_v3 = {}
    header_end_idx = 0

    i = 0
    while i < len(lines):
        line = lines[i]
        label = line[60:].strip()

        if "RINEX VERSION / TYPE" in label:
            try:
                version = float(line[:9].strip())
            except ValueError:
                pass
        elif "APPROX POSITION XYZ" in label:
            parts = line[:60].split()
            if len(parts) >= 3:
                approx_xyz = np.array([float(parts[0]), float(parts[1]), float(parts[2])])
        elif "# / TYPES OF OBSERV" in label and version < 3.0:
            n_obs = int(line[:6].strip())
            obs_types_v2.extend(line[6:60].split())
            while len(obs_types_v2) < n_obs and i + 1 < len(lines):
                i += 1
                obs_types_v2.extend(lines[i][6:60].split())
        elif "SYS / # / OBS TYPES" in label and version >= 3.0:
            sys_char = line[0]
            n_obs = int(line[3:6].strip())
            codes = line[7:60].split()
            while len(codes) < n_obs and i + 1 < len(lines):
                i += 1
                codes.extend(lines[i][7:60].split())
            obs_types_v3[sys_char] = codes
        elif "END OF HEADER" in label:
            header_end_idx = i + 1
            break
        i += 1

    epochs = []
    idx = header_end_idx
    n_lines = len(lines)

    if version >= 3.0:
        while idx < n_lines:
            line = lines[idx]
            if line.startswith(">"):
                try:
                    year, month, day = int(line[2:6]), int(line[7:9]), int(line[10:12])
                    hour, minute, sec = int(line[13:15]), int(line[16:18]), float(line[18:29])
                    flag = int(line[30:32].strip() or "0")
                    n_sats = int(line[32:35].strip())
                    dt = datetime(year, month, day, hour, minute, int(sec))
                    week, sow = _datetime_to_gps_seconds(dt)
                    sow += (sec - int(sec))

                    idx += 1
                    if flag > 1:
                        idx += n_sats
                        continue

                    sat_obs = {}
                    for _ in range(n_sats):
                        if idx >= n_lines:
                            break
                        sline = lines[idx]
                        idx += 1
                        sat_id = sline[:3].strip()
                        sys_c = sat_id[0] if sat_id else ""
                        codes = obs_types_v3.get(sys_c, [])
                        vals = {}
                        for k, code in enumerate(codes):
                            start = 3 + k * 16
                            end = start + 14
                            if start < len(sline):
                                raw_v = sline[start:end].strip()
                                if raw_v:
                                    try:
                                        vals[code] = float(raw_v)
                                    except ValueError:
                                        pass
                        sat_obs[sat_id] = vals

                    epochs.append({"dt": dt, "week": week, "sow": sow, "sats": sat_obs})
                except Exception:
                    idx += 1
            else:
                idx += 1
    else:
        n_types = len(obs_types_v2)
        lines_per_sat = max(1, math.ceil(n_types / 5))
        epoch_re = re.compile(r"^\s*(\d{2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d+\.\d+)\s+(\d)\s+(\d+)")

        while idx < n_lines:
            line = lines[idx]
            m = epoch_re.match(line)
            if m:
                try:
                    yr = int(m.group(1))
                    year = 2000 + yr if yr < 80 else 1900 + yr
                    month, day = int(m.group(2)), int(m.group(3))
                    hour, minute = int(m.group(4)), int(m.group(5))
                    sec = float(m.group(6))
                    flag = int(m.group(7))
                    n_sats = int(m.group(8))

                    sat_str = line[32:68]
                    idx += 1
                    extra_header_lines = max(0, math.ceil(n_sats / 12) - 1)
                    for _ in range(extra_header_lines):
                        if idx < n_lines:
                            sat_str += lines[idx][32:68]
                            idx += 1

                    if flag > 1:
                        idx += n_sats * lines_per_sat
                        continue

                    sat_ids = []
                    for s_i in range(n_sats):
                        token = sat_str[s_i * 3 : (s_i + 1) * 3].strip()
                        if not token:
                            continue
                        if token[0].isdigit():
                            token = f"G{int(token):02d}"
                        elif len(token) == 2 and token[1].isdigit():
                            token = f"{token[0]}0{token[1]}"
                        sat_ids.append(token)

                    dt = datetime(year, month, day, hour, minute, int(sec))
                    week, sow = _datetime_to_gps_seconds(dt)
                    sow += (sec - int(sec))

                    sat_obs = {}
                    for sat_id in sat_ids:
                        vals = {}
                        for t_idx in range(n_types):
                            l_offset = t_idx // 5
                            c_offset = (t_idx % 5) * 16
                            if idx + l_offset < n_lines:
                                obs_line = lines[idx + l_offset]
                                raw_v = obs_line[c_offset : c_offset + 14].strip()
                                if raw_v:
                                    try:
                                        vals[obs_types_v2[t_idx]] = float(raw_v)
                                    except ValueError:
                                        pass
                        sat_obs[sat_id] = vals
                        idx += lines_per_sat

                    epochs.append({"dt": dt, "week": week, "sow": sow, "sats": sat_obs})
                except Exception:
                    idx += 1
            else:
                idx += 1

    return {
        "version": version,
        "station": station_name,
        "approx_xyz": approx_xyz,
        "epochs": epochs,
    }


def estimate_receiver_spp(obs_data: dict, nav_eph: dict, max_epochs: int = 100) -> dict:
    epochs = obs_data["epochs"]
    if not epochs:
        raise ValueError(f"No valid observation epochs found in {obs_data['station']}.")

    step = max(1, len(epochs) // max_epochs)
    sampled_epochs = epochs[::step]

    x_est = obs_data["approx_xyz"].copy()
    if np.linalg.norm(x_est) < 1.0e5:
        x_est = np.array([-1468840.0, 6203485.0, 200173.0], dtype=float)

    epoch_solutions = []
    for ep in sampled_epochs:
        sow = ep["sow"]
        sat_positions = []
        pr_corrected = []

        for sat_id, obs_vals in ep["sats"].items():
            if not sat_id.startswith("G") or sat_id not in nav_eph:
                continue
            pr = next((obs_vals[c] for c in ("C1C", "C1", "P1", "C1W", "C1P", "C2W", "C2C", "P2") if c in obs_vals and obs_vals[c] > 1.0e6), None)
            if pr is None:
                continue

            eph = min(nav_eph[sat_id], key=lambda e: abs(sow - e["toe"]))
            t_tx = sow - pr / C_LIGHT
            sat_pos, dt_sv = compute_satellite_position(eph, t_tx)

            tau = pr / C_LIGHT
            rot_angle = OMEGA_EARTH * tau
            rot_mat = np.array([
                [math.cos(rot_angle), math.sin(rot_angle), 0.0],
                [-math.sin(rot_angle), math.cos(rot_angle), 0.0],
                [0.0, 0.0, 1.0],
            ])
            sat_positions.append(rot_mat @ sat_pos)
            pr_corrected.append(pr + C_LIGHT * dt_sv)

        if len(sat_positions) < 4:
            continue

        sat_positions = np.array(sat_positions)
        pr_corrected = np.array(pr_corrected)

        clk_bias = 0.0
        for _ in range(8):
            diff = sat_positions - x_est
            ranges = np.linalg.norm(diff, axis=1)
            if np.any(ranges < 1.0):
                break
            H = np.zeros((len(ranges), 4))
            H[:, 0:3] = -diff / ranges[:, None]
            H[:, 3] = 1.0
            omc = pr_corrected - (ranges + clk_bias)
            dx_sol, _, _, _ = np.linalg.lstsq(H, omc, rcond=None)
            x_est += dx_sol[0:3]
            clk_bias += dx_sol[3]
            if np.linalg.norm(dx_sol[0:3]) < 1e-4:
                break

        epoch_solutions.append(x_est.copy())

    if not epoch_solutions:
        if np.linalg.norm(obs_data["approx_xyz"]) > 1.0e5:
            return {
                "xyz": obs_data["approx_xyz"],
                "cov": np.diag([0.0025, 0.0025, 0.0025]),
                "epochs_used": 0,
            }
        raise ValueError(f"Insufficient common GPS satellites (<4) between OBS ({obs_data['station']}) and NAV file.")

    sol_arr = np.array(epoch_solutions)
    mean_xyz = np.mean(sol_arr, axis=0)
    if len(sol_arr) > 3:
        cov_xyz = np.cov(sol_arr.T) / len(sol_arr) + np.eye(3) * 1e-5
    else:
        cov_xyz = np.diag([1e-4, 1e-4, 1e-4])

    return {
        "xyz": mean_xyz,
        "cov": cov_xyz,
        "epochs_used": len(sol_arr),
    }


def process_rinex_network(obs_files: list, nav_files: list) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Processes RINEX Observation files (2.x / 3.x) and Navigation file(s)
    into baseline vectors (dX, dY, dZ + 3x3 Covariance) and station summary.
    Station names are derived from the uploaded RINEX observation filenames.
    """
    merged_nav = {}
    for nf in nav_files:
        eph_part = parse_rinex_nav(nf.getvalue())
        for sat_id, recs in eph_part.items():
            merged_nav.setdefault(sat_id, []).extend(recs)

    if not merged_nav:
        raise ValueError("No valid GPS broadcast ephemeris records found in the uploaded Navigation file(s).")

    station_results = {}
    station_rows = []

    for of in obs_files:
        obs_parsed = parse_rinex_obs(of.getvalue(), of.name)
        stn_name = obs_parsed["station"]
        if stn_name in station_results:
            stn_name = f"{stn_name}_{len(station_results)+1}"

        spp = estimate_receiver_spp(obs_parsed, merged_nav)
        station_results[stn_name] = spp
        station_rows.append({
            "Station": stn_name,
            "Source File": of.name,
            "RINEX Ver": f"{obs_parsed['version']:.2f}",
            "Epochs Found": len(obs_parsed["epochs"]),
            "Epochs Solved": spp["epochs_used"],
            "Est. X (m)": round(float(spp["xyz"][0]), 4),
            "Est. Y (m)": round(float(spp["xyz"][1]), 4),
            "Est. Z (m)": round(float(spp["xyz"][2]), 4),
        })

    if len(station_results) < 2:
        raise ValueError("Please upload at least 2 RINEX Observation files to form baselines.")

    stn_names = list(station_results.keys())
    baseline_rows = []

    for stn_from, stn_to in combinations(stn_names, 2):
        res_from = station_results[stn_from]
        res_to = station_results[stn_to]

        dvec = res_to["xyz"] - res_from["xyz"]
        cov_bl = 0.05 * (res_from["cov"] + res_to["cov"]) + np.diag([1e-6, 1e-6, 1e-6])

        baseline_rows.append({
            "From": stn_from,
            "To": stn_to,
            "dX (m)": float(dvec[0]),
            "dY (m)": float(dvec[1]),
            "dZ (m)": float(dvec[2]),
            "Var_dX": float(cov_bl[0, 0]),
            "Cov_dXdY": float(cov_bl[0, 1]),
            "Cov_dXdZ": float(cov_bl[0, 2]),
            "Var_dY": float(cov_bl[1, 1]),
            "Cov_dYdZ": float(cov_bl[1, 2]),
            "Var_dZ": float(cov_bl[2, 2]),
        })

    return pd.DataFrame(baseline_rows), pd.DataFrame(station_rows)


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
    """
    if fixed_stations is None or len(fixed_stations) == 0:
        if Ta is None:
            Ta = [-1468840.404, 6203485.795, 200173.714]
        fixed_stations = {str(const_name).strip(): [float(Ta[0]), float(Ta[1]), float(Ta[2])]}

    fixed_map = {
        str(k).strip(): np.array(v, dtype=float).reshape(3, 1)
        for k, v in fixed_stations.items()
    }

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

    stn = []
    for station in from_list + to_list:
        if station not in stn:
            stn.append(station)

    active_fixed = [s for s in fixed_map if s in stn]
    if not active_fixed:
        raise ValueError(
            f"None of the selected fixed stations ({', '.join(fixed_map.keys())}) exist in the network ({', '.join(stn)})."
        )

    num_stn = len(stn)

    # 1. Design Matrix A
    A_full = np.zeros((num_obs * 3, num_stn * 3))
    for i in range(num_obs):
        from_idx = stn.index(from_list[i])
        to_idx = stn.index(to_list[i])
        for v in range(3):
            row_idx = i * 3 + v
            A_full[row_idx, from_idx * 3 + v] = -1.0
            A_full[row_idx, to_idx * 3 + v] = 1.0

    # 2. Block Diagonal Covariance Matrix & Weight Matrix
    cov_matrix = np.zeros((num_obs * 3, num_obs * 3))
    for i in range(num_obs):
        idx = i * 3
        cov_matrix[idx : idx + 3, idx : idx + 3] = np.array([
            [cv[i, 0], cv[i, 1], cv[i, 2]],
            [cv[i, 1], cv[i, 3], cv[i, 4]],
            [cv[i, 2], cv[i, 4], cv[i, 5]],
        ], dtype=float)

    W = np.linalg.inv(cov_matrix)

    # 3. Observation Vector L
    L_obs = np.zeros((num_obs * 3, 1))
    for i in range(num_obs):
        L_obs[i * 3 : i * 3 + 3, 0] = [dx[i], dy[i], dz[i]]

    # 4. Partition Fixed vs Unknown Stations
    unk_stn = list(stn)
    fixed_indices = [stn.index(c) for c in active_fixed]

    cols_to_delete = []
    for f_idx in sorted(fixed_indices, reverse=True):
        cols_to_delete.extend([f_idx * 3, f_idx * 3 + 1, f_idx * 3 + 2])
        unk_stn.pop(f_idx)

    if len(unk_stn) == 0:
        raise ValueError("All stations are marked as Fixed. At least one station must remain unfixed (Unknown) to adjust.")

    A = np.delete(A_full, cols_to_delete, axis=1)

    L = L_obs.copy()
    for i in range(num_obs):
        if from_list[i] in fixed_map:
            L[i * 3 : i * 3 + 3] += fixed_map[from_list[i]]
        if to_list[i] in fixed_map:
            L[i * 3 : i * 3 + 3] -= fixed_map[to_list[i]]

    # 5. Least-Squares Solution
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

    alpha = 1.0 - conf_level
    if dof > 0:
        c2_lo_raw = float(chi2.ppf(alpha / 2.0, dof))
        c2_hi_raw = float(chi2.ppf(1.0 - alpha / 2.0, dof))
        chi2_lower = math.sqrt(c2_lo_raw / dof)
        chi2_upper = math.sqrt(c2_hi_raw / dof)
        chi2_status = "Passed" if (chi2_lower <= sigma0 <= chi2_upper) else "Failed"
    else:
        chi2_lower = 0.0
        chi2_upper = 0.0
        chi2_status = "N/A (DOF = 0)"

    Cx = sigma0_sq * N_inv
    std_x = np.sqrt(np.maximum(np.diag(Cx), 0.0))

    num_unk = len(unk_stn)
    g = X.reshape((num_unk, 3), order="C")
    std_g = std_x.reshape((num_unk, 3), order="C")
    z_crit = 1.959963984540054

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
