"""GEOADJUST 3D GNSS reports: baseline processing and network adjustment.

PDF design follows the GEOADJUST 1D Levelling Adjustment Report (portrait Letter,
blue title, project box, statistical summary grid, blue-header tables).
CSV and PDF outputs are delivered together as a ZIP bundle.
"""
import csv, io, re, zipfile
from datetime import datetime, timezone
from xml.sax.saxutils import escape
import numpy as np
import pandas as pd
from scipy.stats import chi2
from network_3d import covariance, COLS, relative_precision
from gnss_sessions import to_llh, decimal_to_dms

BLUE = "#1E88E5"
H95 = float(np.sqrt(chi2.ppf(0.95, 2)))   # 2.4477: horizontal (2D) 95 % factor
V95 = 1.959964                             # vertical (1D) 95 % factor
BOX_KEYS = ["Project", "Survey date", "Datum", "Observer"]


# ---------------------------------------------------------------- helpers
def safe_cell(value):
    """Prevent spreadsheet formula injection and strip illegal control characters."""
    if not isinstance(value, str):
        return value
    x = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", value)
    if x.lstrip().startswith(("=", "+", "-", "@")):
        x = "'" + x
    return x


def csv_bytes(df, index=False):
    safe = df.copy()
    for col in safe.select_dtypes(include=["object", "string"]).columns:
        safe[col] = safe[col].map(safe_cell)
    return safe.to_csv(index=index).encode("utf-8-sig")


def metadata_table(meta):
    return pd.DataFrame(list(meta.items()), columns=["Field", "Value"])


def merged_csv(sections):
    """ONE CSV holding every result table: '# Section' line, header row, rows, blank line."""
    buf = io.StringIO()
    w = csv.writer(buf)

    def cell(v):
        if v is None or (not isinstance(v, str) and pd.isna(v)):
            return ""
        if isinstance(v, (float, np.floating)):
            return repr(float(v))
        return safe_cell(v) if isinstance(v, str) else v

    for name, df in sections:
        if df is None:
            continue
        w.writerow([f"# {name}"])
        w.writerow([safe_cell(str(c)) for c in df.columns])
        for r in df.itertuples(index=False, name=None):
            w.writerow([cell(v) for v in r])
        w.writerow([])
    return buf.getvalue().encode("utf-8-sig")


def _dms_columns(df):
    out = df.copy()
    for col, axis in [("Latitude", "lat"), ("Longitude", "lon")]:
        if col in out:
            out[col] = out[col].map(lambda v: decimal_to_dms(v, axis))
    return out


def _enu(lat, lon):
    p, l = np.radians([lat, lon])
    return np.array([
        [-np.sin(l), np.cos(l), 0],
        [-np.sin(p) * np.cos(l), -np.sin(p) * np.sin(l), np.cos(p)],
        [np.cos(p) * np.cos(l), np.cos(p) * np.sin(l), np.sin(p)],
    ])


def vector_summary(baselines, qc, stations):
    """One row per accepted baseline: precision (95 %), RMS and length."""
    from pyproj import Geod
    g = Geod(ellps="WGS84")
    rows = []
    for _, r in baselines.iterrows():
        q = qc[qc["ID"] == r["ID"]].iloc[0]
        a = stations.iloc[int(q["Base occupation"]) - 1][["X", "Y", "Z"]].to_numpy(float)
        v = r[COLS[2:5]].to_numpy(float)
        b = a + v
        lat, lon, h = to_llh(a)
        lat2, lon2, h2 = to_llh(b)
        R = _enu(lat, lon)
        C = R @ covariance(r) @ R.T
        lam = np.linalg.eigvalsh(C[:2, :2])
        az, _, dist = g.inv(lon, lat, lon2, lat2)
        rms = q["RMS (m)"] if "RMS (m)" in q else np.nan
        rows.append({
            "ID": r["ID"],
            "Session": r["Session"],
            "From": r["From"],
            "To": r["To"],
            "Observation": f"{r['From']} --- {r['To']}",
            "Solution type": q["Quality"],
            "Horiz. precision (95%) (m)": H95 * np.sqrt(max(0, lam[-1])),
            "Vert. precision (95%) (m)": V95 * np.sqrt(max(0, C[2, 2])),
            "RMS (m)": rms,
            "Length (m)": float(np.linalg.norm(v)),
            "Ratio": q["Ratio"],
            "Satellites": q["Satellites"],
            "Acceptance": q["Acceptance"] if "Acceptance" in q else "",
            "Strategy": q["Strategy"] if "Strategy" in q else "",
            "H SD (m)": np.sqrt(max(0, C[0, 0] + C[1, 1])),
            "V SD (m)": np.sqrt(max(0, C[2, 2])),
            "Azimuth (deg)": az % 360,
            "Ellipsoid distance (m)": dist,
            "Delta h (m)": h2 - h,
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- PDF
def _fmt(x, col=""):
    if x is None or (not isinstance(x, str) and pd.isna(x)):
        return "N/A"
    if isinstance(x, (bool, np.bool_)):
        return "Yes" if x else "No"
    if isinstance(x, (float, np.floating)):
        c = str(col)
        if "Var_" in c or "Cov_" in c:
            return f"{x:.6e}"
        if "(mm)" in c or "Standardized" in c or "Ratio" in c:
            return f"{x:.3f}"
        if abs(x) >= 1e7:
            return f"{x:.6g}"
        return f"{x:.4f}"
    val = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", str(x))
    return val if len(val) <= 300 else val[:272] + " ... [see CSV / logs]"


_KEYS = {"ID", "Station", "From", "To", "Case", "Observation", "Fixed station(s)"}


def _chunks(df, max_cols=11):
    """Split a wide table into portrait-friendly pieces sharing the leading key columns."""
    cols = list(df.columns)
    if len(cols) <= max_cols:
        return [df]
    k = 0
    while k < len(cols) and cols[k] in _KEYS and k < 2:
        k += 1
    k = max(1, k)
    keys, rest = cols[:k], cols[k:]
    room = max_cols - k
    return [df[keys + rest[i : i + room]] for i in range(0, len(rest), room)]


def report_pdf(title, subtitle, meta, stats, sections, notes=(), stats_title="Summary"):
    """Build a 1D-report-styled portrait Letter PDF."""
    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, LongTable, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    from reportlab.pdfbase.pdfmetrics import stringWidth

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=letter,
        rightMargin=36, leftMargin=36, topMargin=36, bottomMargin=40,
        title=title,
    )
    st = getSampleStyleSheet()
    t_title = ParagraphStyle("T3", parent=st["Heading1"], fontSize=18, textColor=colors.HexColor(BLUE), alignment=1, spaceAfter=4)
    t_sub = ParagraphStyle("S3", parent=st["Normal"], fontSize=9, textColor=colors.HexColor("#555555"), alignment=1, spaceAfter=12)
    lab = ParagraphStyle("L3", parent=st["Normal"], fontSize=8.5, leading=11)
    note = ParagraphStyle("N3", parent=st["Normal"], fontSize=8, leading=10, textColor=colors.HexColor("#555555"), spaceAfter=3)
    story = [Paragraph(escape(title), t_title), Paragraph(escape(subtitle), t_sub), Spacer(1, 6)]
    P = lambda text, style=lab: Paragraph(escape(str(text)), style)
    box = [(k, meta.get(k, "-")) for k in BOX_KEYS]
    rows = [
        [Paragraph(f"<b>{escape(box[i][0])}:</b>", lab), P(box[i][1]),
         Paragraph(f"<b>{escape(box[i+1][0])}:</b>", lab), P(box[i+1][1])]
        for i in range(0, len(box), 2)
    ]
    t = Table(rows, colWidths=[85, 185, 70, 200])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8F9FA")),
        ("BOX", (0, 0), (-1, -1), 1, colors.HexColor("#DCDCDC")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    story += [t, Spacer(1, 10)]
    items = list(stats) + [(k, v) for k, v in meta.items() if k not in BOX_KEYS]
    if items:
        story.append(Paragraph(f"<b>{escape(stats_title)}</b>", st["Heading2"]))
        grid = []
        for i in range(0, len(items), 2):
            a = items[i]
            b = items[i + 1] if i + 1 < len(items) else ("", "")
            grid.append([
                P(str(a[0]) + ":"), P(_fmt(a[1], a[0])),
                P((str(b[0]) + ":") if b[0] else ""), P(_fmt(b[1], b[0]) if b[0] else ""),
            ])
        g = Table(grid, colWidths=[140, 130, 140, 130])
        g.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#DCDCDC")),
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FAFAFA")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("PADDING", (0, 0), (-1, -1), 5),
        ]))
        story += [g, Spacer(1, 10)]

    def add_table(name, df):
        if df is None or df.empty:
            return
        pieces = _chunks(df, max_cols=11)
        for n, piece in enumerate(pieces):
            head = name if len(pieces) == 1 else f"{name} ({n+1}/{len(pieces)})"
            story.append(Paragraph(f"<b>{escape(head)}</b>", st["Heading2"]))
            if len(piece.columns) >= 10:
                size = 5.5
                pad = 2
            elif len(piece.columns) <= 7:
                size = 8
                pad = 4
            else:
                size = 7.5
                pad = 4
            cell = ParagraphStyle("C3", parent=st["Normal"], fontSize=size, leading=size + 1.4, alignment=1)
            hdr = ParagraphStyle("H3", parent=cell, textColor=colors.whitesmoke, fontName="Helvetica-Bold")
            data = [[Paragraph(escape(str(c)), hdr) for c in piece.columns]]
            data += [
                [Paragraph(escape(_fmt(v, c)), cell) for c, v in zip(piece.columns, r)]
                for r in piece.itertuples(index=False, name=None)
            ]
            w = []
            for c in piece.columns:
                samples = [_fmt(x, c) for x in piece[c].head(80)]
                longest = max(
                    [stringWidth(word, "Helvetica-Bold", size) for word in str(c).split()]
                    + [min(stringWidth(x, "Helvetica", size), 170) for x in samples]
                )
                w.append(max(24, longest + 6))
            w = [doc.width * x / sum(w) for x in w]
            tb = LongTable(data, repeatRows=1, colWidths=w)
            tb.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(BLUE)),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), pad),
                ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
                ("LEFTPADDING", (0, 0), (-1, -1), pad),
                ("RIGHTPADDING", (0, 0), (-1, -1), pad),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#DCDCDC")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9F9F9")]),
            ]))
            story.extend([tb, Spacer(1, 10)])

    for name, df in sections:
        add_table(name, df)
    for n in notes:
        story.append(Paragraph(escape(n), note))

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#777777"))
        canvas.drawString(36, 20, "GEOADJUST Geodetic Network Adjustment Toolkit")
        canvas.drawRightString(576, 20, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


# ---------------------------------------------------------------- processing report
PROC_NOTES = [
    "Coordinates are marker coordinates on the WGS 84 ellipsoid; no datum or epoch transformation is applied.",
    "Horizontal precision (95%) = 2.448 x semi-major axis of the 1-sigma horizontal error ellipse of the baseline; vertical precision (95%) = 1.960 x sigma(U). Length is the 3D baseline vector length.",
    "RMS is the root-mean-square of carrier-phase residuals reported by RTKLIB for the epochs used.",
    "Baseline pairs are processed individually; baselines sharing an occupation may be correlated. Nominal antenna geometry does not provide PCV.",
]


def processing_content(baselines, qc, stations, summary):
    res = qc["Result"]
    acc = int((res == "Accepted").sum())
    rej = int((res == "Rejected").sum())
    npr = len(qc) - acc - rej
    qual = qc["Quality"]
    flagged = int((qc["Acceptance"] == "Flag").sum()) if "Acceptance" in qc else 0
    stats = [
        ("Baselines Requested", len(qc)),
        ("Baselines Accepted", acc),
        ("Baselines Rejected", rej),
        ("Baselines Not Processed", npr),
        ("Fixed Solutions", int((qual == "Fixed").sum())),
        ("Float Solutions", int((qual == "Float").sum())),
        ("Flagged (precision)", flagged),
    ]
    qc2 = qc.copy()
    qc2["Observation"] = qc2["From"].astype(str) + " --- " + qc2["To"].astype(str)
    st = stations.rename(columns={"Method": "Antenna method", "Measured (m)": "Antenna height (m)", "Up": "Solver Up (m)"})
    coords = _dms_columns(stations).reindex(columns=["Station", "Filename", "Latitude", "Longitude", "Height"]).rename(columns={"Height": "Ellipsoidal h (m)"})
    sections = [
        ("Baseline Processing Results", summary.reindex(columns=["Observation", "Solution type", "Horiz. precision (95%) (m)", "Vert. precision (95%) (m)", "RMS (m)", "Length (m)", "Acceptance", "Session", "Ratio"])),
        ("Quality Decisions", qc2.reindex(columns=["ID", "Session", "Observation", "Result", "Quality", "Acceptance", "Strategy", "Ratio", "Satellites", "Interval (s)", "Acceptance note", "Reason"])),
        ("Station Coordinates (Input Marker Positions)", coords),
        ("Antenna Height and Calibration", st.reindex(columns=["Station", "Filename", "Receiver", "Antenna", "Antenna serial", "Antenna method", "Antenna height (m)", "ARP (m)", "Solver Up (m)", "Calibration"])),
        ("Observed Vectors (m) and Covariance Components (m²)", baselines.reindex(columns=["ID", "From", "To", "dX", "dY", "dZ", "Var_dX", "Cov_dXdY", "Cov_dXdZ", "Var_dY", "Cov_dYdZ", "Var_dZ"])),
    ]
    return stats, sections, {"Requested": len(qc), "Accepted": acc, "Rejected": rej, "Not processed": npr}


def processing_artifacts(meta, baselines, qc, logs, stations, signature=""):
    """Completed-run snapshot. Each exporter is isolated, so one failure never hides the rest."""
    meta = dict(meta)
    meta["Completed (UTC)"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    qc = qc.copy()
    baselines = baselines.copy()
    stations = stations.copy()
    for c in ["ID", "Session", "From", "To", "Result", "Quality", "Ratio", "Satellites", "Max XYZ SD (m)", "Reason"]:
        if c not in qc:
            qc[c] = pd.Series(index=qc.index, dtype=object)
    files = {}
    errors = {}
    try:
        summary = vector_summary(baselines, qc, stations)
    except Exception as e:
        summary = pd.DataFrame(columns=["Observation", "Solution type", "Horiz. precision (95%) (m)", "Vert. precision (95%) (m)", "RMS (m)", "Length (m)"])
        errors["summary"] = f"{type(e).__name__}: {str(e)[:400]}"
    stats, sections, counts = processing_content(baselines, qc, stations, summary)
    csv_sections = [
        ("BASELINE PROCESSING: Results", summary),
        ("BASELINE PROCESSING: Quality decisions", qc),
        ("BASELINE PROCESSING: Observed vectors and covariance", baselines),
        ("BASELINE PROCESSING: Station and antenna details", stations.drop(columns=["X", "Y", "Z"], errors="ignore")),
    ]
    try:
        files["pdf"] = report_pdf(
            "GEOADJUST — 3D GNSS Baseline Processing Report",
            "GNSS Baseline Processing System (RTKLIB Relative Static)",
            meta, stats, sections, PROC_NOTES, "Baseline Processing Summary",
        )
    except Exception as e:
        errors["pdf"] = f"{type(e).__name__}: {str(e)[:400]}"
        try:
            files["pdf"] = report_pdf(
                "GEOADJUST — 3D GNSS Baseline Processing Report (compact)",
                "GNSS Baseline Processing System",
                meta, stats, [("Quality Decisions", qc.reindex(columns=["ID", "From", "To", "Result", "Reason"]))], PROC_NOTES,
            )
        except Exception as e2:
            errors["pdf_compact"] = f"{type(e2).__name__}: {str(e2)[:400]}"
    try:
        files["csv"] = merged_csv([("PROJECT", metadata_table(meta))] + csv_sections)
    except Exception as e:
        errors["csv"] = f"{type(e).__name__}: {str(e)[:300]}"
    files["zip"] = _bundle(
        {"GEOADJUST_baseline_processing_report.pdf": files.get("pdf"), "GEOADJUST_baseline_processing_results.csv": files.get("csv")},
        logs,
    )
    return {
        "signature": signature,
        "meta": meta,
        "counts": counts,
        "summary": summary,
        "qc": qc,
        "files": files,
        "errors": errors,
        "csv_sections": csv_sections,
        "logs": logs,
    }


def _bundle(entries, logs=None):
    """ZIP with the given {name: bytes} entries (None skipped) plus solver logs."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            if data is not None:
                z.writestr(name, data)
        for name, text in (logs or {}).items():
            z.writestr("solver_logs/" + name, text)
    return buf.getvalue()


# ---------------------------------------------------------------- simplified adjustment report
def adjustment_content(result, active, controls, con_mode="", checks=None, conf=0.95):
    """Simplified report content: fixed stations, input baselines, and final adjusted coordinates."""
    stations = result["stations"]
    fixed_names = set(stations.loc[stations["Status"] == "Fixed", "Station"])

    # 1. Fixed stations with coordinates (ECEF + Ellipsoidal)
    fixed_df = stations[stations["Station"].isin(fixed_names)][
        ["Station", "X (m)", "Y (m)", "Z (m)", "Latitude (deg)", "Longitude (deg)", "Ellipsoidal h (m)"]
    ].copy()
    fixed_df = fixed_df.rename(columns={"Latitude (deg)": "Latitude", "Longitude (deg)": "Longitude"})
    fixed_df = _dms_columns(fixed_df)

    # 2. Input baseline data
    input_df = active.reindex(
        columns=["From", "To", "dX", "dY", "dZ", "Var_dX", "Cov_dXdY", "Cov_dXdZ", "Var_dY", "Cov_dYdZ", "Var_dZ"]
    ).copy()

    # 3. Output data: adjusted final coordinates
    output_df = stations[
        ["Station", "Status", "X (m)", "Y (m)", "Z (m)", "Latitude (deg)", "Longitude (deg)", "Ellipsoidal h (m)"]
    ].copy()
    output_df = output_df.rename(columns={"Latitude (deg)": "Latitude", "Longitude (deg)": "Longitude"})
    output_df = _dms_columns(output_df)

    stats = [
        ("Number of Stations", result["stats"]["Stations"]),
        ("Number of Baselines", result["stats"]["Baselines"]),
        ("Fixed Stations", result["stats"]["Fixed stations"]),
        ("Unknown Stations", result["stats"]["Unknown parameters"] // 3),
    ]

    sections = [
        ("Fixed Station(s) and Coordinates", fixed_df),
        ("Input Data (Observed Baselines)", input_df),
        ("Output Data (Adjusted Final Coordinates)", output_df),
    ]
    return stats, sections


def adjustment_artifacts(meta, result, active, controls, con_mode, checks=None, processing=None, include_loops=False):
    """Simplified PDF and CSV containing only fixed stations, input data, and output coordinates."""
    meta = dict(meta)
    meta["Completed (UTC)"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    stats, sections = adjustment_content(result, active, controls, con_mode, checks)
    notes = ["Coordinates are marker coordinates on the WGS 84 ellipsoid (ECEF metres and DMS)."]

    files = {}
    errors = {}
    try:
        files["pdf"] = report_pdf(
            "GEOADJUST — 3D GNSS Network Adjustment Report",
            "Adjusted Final Coordinates Summary",
            meta,
            stats,
            sections,
            notes,
            "Summary",
        )
    except Exception as e:
        errors["pdf"] = f"{type(e).__name__}: {str(e)[:400]}"

    csv_sections = [("PROJECT", metadata_table(meta))]
    for title, table in sections:
        csv_sections.append((title, table))

    try:
        files["csv"] = merged_csv(csv_sections)
    except Exception as e:
        errors["csv"] = f"{type(e).__name__}: {str(e)[:300]}"

    entries = {
        "GEOADJUST_3D_adjustment_report.pdf": files.get("pdf"),
        "GEOADJUST_3D_results.csv": files.get("csv"),
    }
    if processing:
        entries = {"GEOADJUST_baseline_processing_report.pdf": processing["files"].get("pdf"), **entries}
    files["zip"] = _bundle(entries, processing["logs"] if processing else None)
    return {"files": files, "errors": errors}
