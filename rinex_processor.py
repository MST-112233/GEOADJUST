import re
import math
from datetime import datetime
from itertools import combinations
import numpy as np
import pandas as pd

# WGS84 / GPS Physical Constants
MU_EARTH = 3.986005e14          # Earth's gravitational constant (m^3/s^2)
OMEGA_EARTH = 7.2921151467e-5   # Earth rotation rate (rad/s)
C_LIGHT = 299792458.0           # Speed of light (m/s)
F_REL = -4.442807633e-10        # Relativistic correction constant (s/m^(1/2))


def _parse_rinex_float(s: str) -> float:
    """Converts RINEX FORTRAN D/E notation string to Python float."""
    s = s.strip().replace("D", "E").replace("d", "e")
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _datetime_to_gps_seconds(dt: datetime) -> tuple[int, float]:
    """Converts a UTC/GPS datetime to (GPS_week, GPS_seconds_of_week)."""
    gps_epoch = datetime(1980, 1, 6, 0, 0, 0)
    delta = dt - gps_epoch
    total_sec = delta.total_seconds()
    week = int(total_sec // 604800)
    sow = total_sec - week * 604800
    return week, sow


def parse_rinex_nav(file_bytes: bytes, filename: str = "") -> dict:
    """
    Parses RINEX 2.x and RINEX 3.x Navigation files (Broadcast Ephemeris).
    Returns a dictionary keyed by PRN (e.g. 'G01') containing lists of ephemeris dicts.
    """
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
            # RINEX 3.x Navigation Record (8 lines per satellite epoch)
            sat_id = line[:3].strip()
            if not sat_id or sat_id[0] not in ("G", "R", "E", "C", "J", "I", "S"):
                i += 1
                continue

            # Currently process GPS ('G') broadcast Keplerian records for baseline SPP/DD
            if sat_id.startswith("G") and i + 7 < n_lines:
                try:
                    year = int(line[4:8])
                    month = int(line[9:11])
                    day = int(line[12:14])
                    hour = int(line[15:17])
                    minute = int(line[18:20])
                    sec = float(line[21:23])
                    toc_dt = datetime(year, month, day, hour, minute, int(sec))
                    _, toc_sow = _datetime_to_gps_seconds(toc_dt)

                    af0 = _parse_rinex_float(line[23:42])
                    af1 = _parse_rinex_float(line[42:61])
                    af2 = _parse_rinex_float(line[61:80])

                    l1 = lines[i + 1]
                    iode = _parse_rinex_float(l1[4:23])
                    crs = _parse_rinex_float(l1[23:42])
                    delta_n = _parse_rinex_float(l1[42:61])
                    m0 = _parse_rinex_float(l1[61:80])

                    l2 = lines[i + 2]
                    cuc = _parse_rinex_float(l2[4:23])
                    ecc = _parse_rinex_float(l2[23:42])
                    cus = _parse_rinex_float(l2[42:61])
                    sqrt_a = _parse_rinex_float(l2[61:80])

                    l3 = lines[i + 3]
                    toe = _parse_rinex_float(l3[4:23])
                    cic = _parse_rinex_float(l3[23:42])
                    omega0 = _parse_rinex_float(l3[42:61])
                    cis = _parse_rinex_float(l3[61:80])

                    l4 = lines[i + 4]
                    i0 = _parse_rinex_float(l4[4:23])
                    crc = _parse_rinex_float(l4[23:42])
                    omega = _parse_rinex_float(l4[42:61])
                    omega_dot = _parse_rinex_float(l4[61:80])

                    l5 = lines[i + 5]
                    idot = _parse_rinex_float(l5[4:23])
                    week = _parse_rinex_float(l5[42:61])

                    ephemeris.setdefault(sat_id, []).append({
                        "sat": sat_id, "toc": toc_sow, "toe": toe, "week": week,
                        "af0": af0, "af1": af1, "af2": af2,
                        "crs": crs, "delta_n": delta_n, "m0": m0,
                        "cuc": cuc, "ecc": ecc, "cus": cus, "sqrt_a": sqrt_a,
                        "cic": cic, "omega0": omega0, "cis": cis,
                        "i0": i0, "crc": crc, "omega": omega, "omega_dot": omega_dot,
                        "idot": idot, "iode": iode
                    })
                except Exception:
                    pass
                i += 8
            elif sat_id[0] in ("R", "S"):
                i += 4
            else:
                i += 8
        else:
            # RINEX 2.x GPS Navigation Record (8 lines per epoch)
            if i + 7 >= n_lines:
                break
            try:
                prn_num = int(line[:2].strip())
                sat_id = f"G{prn_num:02d}"
                yr = int(line[3:5])
                year = 2000 + yr if yr < 80 else 1900 + yr
                month = int(line[6:8])
                day = int(line[9:11])
                hour = int(line[12:14])
                minute = int(line[15:17])
                sec = float(line[17:22])
                toc_dt = datetime(year, month, day, hour, minute, int(sec))
                _, toc_sow = _datetime_to_gps_seconds(toc_dt)

                af0 = _parse_rinex_float(line[22:41])
                af1 = _parse_rinex_float(line[41:60])
                af2 = _parse_rinex_float(line[60:79])

                l1 = lines[i + 1]
                iode = _parse_rinex_float(l1[3:22])
                crs = _parse_rinex_float(l1[22:41])
                delta_n = _parse_rinex_float(l1[41:60])
                m0 = _parse_rinex_float(l1[60:79])

                l2 = lines[i + 2]
                cuc = _parse_rinex_float(l2[3:22])
                ecc = _parse_rinex_float(l2[22:41])
                cus = _parse_rinex_float(l2[41:60])
                sqrt_a = _parse_rinex_float(l2[60:79])

                l3 = lines[i + 3]
                toe = _parse_rinex_float(l3[3:22])
                cic = _parse_rinex_float(l3[22:41])
                omega0 = _parse_rinex_float(l3[41:60])
                cis = _parse_rinex_float(l3[60:79])

                l4 = lines[i + 4]
                i0 = _parse_rinex_float(l4[3:22])
                crc = _parse_rinex_float(l4[22:41])
                omega = _parse_rinex_float(l4[41:60])
                omega_dot = _parse_rinex_float(l4[60:79])

                l5 = lines[i + 5]
                idot = _parse_rinex_float(l5[3:22])
                week = _parse_rinex_float(l5[41:60])

                ephemeris.setdefault(sat_id, []).append({
                    "sat": sat_id, "toc": toc_sow, "toe": toe, "week": week,
                    "af0": af0, "af1": af1, "af2": af2,
                    "crs": crs, "delta_n": delta_n, "m0": m0,
                    "cuc": cuc, "ecc": ecc, "cus": cus, "sqrt_a": sqrt_a,
                    "cic": cic, "omega0": omega0, "cis": cis,
                    "i0": i0, "crc": crc, "omega": omega, "omega_dot": omega_dot,
                    "idot": idot, "iode": iode
                })
                i += 8
            except Exception:
                i += 1

    return ephemeris


def compute_satellite_position(eph: dict, t_tx: float) -> tuple[np.ndarray, float]:
    """Computes ECEF (X, Y, Z) and satellite clock offset (seconds) at transmission time t_tx."""
    a = eph["sqrt_a"] ** 2
    n0 = math.sqrt(MU_EARTH / (a ** 3))
    tk = t_tx - eph["toe"]
    if tk > 302400:
        tk -= 604800
    elif tk < -302400:
        tk += 604800

    n = n0 + eph["delta_n"]
    mk = eph["m0"] + n * tk

    # Solve Kepler's equation E = M + e*sin(E)
    ek = mk
    for _ in range(12):
        ek = mk + eph["ecc"] * math.sin(ek)

    sin_e = math.sin(ek)
    cos_e = math.cos(ek)
    nu_k = math.atan2(math.sqrt(1.0 - eph["ecc"] ** 2) * sin_e, cos_e - eph["ecc"])
    phi_k = nu_k + eph["omega"]

    sin_2phi = math.sin(2.0 * phi_k)
    cos_2phi = math.cos(2.0 * phi_k)

    du = eph["cus"] * sin_2phi + eph["cuc"] * cos_2phi
    dr = eph["crs"] * sin_2phi + eph["crc"] * cos_2phi
    di = eph["cis"] * sin_2phi + eph["cic"] * cos_2phi

    uk = phi_k + du
    rk = a * (1.0 - eph["ecc"] * cos_e) + dr
    ik = eph["i0"] + di + eph["idot"] * tk

    xk_prime = rk * math.cos(uk)
    yk_prime = rk * math.sin(uk)

    omega_k = eph["omega0"] + (eph["omega_dot"] - OMEGA_EARTH) * tk - OMEGA_EARTH * eph["toe"]
    cos_om = math.cos(omega_k)
    sin_om = math.sin(omega_k)
    cos_i = math.cos(ik)
    sin_i = math.sin(ik)

    x = xk_prime * cos_om - yk_prime * cos_i * sin_om
    y = xk_prime * sin_om + yk_prime * cos_i * cos_om
    z = yk_prime * sin_i

    # Relativistic + polynomial clock bias
    dt_rel = F_REL * eph["ecc"] * eph["sqrt_a"] * sin_e
    tc = t_tx - eph["toc"]
    if tc > 302400:
        tc -= 604800
    elif tc < -302400:
        tc += 604800
    dt_sv = eph["af0"] + eph["af1"] * tc + eph["af2"] * (tc ** 2) + dt_rel

    return np.array([x, y, z], dtype=float), dt_sv


def parse_rinex_obs(file_bytes: bytes, filename: str = "") -> dict:
    """
    Parses RINEX 2.x and RINEX 3.x Observation files.
    Extracts station marker name, approximate XYZ, antenna delta, RINEX version, and epochs.
    """
    text = file_bytes.decode("utf-8", errors="ignore")
    lines = text.splitlines()

    version = 2.11
    marker_name = filename.split(".")[0].upper()[:12] if filename else "STN"
    approx_xyz = np.zeros(3, dtype=float)
    ant_delta = np.zeros(3, dtype=float)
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
        elif "MARKER NAME" in label:
            m = line[:60].strip()
            if m:
                marker_name = m
        elif "APPROX POSITION XYZ" in label:
            parts = line[:60].split()
            if len(parts) >= 3:
                approx_xyz = np.array([float(parts[0]), float(parts[1]), float(parts[2])])
        elif "ANTENNA: DELTA H/E/N" in label:
            parts = line[:60].split()
            if len(parts) >= 3:
                ant_delta = np.array([float(parts[0]), float(parts[1]), float(parts[2])])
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
        # RINEX 3.x Observation Epochs
        while idx < n_lines:
            line = lines[idx]
            if line.startswith(">"):
                try:
                    year = int(line[2:6])
                    month = int(line[7:9])
                    day = int(line[10:12])
                    hour = int(line[13:15])
                    minute = int(line[16:18])
                    sec = float(line[18:29])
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
        # RINEX 2.x Observation Epochs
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

                    # Collect satellite IDs across continuation header lines (12 sats per line)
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
        "marker": marker_name,
        "approx_xyz": approx_xyz,
        "ant_delta": ant_delta,
        "epochs": epochs,
    }


def _select_closest_eph(eph_list: list, sow: float) -> dict:
    return min(eph_list, key=lambda e: abs(sow - e["toe"]))


def _extract_pseudorange(obs_dict: dict) -> float | None:
    """Finds primary L1 pseudorange across RINEX 2.x (C1, P1) and 3.x (C1C, C1W, C1P)."""
    for code in ("C1C", "C1", "P1", "C1W", "C1P", "C2W", "C2C", "P2"):
        if code in obs_dict and obs_dict[code] > 1.0e6:
            return obs_dict[code]
    return None


def _extract_carrier_phase(obs_dict: dict) -> float | None:
    """Finds primary L1 carrier phase in cycles across RINEX 2.x (L1) and 3.x (L1C, L1W)."""
    for code in ("L1C", "L1", "L1W", "L1P"):
        if code in obs_dict and abs(obs_dict[code]) > 1.0:
            return obs_dict[code]
    return None


def estimate_receiver_spp(obs_data: dict, nav_eph: dict, max_epochs: int = 120) -> dict:
    """
    Computes Least-Squares Single Point Positioning (SPP) ECEF coordinates & covariance
    from RINEX Observation + Broadcast Navigation ephemeris.
    """
    epochs = obs_data["epochs"]
    if not epochs:
        raise ValueError(f"No valid observation epochs found in {obs_data['marker']}.")

    # Subsample evenly if file is huge (e.g., 1Hz 24-hour file) to keep UI responsive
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
            pr = _extract_pseudorange(obs_vals)
            if pr is None:
                continue

            eph = _select_closest_eph(nav_eph[sat_id], sow)
            t_tx = sow - pr / C_LIGHT
            sat_pos, dt_sv = compute_satellite_position(eph, t_tx)

            # Earth rotation (Sagnac) correction during signal travel time
            tau = pr / C_LIGHT
            rot_angle = OMEGA_EARTH * tau
            rot_mat = np.array([
                [math.cos(rot_angle), math.sin(rot_angle), 0.0],
                [-math.sin(rot_angle), math.cos(rot_angle), 0.0],
                [0.0, 0.0, 1.0],
            ])
            sat_pos_rot = rot_mat @ sat_pos

            sat_positions.append(sat_pos_rot)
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
                "method": "Header Approx XYZ Fallback",
            }
        raise ValueError(f"Insufficient common GPS satellites (<4) between OBS ({obs_data['marker']}) and NAV file.")

    sol_arr = np.array(epoch_solutions)
    mean_xyz = np.mean(sol_arr, axis=0)
    if len(sol_arr) > 3:
        cov_xyz = np.cov(sol_arr.T) / len(sol_arr)
        # Regularize diagonal to ensure positive-definite baseline covariance
        cov_xyz = cov_xyz + np.eye(3) * 1e-5
    else:
        cov_xyz = np.diag([1e-4, 1e-4, 1e-4])

    return {
        "xyz": mean_xyz,
        "cov": cov_xyz,
        "epochs_used": len(sol_arr),
        "method": "Broadcast Ephemeris Least-Squares",
    }


def process_rinex_network(obs_files: list, nav_files: list) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Processes multiple RINEX Observation files (2.x / 3.x) and Navigation file(s)
    into:
      1) df_baselines: Compatible with adjust_3d_network()
         [From, To, dX, dY, dZ, Var_dX, Cov_dXdY, Cov_dXdZ, Var_dY, Cov_dYdZ, Var_dZ]
      2) df_stations_summary: Summary table of extracted RINEX stations
    """
    merged_nav = {}
    for nf in nav_files:
        eph_part = parse_rinex_nav(nf.getvalue(), nf.name)
        for sat_id, recs in eph_part.items():
            merged_nav.setdefault(sat_id, []).extend(recs)

    if not merged_nav:
        raise ValueError("No valid GPS broadcast ephemeris records found in the uploaded Navigation file(s).")

    station_results = {}
    station_rows = []

    for of in obs_files:
        obs_parsed = parse_rinex_obs(of.getvalue(), of.name)
        stn_name = obs_parsed["marker"].strip()
        if stn_name in station_results:
            stn_name = f"{stn_name}_{len(station_results)+1}"

        spp = estimate_receiver_spp(obs_parsed, merged_nav)
        station_results[stn_name] = spp
        station_rows.append({
            "Station": stn_name,
            "RINEX Ver": f"{obs_parsed['version']:.2f}",
            "Epochs Found": len(obs_parsed["epochs"]),
            "Epochs Solved": spp["epochs_used"],
            "Est. X (m)": round(float(spp["xyz"][0]), 4),
            "Est. Y (m)": round(float(spp["xyz"][1]), 4),
            "Est. Z (m)": round(float(spp["xyz"][2]), 4),
        })

    if len(station_results) < 2:
        raise ValueError("Please upload at least 2 RINEX Observation files to form baselines for 3D network adjustment.")

    # Form independent + redundant baseline vectors across all station pairs
    stn_names = list(station_results.keys())
    baseline_rows = []

    for stn_from, stn_to in combinations(stn_names, 2):
        res_from = station_results[stn_from]
        res_to = station_results[stn_to]

        # Vector convention: dX = X_to - X_from
        dvec = res_to["xyz"] - res_from["xyz"]
        # Baseline covariance = C_from + C_to (scaled for relative differential precision)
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

    df_baselines = pd.DataFrame(baseline_rows)
    df_stations_summary = pd.DataFrame(station_rows)
    return df_baselines, df_stations_summary