"""Independent planar Bowditch traverse engine. Angles clockwise or counter-clockwise from backsight (DDD.MMSS format)."""
import math
import re
import pandas as pd


def format_ddd_mmss(deg: float | None, pad_deg: bool = False, decimals: int = 4) -> str:
    """Formats decimal degrees into DDD.MMSS string.
    When decimals=4, rounds to nearest whole second (e.g. 248.5020).
    """
    if deg is None or not math.isfinite(float(deg)):
        return "N/A"
    if decimals == 4:
        total_sec = round((float(deg) % 360.0) * 3600) % (360 * 3600)
        d, rem = divmod(total_sec, 3600)
        m, sec = divmod(rem, 60)
        d_str = f"{d:03d}" if pad_deg else str(d)
        return f"{d_str}.{m:02d}{sec:02d}"
    ticks = round((float(deg) % 360.0) * 360000) % (360 * 360000)
    d, rem = divmod(ticks, 360000)
    m, rem = divmod(rem, 6000)
    sec, hundredths = divmod(rem, 100)
    d_str = f"{d:03d}" if pad_deg else str(d)
    extra = f"{hundredths:02d}".rstrip("0") if hundredths else ""
    return f"{d_str}.{m:02d}{sec:02d}{extra}"

def angle(value, angle_format="DDD.MMSS") -> float:
    """
    Parses an angle or bearing into Decimal Degrees.
    Primary format: DDD.MMSS (e.g., 90.1530 = 90° 15' 30", 125.45125 = 125° 45' 12.5").
    Also accepts legacy D:M:S / D°M'S" strings.
    """
    if angle_format == "Decimal degrees":
        try: result = float(value)
        except (ValueError, TypeError): raise ValueError(f"Invalid decimal degree angle: {value}") from None
        if not math.isfinite(result) or not 0 <= result < 360:
            raise ValueError("Decimal degree angles must be in [0, 360).")
        return result
    s = str(value).strip()
    if not s:
        raise ValueError("Empty angle/bearing value.")

    if re.search(r'[:°º\'"′″]', s):
        parts = re.split(r'[\s:°º\'"′″]+', s.strip(' \t°º\'"′″'))
        if len(parts) != 3:
            raise ValueError(f"Invalid angle: {s}; use DDD.MMSS (e.g. 90.1530).")
        d, m, sec = map(float, parts)
        if d < 0 or d != int(d) or not 0 <= m < 60 or m != int(m) or not 0 <= sec < 60:
            raise ValueError(f"Invalid DMS values in: {s}")
        a = d + m / 60.0 + sec / 3600.0
    else:
        if not re.match(r'^\d+(\.\d+)?$', s):
            raise ValueError(f"Invalid angle '{s}'; use DDD.MMSS format (e.g. 90.1530).")
        if "." in s:
            deg_str, frac_str = s.split(".", 1)
            d = int(deg_str)
            frac_padded = frac_str.ljust(4, "0")
            m = int(frac_padded[0:2])
            sec_str = frac_padded[2:4] + ("." + frac_padded[4:] if len(frac_padded) > 4 else "")
            sec = float(sec_str)
        else:
            d = int(s)
            m = 0
            sec = 0.0

        if not (0 <= m < 60) or not (0 <= sec < 60):
            raise ValueError(f"Invalid minutes/seconds in DDD.MMSS '{s}' (MM and SS must be < 60).")
        a = d + m / 60.0 + sec / 3600.0

    if not math.isfinite(a) or not 0 <= a < 360:
        raise ValueError("Angles/bearings must be in [0, 360) degrees (0.0000 to 359.5959).")
    return a


def adjust_traverse(df, start, end=None, mode='bearing', initial_bearing=None,
                    closing_angle=None, final_bearing=None, angle_format='DDD.MMSS',
                    angle_direction='clockwise'):
    """
    start/end are (E, N). In angle mode first row angle is blank; subsequent
    rows contain angles (DDD.MMSS) from backsight to foresight.
    angle_direction: 'clockwise' (right) or 'counter-clockwise' (left).
    """
    if mode not in ('bearing', 'angle'):
        raise ValueError('Unknown observation mode.')
    if angle_direction not in ('clockwise', 'counter-clockwise'):
        raise ValueError('Unknown angle direction.')
    closed = end is None
    end = start if closed else end
    start, end = tuple(map(float, start)), tuple(map(float, end))
    if not all(map(math.isfinite, start + end)):
        raise ValueError('Control coordinates must be finite.')

    field = 'Bearing' if mode == 'bearing' else 'Angle'
    cols = ['From', 'To', field, 'Distance']
    if not set(cols).issubset(df.columns):
        raise ValueError('Required columns: ' + ', '.join(cols))

    rows = df[cols].dropna(how='all').to_dict('records')
    if len(rows) < (3 if closed else 2):
        raise ValueError('Insufficient traverse legs.')

    names = []
    lengths = []
    values = []
    obs_strs = []

    for i, r in enumerate(rows):
        a, b = [str(r[k]).strip() if pd.notna(r[k]) else '' for k in ('From', 'To')]
        if not a or not b or a == b or (i and a != names[-1]):
            raise ValueError(f'Row {i+1}: invalid or disconnected station sequence.')
        if not i:
            names.append(a)
        names.append(b)
        d = float(r['Distance'])
        if not math.isfinite(d) or d <= 0:
            raise ValueError(f'Row {i+1}: distance must be positive and finite.')
        lengths.append(d)
        if mode == 'angle' and i == 0:
            if pd.notna(r[field]) and str(r[field]).strip():
                raise ValueError('First Angle must be blank; use the initial bearing control.')
            values.append(None)
            obs_strs.append("")
        else:
            deg_val = angle(r[field], angle_format)
            values.append(deg_val)
            obs_strs.append(format_ddd_mmss(deg_val))

    if closed != (names[0] == names[-1]) or len(set(names[:-1])) != len(names) - 1 or (not closed and names[-1] in names[:-1]):
        raise ValueError('Use a simple sequential loop or link with distinct intermediate stations.')

    angular_error = None
    angular_correction = 0.0
    sign = 1.0 if angle_direction == 'clockwise' else -1.0

    if mode == 'bearing':
        bearings = values[:]
    else:
        first = angle(initial_bearing, angle_format)

        def propagate(c):
            bs = [first]
            for v in values[1:]:
                bs.append((bs[-1] + 180 + sign * (v + c)) % 360)
            return bs

        bearings = propagate(0)
        if closing_angle is not None:
            target = first if closed else angle(final_bearing, angle_format)
            raw_err = ((bearings[-1] + 180 + sign * angle(closing_angle, angle_format) - target + 180) % 360) - 180
            angular_error = sign * raw_err
            angular_correction = -angular_error / len(rows)
            bearings = propagate(angular_correction)

    de = [d * math.sin(math.radians(b)) for d, b in zip(lengths, bearings)]
    dn = [d * math.cos(math.radians(b)) for d, b in zip(lengths, bearings)]
    total = math.fsum(lengths)
    fe = math.fsum(de) - (end[0] - start[0])
    fn = math.fsum(dn) - (end[1] - start[1])
    f = math.hypot(fe, fn)

    e, n = start
    ue, un = start
    stations = [dict(Station=names[0], Easting=e, Northing=n, Status='Fixed (Start Point)')]
    raw = [(e, n)]
    legs = []

    for i, d in enumerate(lengths):
        ce, cn = -fe * d / total, -fn * d / total
        ae, an = de[i] + ce, dn[i] + cn
        e += ae
        n += an
        ue += de[i]
        un += dn[i]
        raw.append((ue, un))
        adj_brg_deg = math.degrees(math.atan2(ae, an)) % 360 if math.hypot(ae, an) > 1e-12 else None

        legs.append({
            'From': names[i],
            'To': names[i + 1],
            f'{field} Obs (DDD.MMSS)': obs_strs[i],
            'Distance (m)': round(d, 3),
            'Depart (m)': round(de[i], 3),
            'Latitude (m)': round(dn[i], 3),
            'Correction Dep. (m)': ce,
            'Correction Lat. (m)': cn,
            'Adj Depart (m)': ae,
            'Adj Latitude (m)': an,
            'Adj Bearing (DDD.MMSS)': format_ddd_mmss(adj_brg_deg),
            'Adj Distance (m)': round(math.hypot(ae, an), 3),
        })
        stations.append(dict(
            Station=names[i + 1],
            Easting=e,
            Northing=n,
            Status='Fixed (End Point)' if i == len(lengths) - 1 else 'Adjusted (Observed Point)'
        ))

    return dict(
        stations=pd.DataFrame(stations),
        legs=pd.DataFrame(legs),
        raw=raw,
        total=total,
        fe=fe,
        fn=fn,
        misclosure=f,
        precision=total / f if f > 1e-10 else math.inf,
        angular_error=angular_error,
        angular_correction=angular_correction,
        closing_angle=format_ddd_mmss(angle(closing_angle, angle_format)) if closing_angle is not None else None,
        final_bearing=format_ddd_mmss(angle(final_bearing, angle_format)) if final_bearing is not None else None,
        initial_bearing=format_ddd_mmss(angle(initial_bearing, angle_format)) if initial_bearing is not None else None,
        remaining=math.hypot(e - end[0], n - end[1]),
        closed=closed,
        mode=mode,
        angle_direction=angle_direction,
        num_stations=len(set(names)),
        num_legs=len(lengths),
    )


def fieldbook_columns(mode):
    return ["AT", "FROM", "TO", "Angle", "Distance"] if mode == "angle" else ["FROM", "TO", "Bearing", "Distance"]


def normalize_fieldbook(df, mode):
    """Case-insensitive headers; retain station names as text, never infer missing angles."""
    df = df.copy().replace(r"^\s*$", None, regex=True).dropna(how="all")
    aliases = {"at": "AT", "from": "FROM", "to": "TO", "angle": "Angle", "bearing": "Bearing", "distance": "Distance",
               "distancem": "Distance", "dist": "Distance"}
    keys = [aliases.get(re.sub(r"[^a-z0-9]", "", str(c).lower()), str(c)) for c in df.columns]
    df.columns = keys
    required = fieldbook_columns(mode)
    if any(list(df.columns).count(c) != 1 for c in required):
        raise ValueError("Required unique columns: " + ", ".join(required))
    result = df[required].reset_index(drop=True)
    for c in ["AT", "FROM", "TO"]:
        if c in result:
            result[c] = result[c].map(lambda x: "" if pd.isna(x) else str(x).strip())
    return result


def solve_fieldbook(df, start, end, start_name, end_name, mode, angle_format,
                    orientation=None, apply_angular=False, outgoing=None,
                    angle_direction='clockwise'):
    """Field-book angles: AT occupied, FROM backsight, TO foresight.
    Closed: orientation is independently known first-leg bearing. Angle at
    start closes the loop. Link: orientation is start-to-backsight bearing;
    a distance-blank final row records the terminal angle to known foresight.
    angle_direction: 'clockwise' (right) or 'counter-clockwise' (left).
    """
    if angle_direction not in ('clockwise', 'counter-clockwise'):
        raise ValueError('Unknown angle direction.')
    raw = normalize_fieldbook(df, mode)
    closed = end is None
    if not start_name.strip() or (not closed and (not end_name.strip() or start_name == end_name)):
        raise ValueError("Provide distinct known start and end station names for a link.")
    target = start_name if closed else end_name

    def check_end(legs):
        if not len(legs) or legs.iloc[0]["From"] != start_name or legs.iloc[-1]["To"] != target:
            raise ValueError(f"Traverse must start at {start_name} and end at {target}.")

    if mode == "bearing":
        legs = raw.rename(columns={"FROM": "From", "TO": "To"})
        check_end(legs)
        r = adjust_traverse(legs, start, end, "bearing", angle_format=angle_format, angle_direction=angle_direction)
    else:
        terminal = None
        rows = raw.copy()
        if not closed and len(rows) and pd.isna(rows.iloc[-1]["Distance"]):
            terminal = rows.iloc[-1]
            rows = rows.iloc[:-1].reset_index(drop=True)
        if len(rows) < (3 if closed else 2):
            raise ValueError("Insufficient traverse legs.")
        for i, row in rows.iterrows():
            a, b, c = row["AT"], row["FROM"], row["TO"]
            if not all((a, b, c)) or len({a, b, c}) != 3:
                raise ValueError(f"Row {i+1}: AT, FROM and TO must be three distinct station names.")
            if i and (a != rows.iloc[i-1]["TO"] or b != rows.iloc[i-1]["AT"]):
                raise ValueError(f"Row {i+1}: AT must equal previous TO, FROM must equal previous AT.")
        if closed and rows.iloc[0]["FROM"] != rows.iloc[-1]["AT"]:
            raise ValueError("First FROM must be the final occupied station for a closed loop.")
        if terminal is not None:
            if terminal["AT"] != rows.iloc[-1]["TO"] or terminal["FROM"] != rows.iloc[-1]["AT"] or not terminal["TO"] or len({terminal["AT"], terminal["FROM"], terminal["TO"]}) != 3:
                raise ValueError("Terminal angle must use end station AT, previous AT as FROM and known foresight TO.")

        sign = 1.0 if angle_direction == 'clockwise' else -1.0
        values = [angle(v, angle_format) for v in rows["Angle"]]
        ori = angle(orientation, angle_format)
        initial = ori if closed else (ori + sign * values[0]) % 360

        def propagate(correction):
            current = ori if closed else (ori + sign * (values[0] + correction)) % 360
            bearings = [current]
            for v in values[1:]:
                current = (current + 180 + sign * (v + correction)) % 360
                bearings.append(current)
            return bearings

        bearings = propagate(0)
        error, correction, closing, final = None, 0., None, None
        if apply_angular:
            if closed:
                closing, final = values[0], ori
                n = len(rows)
            else:
                if terminal is None:
                    raise ValueError("Angular closure for a link requires a terminal angle row with blank distance.")
                closing, final = angle(terminal["Angle"], angle_format), angle(outgoing, angle_format)
                n = len(rows) + 1
            raw_err = ((bearings[-1] + 180 + sign * closing - final + 180) % 360) - 180
            error = sign * raw_err
            correction = -error / n
            bearings = propagate(correction)
        elif terminal is not None:
            closing = angle(terminal["Angle"], angle_format)

        legs = pd.DataFrame({"From": rows["AT"], "To": rows["TO"], "Bearing": bearings, "Distance": rows["Distance"]})
        check_end(legs)
        r = adjust_traverse(legs, start, end, "bearing", angle_format="Decimal degrees", angle_direction=angle_direction)
        r["mode"] = "angle"
        r["legs"].rename(columns={"Bearing Obs (DDD.MMSS)": "Angle Obs (DDD.MMSS)"}, inplace=True)
        r["legs"]["Angle Obs (DDD.MMSS)"] = [format_ddd_mmss(v) for v in values]
        r.update(angular_error=error, angular_correction=correction,
                 initial_bearing=format_ddd_mmss(initial),
                 closing_angle=format_ddd_mmss(closing) if closing is not None else None,
                 final_bearing=format_ddd_mmss(final) if final is not None and not closed else None)
    if angle_format == "Decimal degrees":
        # Preserve the input notation and expose adjusted decimal bearings from
        # full-precision coordinate increments rather than rounded DMS strings.
        r["legs"]["Adj Bearing (decimal degrees)"] = [
            math.degrees(math.atan2(e, n)) % 360 if math.hypot(e, n) > 1e-12 else math.nan
            for e, n in zip(r["legs"]["Adj Depart (m)"], r["legs"]["Adj Latitude (m)"])]
    r.update(input_fieldbook=raw, input_angle_format=angle_format,
             known_start=start_name, known_end=target, orientation_input=orientation,
             angle_direction=angle_direction)
    return r
