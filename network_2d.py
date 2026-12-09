"""Independent planar Bowditch traverse engine. Angles clockwise from backsight (DDD.MMSS format)."""
import math
import re
import pandas as pd


def format_ddd_mmss(deg: float | None, pad_deg: bool = False) -> str:
    """Formats decimal degrees into DDD.MMSS string (e.g. 90.1530 or 090.1530)."""
    if deg is None or not math.isfinite(float(deg)):
        return "N/A"
    deg = float(deg) % 360.0
    total_sec = round(deg * 3600.0, 2)
    if total_sec >= 360.0 * 3600.0:
        total_sec = 0.0
    d = int(total_sec // 3600)
    rem = total_sec - d * 3600
    m = int(rem // 60)
    s = rem - m * 60
    if round(s, 2) >= 60.0:
        s = 0.0
        m += 1
    if m >= 60:
        m = 0
        d = (d + 1) % 360

    sec_whole = int(round(s))
    sec_frac = round((s - sec_whole) * 100)
    if sec_whole >= 60:
        sec_whole = 0
        m += 1
        if m >= 60:
            m = 0
            d = (d + 1) % 360

    d_str = f"{d:03d}" if pad_deg else f"{d}"
    if abs(s - sec_whole) > 1e-4 and sec_frac > 0:
        return f"{d_str}.{m:02d}{sec_whole:02d}{sec_frac:02d}".rstrip("0")
    return f"{d_str}.{m:02d}{sec_whole:02d}"


def angle(value) -> float:
    """
    Parses an angle or bearing into Decimal Degrees.
    Primary format: DDD.MMSS (e.g., 90.1530 = 90° 15' 30", 125.45125 = 125° 45' 12.5").
    Also accepts legacy D:M:S / D°M'S" strings.
    """
    s = str(value).strip()
    if not s:
        raise ValueError("Empty angle/bearing value.")

    # Check explicit DMS delimiters (: ° ' ")
    if re.search(r'[:°º\'"′″]', s):
        parts = re.split(r'[\s:°º\'"′″]+', s.strip(' \t°º\'"′″'))
        if len(parts) != 3:
            raise ValueError(f"Invalid angle: {s}; use DDD.MMSS (e.g. 90.1530).")
        d, m, sec = map(float, parts)
        if d < 0 or d != int(d) or not 0 <= m < 60 or m != int(m) or not 0 <= sec < 60:
            raise ValueError(f"Invalid DMS values in: {s}")
        a = d + m / 60.0 + sec / 3600.0
    else:
        # Parse packed DDD.MMSS format
        if not re.match(r'^\d+(\.\d+)?$', s):
            raise ValueError(f"Invalid angle '{s}'; use DDD.MMSS format (e.g. 90.1530).")
        if "." in s:
            deg_str, frac_str = s.split(".", 1)
            d = int(deg_str)
            # Pad fractional part to at least 4 digits (MMSS)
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


def adjust_traverse(df, start, end=None, mode='bearing', initial_bearing=None, closing_angle=None, final_bearing=None):
    """
    start/end are (E, N). In angle mode first row angle is blank; subsequent
    rows contain clockwise angles (DDD.MMSS) from backsight to foresight.
    """
    if mode not in ('bearing', 'angle'):
        raise ValueError('Unknown observation mode.')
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
            deg_val = angle(r[field])
            values.append(deg_val)
            obs_strs.append(format_ddd_mmss(deg_val))

    if closed != (names[0] == names[-1]) or len(set(names[:-1])) != len(names) - 1 or (not closed and names[-1] in names[:-1]):
        raise ValueError('Use a simple sequential loop or link with distinct intermediate stations.')

    angular_error = None
    angular_correction = 0.0
    if mode == 'bearing':
        bearings = values[:]
    else:
        first = angle(initial_bearing)

        def propagate(c):
            bs = [first]
            for v in values[1:]:
                bs.append((bs[-1] + 180 + v + c) % 360)
            return bs

        bearings = propagate(0)
        if closing_angle is not None:
            target = first if closed else angle(final_bearing)
            terminal = (bearings[-1] + 180 + angle(closing_angle)) % 360
            angular_error = (terminal - target + 180) % 360 - 180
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
            'Bearing Used (DDD.MMSS)': format_ddd_mmss(bearings[i]),
            'Distance (m)': d,
            'dE (m)': de[i],
            'dN (m)': dn[i],
            'cE (m)': ce,
            'cN (m)': cn,
            'Adj dE (m)': ae,
            'Adj dN (m)': an,
            'Adj Bearing (DDD.MMSS)': format_ddd_mmss(adj_brg_deg),
            'Adj Distance (m)': math.hypot(ae, an),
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
        closing_angle=format_ddd_mmss(angle(closing_angle)) if closing_angle is not None else None,
        final_bearing=format_ddd_mmss(angle(final_bearing)) if final_bearing is not None else None,
        initial_bearing=format_ddd_mmss(angle(initial_bearing)) if initial_bearing is not None else None,
        remaining=math.hypot(e - end[0], n - end[1]),
        closed=closed,
        mode=mode,
        num_stations=len(set(names)),
        num_legs=len(lengths),
    )
