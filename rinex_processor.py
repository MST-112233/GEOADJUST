"""RTKLIB relative static carrier-phase adapter; never falls back to SPP."""
from pathlib import Path
import gzip, io, os, shutil, subprocess, tempfile, re
from datetime import datetime, timedelta
import numpy as np
import pandas as pd
from network_3d import COLS, covariance
from gnss_sessions import to_llh

MAX_BYTES = 150 * 1024 * 1024


def file_bytes(upload):
    raw = upload.getvalue()
    if len(raw) > MAX_BYTES:
        raise ValueError("File exceeds 150 MiB")
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
            raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Decompressed file exceeds 150 MiB")
    return raw


def _epoch(fields, two_digit=False):
    try:
        y, mo, d, h, mi = map(int, fields[:5])
        sec = float(fields[5])
        if two_digit:
            y += 1900 if y >= 80 else 2000
        return pd.Timestamp(datetime(y, mo, d, h, mi) + timedelta(seconds=sec))
    except (ValueError, TypeError, IndexError, OverflowError):
        return None


def _body_times(raw, version):
    first = last = None
    body = False
    for line in io.BytesIO(raw):
        if not body:
            if line[60:].strip() == b"END OF HEADER":
                body = True
            continue
        if version >= 3:
            if not line.startswith(b">"):
                continue
            fields = line[1:].split()
            if len(fields) < 8 or fields[6] not in (b"0", b"1"):
                continue
        else:
            if len(line) < 32 or line[:1] != b" " or line[28:29] not in (b"0", b"1"):
                continue
            fields = line[:26].split()
            if len(fields) != 6:
                continue
        t = _epoch(fields, version < 3)
        if t is not None:
            if first is None:
                first = t
            last = t
    return first, last


def inspect_rinex(raw, name, expected):
    lines = raw[:1024 * 1024].decode("ascii", errors="replace").splitlines()
    if not lines or "RINEX VERSION / TYPE" not in lines[0]:
        raise ValueError(f"{name}: invalid RINEX header")
    try:
        version = float(lines[0][:9])
        typ = lines[0][20:21]
    except Exception as e:
        raise ValueError(f"{name}: invalid version") from e
    if not 2 <= version < 4 or (typ != "O" if expected == "obs" else typ not in "NGHJLPC"):
        raise ValueError(f"{name}: expected RINEX 2/3 {expected}")
    result = {
        "Filename": name,
        "Version": version,
        "Station": Path(name).stem[:4].upper(),
        "X": np.nan,
        "Y": np.nan,
        "Z": np.nan,
        "East": 0.0,
        "North": 0.0,
        "Up": np.nan,
        "Antenna": "",
        "Antenna serial": "",
        "Receiver": "",
        "Start": "",
        "_start": None,
        "_end": None,
        "_system": "GPS",
    }
    for line in lines[1:]:
        label = line[60:].strip()
        if label == "END OF HEADER":
            if expected == "obs":
                first, last = _body_times(raw, version)
                result["_start"] = first if first is not None else result["_start"]
                result["_end"] = last if last is not None else result["_end"]
                result["Start"] = str(result["_start"]) if result["_start"] is not None else "Unknown"
            return result
        if label == "MARKER NAME" and line[:60].strip():
            result["Station"] = line[:60].strip()
        if label == "APPROX POSITION XYZ":
            result.update(zip(["X", "Y", "Z"], map(float, line[:60].split()[:3])))
        if label == "ANTENNA: DELTA H/E/N":
            result.update(zip(["Up", "East", "North"], map(float, line[:60].split()[:3])))
        if label == "ANT # / TYPE":
            result["Antenna"] = line[20:40].strip()
            result["Antenna serial"] = line[:20].strip()
        if label == "REC # / TYPE / VERS":
            result["Receiver"] = line[20:40].strip()
        if label == "TIME OF FIRST OBS":
            result["_start"] = _epoch(line[:43].split())
            result["_system"] = line[48:51].strip() or "GPS"
        if label == "TIME OF LAST OBS":
            result["_end"] = _epoch(line[:43].split())
    raise ValueError(f"{name}: missing END OF HEADER; decompress Hatanaka files separately")


def executable():
    return shutil.which(os.getenv("RTKLIB_BIN", "rnx2rtkp"))


def parse_static_solution(text, base_xyz, min_ratio=3.0, allow_float=False, min_sat=5, max_std=1000.0):
    """Pick the final acceptable epoch of an RTKLIB static solution (out-solstatic=all).

    The solution of a static session converges with time, so the LAST epoch that
    is fixed (ratio >= min_ratio) with enough satellites is used. Judging only the
    very last epoch would reject a good session because of one weak epoch.
    RTKLIB XYZ .pos format, GPST date + time. Cross terms are signed sqrt.
    """
    header = next((l for l in text.splitlines() if l.startswith("%") and "x-ecef" in l.lower()), None)
    if not header or "sdxy" not in header.lower() or "sdyz" not in header.lower() or "sdzx" not in header.lower():
        raise ValueError("Unexpected RTKLIB XYZ covariance output")
    fixed = []
    floats = []
    n = 0
    n_fix = 0
    n_flt = 0
    best_ratio = 0.0
    max_ns = 0
    for line in text.splitlines():
        if not line.strip() or line.startswith("%"):
            continue
        p = line.split()
        if len(p) != 15 or not re.match(r"\d{4}/\d{2}/\d{2}$", p[0]):
            raise ValueError("Unexpected static solution record")
        x, y, z, q, ns, sx, sy, sz, sxy, syz, szx, age, ratio = map(float, p[2:])
        if not np.isfinite([x, y, z, q, ns, sx, sy, sz, sxy, syz, szx, age, ratio]).all() or q not in (1, 2):
            continue
        n += 1
        max_ns = max(max_ns, int(ns))
        if q == 1:
            n_fix += 1
            best_ratio = max(best_ratio, ratio)
        else:
            n_flt += 1
        if ns < min_sat or min(sx, sy, sz) <= 0 or max(sx, sy, sz) > max_std:
            continue
        if q == 1 and ratio < min_ratio:
            continue
        v = np.array([x, y, z]) - base_xyz
        signed = lambda a: a * abs(a)
        row = dict(zip(COLS[2:], [*v, sx * sx, signed(sxy), signed(szx), sy * sy, signed(syz), sz * sz]))
        try:
            covariance(row)
        except (ValueError, np.linalg.LinAlgError):
            continue
        cand = (
            row,
            {
                "Quality": "Fixed" if q == 1 else "Float",
                "Satellites": int(ns),
                "Ratio": ratio,
                "Age (s)": age,
                "Max XYZ SD (m)": max(sx, sy, sz),
                "Epoch GPST": " ".join(p[:2]),
            },
        )
        (fixed if q == 1 else floats).append(cand)
    if fixed:
        return fixed[-1]
    if floats and allow_float:
        return floats[-1]
    why = (
        f"{n} epochs: {n_fix} fixed (best ratio {best_ratio:.1f}, minimum {min_ratio:g}), "
        f"{n_flt} float, up to {max_ns} satellites (minimum {min_sat})"
        if n
        else "no usable solution epoch (check overlap, NAV file and satellite count)"
    )
    raise ValueError(
        "Ambiguities not fixed: "
        + why
        + ("" if allow_float or not floats else "; a float solution exists, tick 'Allow float solutions' to accept it")
    )


H95 = float(np.sqrt(5.991464547107979))  # 2-D 95 % factor
V95 = 1.959964                           # 1-D 95 % factor
DEFAULT_CRITERIA = {
    "h_flag": (0.05, 1.0),
    "h_fail": (0.10, 1.0),
    "v_flag": (0.10, 1.0),
    "v_fail": (0.20, 1.0),
}


def strategies(length_km, nfreq, ratio=3.0):
    """Ordered RTKLIB option sets, chosen from the baseline length.

    Long baselines (> 100 km) enable solid Earth tides, satellite/receiver PCV,
    phase windup, eclipsing satellite exclusion, troposphere gradients, and
    fix-and-hold fallbacks to resolve integer ambiguities consistently like TBC.
    """
    L = float(length_km) if np.isfinite(length_km) else 0.0
    std = {"pos1-ionoopt": "brdc", "pos1-tropopt": "saas"}
    trop = {"pos1-ionoopt": "brdc", "pos1-tropopt": "est-ztd"}
    hold = {**trop, "pos2-armode": "fix-and-hold"}
    free = {"pos1-ionoopt": "dual-freq", "pos1-tropopt": "est-ztd"}
    free_grad = {
        "pos1-ionoopt": "dual-freq",
        "pos1-tropopt": "est-ztdgrad",
        "pos2-armode": "fix-and-hold",
    }
    stec = {"pos1-ionoopt": "est-stec", "pos1-tropopt": "est-ztd"}
    stec_hold = {
        "pos1-ionoopt": "est-stec",
        "pos1-tropopt": "est-ztdgrad",
        "pos2-armode": "fix-and-hold",
    }
    long_phys = {
        "pos1-tidecorr": "solid",
        "pos1-posopt1": "on",   # satellite antenna PCV
        "pos1-posopt2": "on",   # receiver antenna PCV
        "pos1-posopt3": "on",   # phase windup
        "pos1-posopt4": "on",   # reject eclipsing satellites
    }
    relaxed = {"pos2-arthres": max(1.5, min(float(ratio), 2.0))}

    if nfreq < 2:
        return [
            ("Standard", std),
            ("Troposphere estimated", trop),
            ("Fix-and-hold", hold),
        ]
    if L <= 15:
        return [
            ("Standard", std),
            ("Troposphere estimated", trop),
            ("Fix-and-hold", hold),
            ("Ionosphere-free", free),
        ]
    if L <= 100:
        return [
            ("Ionosphere + troposphere estimated", {**stec, **long_phys}),
            ("Ionosphere-free", {**free, **long_phys}),
            ("Ionosphere-free (fix-and-hold)", {**free_grad, **long_phys}),
            ("Standard", std),
        ]
    # Long baselines (> 100 km, e.g., SAND - SIK1 / SAND - UPMS)
    return [
        ("Ionosphere-free + ZTD", {**free, **long_phys}),
        ("Ionosphere-free + ZTDgrad (fix-and-hold)", {**free_grad, **long_phys}),
        ("STEC + ZTDgrad (fix-and-hold)", {**stec_hold, **long_phys}),
        ("Ionosphere-free + ZTDgrad (relaxed AR)", {**free_grad, **long_phys, **relaxed}),
    ]


def precision_check(base_xyz, row, crit):
    """Trimble-style acceptance: horizontal / vertical precision (95 %) against
    'constant + ppm of baseline length' Flag and Fail limits.
    Returns (status, note, H95, V95, length)."""
    vec = np.array([row["dX"], row["dY"], row["dZ"]], float)
    length = float(np.linalg.norm(vec))
    lat, lon, _ = to_llh(np.asarray(base_xyz, float))
    p, l = np.radians([lat, lon])
    R = np.array([
        [-np.sin(l), np.cos(l), 0],
        [-np.sin(p) * np.cos(l), -np.sin(p) * np.sin(l), np.cos(p)],
        [np.cos(p) * np.cos(l), np.cos(p) * np.sin(l), np.sin(p)],
    ])
    C = R @ covariance(row) @ R.T
    h = H95 * np.sqrt(max(0, np.linalg.eigvalsh(C[:2, :2])[-1]))
    v = V95 * np.sqrt(max(0, C[2, 2]))
    limit = lambda k: crit[k][0] + crit[k][1] * 1e-6 * length
    notes = []
    status = "Pass"
    for name, val, kf, kl in [("horizontal", h, "h_flag", "h_fail"), ("vertical", v, "v_flag", "v_fail")]:
        if val > limit(kl):
            status = "Fail"
            notes.append(f"{name} precision {val:.3f} m exceeds fail limit {limit(kl):.3f} m")
        elif val > limit(kf):
            if status != "Fail":
                status = "Flag"
            notes.append(f"{name} precision {val:.3f} m exceeds flag limit {limit(kf):.3f} m")
    return status, "; ".join(notes), h, v, length


def auto_interval(overlap_min):
    """Automatic processing interval (s) from the common observation span."""
    try:
        m = float(overlap_min)
    except (TypeError, ValueError):
        return 30
    if not np.isfinite(m):
        return 30
    return 5 if m <= 30 else 15 if m <= 120 else 30 if m <= 720 else 60


def phase_rms(path):
    """RMS of carrier-phase residuals (m) from the RTKLIB solution-status file,
    excluding invalid/outlier spikes > 1.0 m so long-baseline RMS is representative.
    """
    try:
        acc = 0.0
        n = 0
        for line in Path(path).read_text(errors="replace").splitlines():
            if not line.startswith("$SAT"):
                continue
            p = line.split(",")
            if len(p) < 10 or int(float(p[9])) != 1:
                continue
            r = float(p[8])
            if np.isfinite(r) and 0.0 < abs(r) <= 1.0:
                acc += r * r
                n += 1
        return float(np.sqrt(acc / n)) if n else np.nan
    except (OSError, ValueError, IndexError):
        return np.nan


def _text(v):
    return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v or "")


def _join_reasons(why):
    """Merge identical failure texts: 'A, B: message | C: message'."""
    groups = {}
    for name, msg in why:
        groups.setdefault(msg, []).append(name)
    return " | ".join(f"{', '.join(names)}: {msg}" for msg, names in groups.items())


def _run_one(idx, pair, stations, obs, nav, root, exe, settings, atx, aliases):
    """Process one baseline. Never raises: every outcome is a QC row.

    Strategy ladder: the options best suited to the baseline length are tried
    first; if the ambiguities are not fixed (or the Trimble-style precision
    criteria fail) the next option set is tried. The first fixed + accepted
    solution wins; otherwise the best attempt is reported with every reason."""
    tag = f"baseline_{idx + 1:03d}"
    logs = {}
    row = None
    if isinstance(pair, dict):
        a, b = pair["a"], pair["b"]
        sid = pair["session"]
        overlap = pair.get("overlap")
        if a is None or b is None:
            return {
                "ID": tag,
                "From": pair["From"],
                "To": pair["To"],
                "Session": sid,
                "Result": "Not processed",
                "Reason": pair.get("reason", "No usable observation pair"),
                "Base occupation": np.nan,
                "Rover occupation": np.nan,
                "Input overlap (min)": np.nan,
            }, None, logs
    else:
        a, b = pair
        sid = stations.iloc[a].get("Session", "")
        overlap = np.nan
    base = stations.iloc[a]
    rover = stations.iloc[b]
    summary = {
        "ID": tag,
        "From": base["Station"],
        "To": rover["Station"],
        "Base observation": base["Filename"],
        "Rover observation": rover["Filename"],
        "Session": sid,
        "Base occupation": a + 1,
        "Rover occupation": b + 1,
        "Input overlap (min)": overlap,
        "Base antenna": base["Antenna"],
        "Rover antenna": rover["Antenna"],
        "Base calibration": base.get("Calibration", ""),
        "Rover calibration": rover.get("Calibration", ""),
        "Base ARP (m)": base.get("ARP (m)", np.nan),
        "Rover ARP (m)": rover.get("ARP (m)", np.nan),
    }
    crit = settings.get("criteria") or DEFAULT_CRITERIA
    precise = settings.get("precise_paths") or []
    try:
        xyz = base[["X", "Y", "Z"]].to_numpy(float)
        if not np.isfinite(xyz).all() or not 6e6 < np.linalg.norm(xyz) < 7e6:
            raise ValueError("Enter valid base marker ECEF coordinates")
        rxyz = rover[["X", "Y", "Z"]].to_numpy(float)
        length_km = float(np.linalg.norm(rxyz - xyz) / 1000) if np.isfinite(rxyz).all() else np.nan
        summary["Approx. length (km)"] = length_km
        interval = auto_interval(overlap) if not settings.get("interval") else int(settings["interval"])
        summary["Interval (s)"] = interval
        float_only = settings.get("solution_type") == "Float"
        allow_float = bool(settings["float"]) or float_only
        common = {
            "pos1-posmode": "static",
            "pos1-frequency": settings["frequency"],
            "pos1-soltype": 2,
            "pos1-elmask": settings["elevation"],
            "pos1-navsys": settings["navsys"],
            "pos1-sateph": "precise" if precise else "brdc",
            "pos1-posopt2": "on",
            "pos2-armode": "off" if float_only else "continuous",
            "pos2-arthres": settings["ratio"],
            "out-solformat": "xyz",
            "out-timesys": "gpst",
            "out-timeform": "hms",
            "out-solstatic": "all",
            "out-outhead": "on",
            "out-outopt": "on",
            "out-fieldsep": "",
            "ant2-postype": "xyz",
            "ant2-pos1": xyz[0],
            "ant2-pos2": xyz[1],
            "ant2-pos3": xyz[2],
        }
        for j, station in [(1, rover), (2, base)]:
            for axis, col in [("e", "East"), ("n", "North"), ("u", "Up")]:
                val = float(station[col])
                if not np.isfinite(val):
                    raise ValueError("Invalid antenna offset")
                common[f"ant{j}-antdel{axis}"] = val
            common[f"ant{j}-anttype"] = aliases.get(b if j == 1 else a, "GEOUNCAL")
        if atx:
            common["file-rcvantfile"] = str(root / "calibration.atx")
        ladder = (
            strategies(length_km, settings["freq_num"], settings["ratio"])
            if settings.get("auto_strategy", True)
            else strategies(length_km, settings["freq_num"], settings["ratio"])[:1]
        )
        attempts = []
        chosen = None
        why = []
        for k, (name, over) in enumerate(ladder, 1):
            at = f"{tag}_try{k}"
            out = root / (at + ".pos")
            cfg = root / (at + ".conf")
            opts = {**common, **over}
            if float_only:
                opts["pos2-armode"] = "off"
            attempt_ratio = float(opts.get("pos2-arthres", settings["ratio"]))
            cfg.write_text("\n".join(f"{kk} ={v}" for kk, v in opts.items()) + "\n", encoding="ascii")
            logs[at + ".conf"] = cfg.read_text()
            cmd = [
                exe,
                "-k", str(cfg),
                "-p", "3",
                "-f", str(settings["freq_num"]),
                "-m", str(settings["elevation"]),
                "-v", str(attempt_ratio),
                "-c", "-e", "-t",
                "-r", *map(str, xyz),
                "-ti", str(interval),
            ]
            if settings.get("residuals", True):
                cmd += ["-y", "2"]
            cmd += ["-o", str(out), obs[b], obs[a], *nav, *precise]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=root,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=settings.get("timeout", 7200),
                )
            except subprocess.TimeoutExpired as e:
                logs[at + ".log"] = _text(e.stdout) + "\n" + _text(e.stderr)
                why.append((name, f"exceeded the {e.timeout:g} s safety limit (very long vector or file); use a larger interval"))
                continue
            logs[at + ".log"] = proc.stdout + "\n" + proc.stderr
            if out.exists():
                logs[at + ".pos"] = out.read_text(errors="replace")
            if proc.returncode != 0 or not out.exists():
                why.append((name, f"RTKLIB failed (exit {proc.returncode})"))
                continue
            try:
                r, quality = parse_static_solution(
                    logs[at + ".pos"],
                    xyz,
                    attempt_ratio,
                    allow_float,
                    settings["min_sat"],
                    settings.get("max_std", 1000.0),
                )
            except ValueError as e:
                why.append((name, str(e)))
                continue
            status, note, h95, v95, length = precision_check(xyz, r, crit)
            cand = {
                "name": name,
                "row": r,
                "quality": quality,
                "status": status,
                "note": note,
                "stat": root / (at + ".pos.stat"),
            }
            attempts.append(cand)
            if quality["Quality"] == "Fixed" and status != "Fail" or float_only and status != "Fail":
                chosen = cand
                break
            why.append((name, f"{quality['Quality'].lower()} solution" + (f", {note}" if note else "")))
        if chosen is None and attempts:
            usable = [c for c in attempts if c["status"] != "Fail" and (allow_float or c["quality"]["Quality"] == "Fixed")]
            if usable:
                chosen = sorted(usable, key=lambda c: (c["quality"]["Quality"] == "Fixed", c["quality"]["Ratio"]))[-1]
        if chosen is None:
            raise ValueError(_join_reasons(why) if why else "No solution produced")
        row = {"From": base["Station"], "To": rover["Station"], **chosen["row"], "ID": tag, "Session": sid}
        summary.update(
            chosen["quality"],
            Result="Accepted",
            Strategy=chosen["name"],
            Acceptance=chosen["status"],
            **{
                "Acceptance note": chosen["note"],
                "RMS (m)": phase_rms(chosen["stat"]) if settings.get("residuals", True) else np.nan,
            },
        )
        if len(ladder) > 1 and chosen["name"] != ladder[0][0]:
            summary["Acceptance note"] = (
                (chosen["note"] + "; " if chosen["note"] else "")
                + "first strategy did not fix: "
                + _join_reasons(why)[:300]
            )
        for ext in ("conf", "log", "pos"):
            key = f"{tag}_try{[n for n, _ in ladder].index(chosen['name']) + 1}.{ext}"
            if key in logs:
                logs[f"{tag}.{ext}"] = logs.pop(key)
    except Exception as e:
        summary.update(Result="Rejected", Reason=f"{type(e).__name__}: {e}")
        logs.setdefault(tag + ".log", str(e))
    return summary, row, logs


def _decompress(raw):
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
            raw = f.read(MAX_BYTES + 1)
    return raw


def process_pairs(obs_raw, nav_raw, stations, pairs, settings, progress=None, atx=None, aliases=None, partial=None, precise_raw=None):
    """Run all baselines (several rnx2rtkp processes in parallel).

    progress(fraction) is called from the calling thread only.
    partial(qc_rows) is optional and receives the QC rows finished so far.
    precise_raw: optional [(filename, bytes)] SP3 / CLK precise products.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    exe = executable()
    if not exe:
        raise RuntimeError("rnx2rtkp is not installed or not on PATH")
    aliases = aliases or {}
    results = {}
    with tempfile.TemporaryDirectory(prefix="geoadjust_") as tmp:
        root = Path(tmp)
        obs = []
        for i, raw in enumerate(obs_raw):
            p = root / f"obs{i}.obs"
            p.write_bytes(raw)
            obs.append(str(p))
        nav = []
        for i, raw in enumerate(nav_raw):
            p = root / f"nav{i}.nav"
            p.write_bytes(raw)
            nav.append(str(p))
        if atx:
            p = root / "calibration.atx"
            p.write_bytes(atx)
        precise = []
        for i, (name, raw) in enumerate(precise_raw or []):
            low = name.lower().replace(".gz", "")
            ext = ".clk" if ("clk" in low or "cls" in low) else ".sp3"
            p = root / f"precise{i}{ext}"
            p.write_bytes(_decompress(raw))
            precise.append(str(p))
        settings = dict(settings, precise_paths=precise)
        workers = max(1, min(int(settings.get("workers", 3)), len(pairs) or 1, os.cpu_count() or 1))
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_run_one, idx, pair, stations, obs, nav, root, exe, settings, atx, aliases): idx
                for idx, pair in enumerate(pairs)
            }
            for fut in as_completed(futures):
                idx = futures[fut]
                try:
                    results[idx] = fut.result()
                except Exception as e:
                    results[idx] = (
                        {"ID": f"baseline_{idx + 1:03d}", "Result": "Rejected", "Reason": f"{type(e).__name__}: {e}"},
                        None,
                        {},
                    )
                done += 1
                if progress:
                    progress(done / len(pairs))
                if partial:
                    partial([results[k][0] for k in sorted(results)])
    rows = []
    qc = []
    logs = {}
    for idx in sorted(results):
        s, r, l = results[idx]
        qc.append(s)
        if r is not None:
            rows.append(r)
        logs.update(l)
    return pd.DataFrame(rows, columns=COLS + ["ID", "Session"]), pd.DataFrame(qc), logs
