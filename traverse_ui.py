import io
import math
from datetime import datetime
from html import escape as html_escape
import pandas as pd
from input_fields import complete, number_example
from network_2d import adjust_traverse, angle, format_ddd_mmss, fieldbook_columns, normalize_fieldbook, solve_fieldbook


def clean_rows(df):
    return df.replace(r'^\s*$', None, regex=True).dropna(how='all').reset_index(drop=True)


def preview_rows(df, start, mode, initial, angle_format="DDD.MMSS", angle_direction="clockwise"):
    """Plot complete, connected legs up to the first unfinished/invalid row."""
    points = []
    issue = None
    bearing = None
    e, n = start
    sign = 1.0 if angle_direction == "clockwise" else -1.0
    for i, row in clean_rows(df).iterrows():
        try:
            a, b = [str(row[k]).strip() if pd.notna(row[k]) else '' for k in ('From', 'To')]
            if not a or not b or a == b:
                raise ValueError('Complete both station names.')
            if points and a != points[-1][0]:
                raise ValueError('From must match the previous To station.')
            d = float(row['Distance'])
            if not math.isfinite(d) or d <= 0:
                raise ValueError('Enter a positive distance.')
            if mode == 'bearing':
                bearing = angle(row['Bearing'], angle_format)
            elif i == 0:
                bearing = angle(initial, angle_format)
            else:
                bearing = (bearing + 180 + sign * angle(row['Angle'], angle_format)) % 360
            if not points:
                points.append((a, e, n))
            e += d * math.sin(math.radians(bearing))
            n += d * math.cos(math.radians(bearing))
            points.append((b, e, n))
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            issue = f'Row {i+1}: {exc}'
            break
    return points, issue


def diagram(series, control=None, width=540, height=280):
    from reportlab.graphics.shapes import Drawing, Line, Circle, String, Rect
    from reportlab.lib import colors

    d = Drawing(width, height)
    allpts = [p for _, pts, _ in series for p in pts] + ([control] if control else [])
    if not allpts:
        return d
    es = [p[1] for p in allpts]
    ns = [p[2] for p in allpts]
    span = max(max(es) - min(es), max(ns) - min(ns), 1)
    scale = min(width - 110, height - 95) / span
    ce = (min(es) + max(es)) / 2
    cn = (min(ns) + max(ns)) / 2

    def xy(p):
        return (width / 2 + (p[1] - ce) * scale, height / 2 + (p[2] - cn) * scale)

    d.add(Rect(1, 1, width - 2, height - 2, strokeColor=colors.HexColor('#DCDCDC'), fillColor=colors.white))

    # North Arrow
    d.add(String(18, height - 20, 'N', fontSize=10, fontName='Helvetica-Bold'))
    d.add(Line(22, height - 52, 22, height - 25, strokeWidth=1.5))
    d.add(Line(22, height - 25, 18, height - 32, strokeWidth=1.5))
    d.add(Line(22, height - 25, 26, height - 32, strokeWidth=1.5))

    # Plot series (Traverse line)
    for j, (label, pts, col) in enumerate(series):
        c = colors.HexColor(col)
        for a, b in zip(pts, pts[1:]):
            x, y = xy(a)
            xx, yy = xy(b)
            d.add(Line(x, y, xx, yy, strokeColor=c, strokeWidth=2))
        for i, p in enumerate(pts):
            x, y = xy(p)
            d.add(Circle(x, y, 3.2, fillColor=c, strokeColor=c))
            if j == len(series) - 1 and not (
                i == len(pts) - 1
                and p[0] == pts[0][0]
                and math.hypot(p[1] - pts[0][1], p[2] - pts[0][2]) < 1e-7
            ):
                d.add(String(x + 6, y + 6, str(p[0]), fontSize=8.5, fillColor=colors.black))
        d.add(Line(20 + j * 175, 18, 42 + j * 175, 18, strokeColor=c, strokeWidth=2.5))
        d.add(String(47 + j * 175, 15, label, fontSize=8.5))

    if control:
        x, y = xy(control)
        d.add(Rect(x - 4, y - 4, 8, 8, strokeColor=colors.black, fillColor=None))
        d.add(String(x + 7, y - 12, 'Known end', fontSize=8))

    # --- Segmented Alternating Black/White Graphic Scale Bar ---
    raw_bar_dist = span / 4.0
    mag = 10 ** math.floor(math.log10(max(raw_bar_dist, 1e-6)))
    norm = raw_bar_dist / mag
    nice_mult = 1 if norm < 1.5 else (2 if norm < 3.5 else (5 if norm < 7.5 else 10))
    bar_dist = nice_mult * mag
    bar_px = max(bar_dist * scale, 60.0)
    bar_px = min(bar_px, 160.0)
    bar_dist = bar_px / scale

    sb_x0 = width - bar_px - 30
    sb_y0 = 14
    sb_h = 5
    num_segs = 4
    seg_w = bar_px / num_segs

    for s_idx in range(num_segs):
        fill_c = colors.HexColor('#222222') if s_idx % 2 == 0 else colors.white
        d.add(Rect(
            sb_x0 + s_idx * seg_w, sb_y0, seg_w, sb_h,
            strokeColor=colors.HexColor('#222222'), strokeWidth=0.8, fillColor=fill_c
        ))

    d.add(String(sb_x0 - 2, sb_y0 + sb_h + 4, "0", fontSize=7.5, fillColor=colors.HexColor('#333333')))
    d.add(String(sb_x0 + bar_px / 2 - 8, sb_y0 + sb_h + 4, f"{bar_dist / 2:.3g}", fontSize=7.5, fillColor=colors.HexColor('#333333')))
    d.add(String(sb_x0 + bar_px - 14, sb_y0 + sb_h + 4, f"{bar_dist:.3g} m", fontSize=7.5, fillColor=colors.HexColor('#333333')))

    return d


def result_series(r):
    return [
        ('Traverse line', list(r['stations'][['Station', 'Easting', 'Northing']].itertuples(index=False, name=None)), '#1E88E5'),
    ]


def show_diagram(st, series, control=None):
    from reportlab.graphics import renderSVG
    st.image(renderSVG.drawToString(diagram(series, control, width=690, height=320)), use_container_width=True)


def summary(r):
    direction = r.get('angle_direction', 'clockwise')
    dir_label = 'Clockwise (Right)' if direction == 'clockwise' else 'Counter-Clockwise (Left)'
    return [
        ('Traverse Type', 'Closed Loop' if r['closed'] else 'Link (Known Start & End)'),
        ('Observation Mode', f"{r['mode'].title()} (DDD.MMSS)"),
        ('Angle Direction', dir_label if r['mode'] == 'angle' else 'Not applicable'),
        ('Number of Stations', str(r['num_stations'])),
        ('Number of Traverse Legs', str(r['num_legs'])),
        ('Total Observed Distance (m)', f"{r['total']:.3f}"),
        ('Diff. Depart (m)', f"{r['fe']:.3f}"),
        ('Diff. Latitude (m)', f"{r['fn']:.3f}"),
        ('Linear Misclosure (m)', f"{r['misclosure']:.4f}"),
        ('Relative Precision', f"1 : {r['precision']:,.0f}" if math.isfinite(r['precision']) else 'Zero within tolerance'),
        ('Angular Misclosure (arcsec)', f"{r['angular_error']*3600:.3f}" if r['angular_error'] is not None else 'Not evaluated'),
        ('Angular Correction / Leg (arcsec)', f"{r['angular_correction']*3600:.3f}" if r['angular_error'] is not None else 'Not applied'),
        ('Initial Bearing (DDD.MMSS)', str(r['initial_bearing']) if r['mode'] == 'angle' else 'Not applicable'),
        ('Closing Angle (DDD.MMSS)', str(r['closing_angle']) if r['closing_angle'] is not None else 'Not supplied'),
        ('Known Outgoing Bearing (DDD.MMSS)', str(r['final_bearing']) if r['final_bearing'] is not None else 'Not supplied'),
        ('Remaining Linear Misclosure (m)', f"{r['remaining']:.6f}"),
    ]


def make_pdf(r, project_meta):
    """Generates a 1D-report-styled Portrait Letter PDF report for 2D Traverse Adjustment."""
    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors

    pdf_buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        pdf_buffer, pagesize=letter,
        rightMargin=36, leftMargin=36, topMargin=36, bottomMargin=36
    )
    story = []
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        'ReportTitle2D', parent=styles['Heading1'], fontSize=18,
        textColor=colors.HexColor('#1E88E5'), alignment=1, spaceAfter=4
    )
    subtitle_style = ParagraphStyle(
        'ReportSubtitle2D', parent=styles['Normal'], fontSize=9,
        textColor=colors.HexColor('#555555'), alignment=1, spaceAfter=12
    )
    stat_label_style = ParagraphStyle(
        'StatLabel2D', parent=styles['Normal'], fontSize=8.5, leading=11
    )
    note_style = ParagraphStyle(
        'NoteStyle2D', parent=styles['Normal'], fontSize=8, leading=10,
        textColor=colors.HexColor('#555555')
    )
    tbl_header_style = ParagraphStyle(
        'TblHeader2D', parent=styles['Normal'], fontSize=8, leading=9.5,
        textColor=colors.whitesmoke, alignment=1, fontName='Helvetica-Bold'
    )
    tbl_cell_style = ParagraphStyle(
        'TblCell2D', parent=styles['Normal'], fontSize=8, leading=9.5,
        alignment=1
    )

    # --- Header Banner ---
    story.append(Paragraph("GEOADJUST — 2D Traverse Adjustment Report", title_style))
    story.append(Paragraph("Planar Geodetic Bowditch (Compass Rule) Adjustment System (Angles in DDD.MMSS)", subtitle_style))
    story.append(Spacer(1, 6))

    # --- Project Metadata Box ---
    meta_data = [
        [Paragraph("<b>Project Name:</b>", stat_label_style), Paragraph(html_escape(str(project_meta.get('name', '-'))), stat_label_style),
         Paragraph("<b>Date:</b>", stat_label_style), Paragraph(html_escape(str(project_meta.get('date') or '-')), stat_label_style)],
        [Paragraph("<b>Instrument:</b>", stat_label_style), Paragraph(html_escape(str(project_meta.get('instrument', '-'))), stat_label_style),
         Paragraph("<b>Observer:</b>", stat_label_style), Paragraph(html_escape(str(project_meta.get('observer', '-'))), stat_label_style)],
    ]
    t_meta = Table(meta_data, colWidths=[85, 185, 70, 200])
    t_meta.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#F8F9FA')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#DCDCDC')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('PADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(t_meta)
    story.append(Spacer(1, 10))
    if "input_fieldbook" in r:
        raw = r["input_fieldbook"]
        direction = r.get("angle_direction", "clockwise")
        dir_text = "Clockwise (Right)" if direction == "clockwise" else "Counter-Clockwise (Left)"
        story.append(Paragraph(
            "Input notation: " + html_escape(r["input_angle_format"]) +
            " | Known start: " + html_escape(r["known_start"]) +
            " | Known end: " + html_escape(r["known_end"]) +
            (f" | Angle direction: {dir_text}" if r["mode"] == "angle" else ""),
            note_style
        ))
        if r["mode"] == "angle":
            story.append(Paragraph("AT = occupied; FROM = backsight; TO = foresight. Orientation input: " + html_escape(str(r["orientation_input"])), note_style))
        story.append(Paragraph("Original Field Observations", styles["Heading2"]))
        rows = [[Paragraph(html_escape(str(c)), tbl_header_style) for c in raw.columns]]
        rows += [[Paragraph(html_escape("" if pd.isna(v) else str(v)), tbl_cell_style) for v in row]
                 for row in raw.itertuples(index=False, name=None)]
        t_raw = Table(rows, colWidths=[540 / len(raw.columns)] * len(raw.columns), repeatRows=1)
        t_raw.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E88E5")),
                                   ("GRID", (0, 0), (-1, -1), .4, colors.HexColor("#CCCCCC"))]))
        story.append(t_raw)

    # --- Section 1: Adjustment Statistical & Closure Summary ---
    story.append(Paragraph("<b>Adjustment Closure & Statistical Summary</b>", styles['Heading2']))
    prec_str = f"1 : {r['precision']:,.0f}" if math.isfinite(r['precision']) else "Zero within tolerance"
    ang_err_str = f"{r['angular_error']*3600:.3f} arcsec" if r['angular_error'] is not None else "Not evaluated"
    ang_cor_str = f"{r['angular_correction']*3600:.3f} arcsec/leg" if r['angular_error'] is not None else "Not applied"

    stat_data = [
        [Paragraph("Traverse Type:", stat_label_style), Paragraph(html_escape('Closed Loop' if r['closed'] else 'Link Traverse'), stat_label_style),
         Paragraph("Observation Mode:", stat_label_style), Paragraph(html_escape(f"{r['mode'].title()} (DDD.MMSS)"), stat_label_style)],
        [Paragraph("Number of Stations:", stat_label_style), str(r['num_stations']),
         Paragraph("Number of Traverse Legs:", stat_label_style), str(r['num_legs'])],
        [Paragraph("Total Observed Distance:", stat_label_style), f"{r['total']:.3f} m",
         Paragraph("Relative Precision:", stat_label_style), Paragraph(f"<b>{html_escape(prec_str)}</b>", stat_label_style)],
        [Paragraph("Diff. Depart:", stat_label_style), f"{r['fe']:.3f} m",
         Paragraph("Diff. Latitude:", stat_label_style), f"{r['fn']:.3f} m"],
        [Paragraph("Linear Misclosure:", stat_label_style), Paragraph(f"<b>{r['misclosure']:.4f} m</b>", stat_label_style),
         Paragraph("Remaining Misclosure:", stat_label_style), f"{r['remaining']:.6f} m"],
        [Paragraph("Angular Misclosure:", stat_label_style), html_escape(ang_err_str),
         Paragraph("Angular Correction:", stat_label_style), html_escape(ang_cor_str)],
    ]
    if r['mode'] == 'angle' or r['closing_angle'] is not None:
        stat_data.append([
            Paragraph("Initial Bearing (DDD.MMSS):", stat_label_style), html_escape(str(r['initial_bearing'] or 'N/A')),
            Paragraph("Closing / Outgoing Angle:", stat_label_style), html_escape(f"{r['closing_angle'] or 'N/A'} / {r['final_bearing'] or 'N/A'}")
        ])

    t_stat = Table(stat_data, colWidths=[140, 130, 140, 130])
    t_stat.setStyle(TableStyle([
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#DCDCDC')),
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#FAFAFA')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('PADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(t_stat)
    story.append(Spacer(1, 10))

    # --- Section 2: Adjusted Station Coordinates ---
    story.append(Paragraph("<b>Adjusted Station Coordinates (Meters)</b>", styles['Heading2']))
    stn_df = r['stations']
    stn_headers = [Paragraph(str(col), tbl_header_style) for col in ["Station", "Adjusted Easting (m)", "Adjusted Northing (m)", "Status"]]
    stn_rows = []
    for _, row in stn_df.iterrows():
        stn_rows.append([
            Paragraph(html_escape(str(row["Station"])), tbl_cell_style),
            Paragraph(f"{float(row['Easting']):.4f}", tbl_cell_style),
            Paragraph(f"{float(row['Northing']):.4f}", tbl_cell_style),
            Paragraph(html_escape(str(row["Status"])), tbl_cell_style),
        ])
    t_stn = Table([stn_headers] + stn_rows, colWidths=[90, 135, 135, 180], repeatRows=1)
    t_stn.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E88E5')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#DCDCDC')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F9F9F9')]),
    ]))
    story.append(t_stn)
    story.append(Spacer(1, 10))

    # --- Section 3: Observed Legs & Preliminary Coordinate Increments ---
    legs = r['legs']
    obs_col_name = legs.columns[2]
    story.append(Paragraph("<b>Observed Legs & Preliminary Coordinate Increments</b>", styles['Heading2']))
    inc_cols = ['From', 'To', obs_col_name, 'Distance (m)', 'Depart (m)', 'Latitude (m)']
    inc_headers = [Paragraph(html_escape(c), tbl_header_style) for c in inc_cols]
    inc_rows = []
    for _, row in legs.iterrows():
        inc_rows.append([
            Paragraph(html_escape(str(row['From'])), tbl_cell_style),
            Paragraph(html_escape(str(row['To'])), tbl_cell_style),
            Paragraph(html_escape(str(row[obs_col_name]) or '-'), tbl_cell_style),
            Paragraph(f"{float(row['Distance (m)']):.3f}", tbl_cell_style),
            Paragraph(f"{float(row['Depart (m)']):.3f}", tbl_cell_style),
            Paragraph(f"{float(row['Latitude (m)']):.3f}", tbl_cell_style),
        ])
    t_inc = Table([inc_headers] + inc_rows, colWidths=[60, 60, 120, 100, 100, 100], repeatRows=1)
    t_inc.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E88E5')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#DCDCDC')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F9F9F9')]),
    ]))
    story.append(t_inc)
    story.append(Spacer(1, 10))

    # --- Section 4: Bowditch Corrections & Adjusted Observations ---
    story.append(Paragraph("<b>Bowditch Corrections & Adjusted Traverse Legs</b>", styles['Heading2']))
    adj_cols = [
        'From', 'To', 'Correction Dep. (m)', 'Correction Lat. (m)',
        'Adj Depart (m)', 'Adj Latitude (m)', 'Adj Bearing (DDD.MMSS)', 'Adj Distance (m)'
    ]
    adj_headers = [Paragraph(html_escape(c), tbl_header_style) for c in adj_cols]
    adj_rows = []
    for _, row in legs.iterrows():
        adj_rows.append([
            Paragraph(html_escape(str(row['From'])), tbl_cell_style),
            Paragraph(html_escape(str(row['To'])), tbl_cell_style),
            Paragraph(f"{float(row['Correction Dep. (m)']):.3f}", tbl_cell_style),
            Paragraph(f"{float(row['Correction Lat. (m)']):.3f}", tbl_cell_style),
            Paragraph(f"{float(row['Adj Depart (m)']):.3f}", tbl_cell_style),
            Paragraph(f"{float(row['Adj Latitude (m)']):.3f}", tbl_cell_style),
            Paragraph(html_escape(str(row['Adj Bearing (DDD.MMSS)'])), tbl_cell_style),
            Paragraph(f"{float(row['Adj Distance (m)']):.3f}", tbl_cell_style),
        ])
    t_adj = Table([adj_headers] + adj_rows, colWidths=[42, 42, 72, 72, 72, 72, 88, 80], repeatRows=1)
    t_adj.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E88E5')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#DCDCDC')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F9F9F9')]),
    ]))
    story.append(t_adj)
    story.append(Spacer(1, 10))
    if "Adj Bearing (decimal degrees)" in legs:
        story.append(Paragraph("Adjusted Bearings — Decimal Degrees", styles["Heading2"]))
        rows = [[Paragraph(c, tbl_header_style) for c in ["From", "To", "Adjusted Bearing (decimal degrees)"]]]
        rows += [[Paragraph(html_escape(str(a)), tbl_cell_style), Paragraph(html_escape(str(b)), tbl_cell_style),
                  Paragraph(f"{v:.8f}" if pd.notna(v) else "N/A", tbl_cell_style)]
                 for a, b, v in legs[["From", "To", "Adj Bearing (decimal degrees)"]].itertuples(index=False, name=None)]
        t_dd = Table(rows, colWidths=[120, 120, 300], repeatRows=1)
        t_dd.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E88E5")),
                                  ("GRID", (0, 0), (-1, -1), .4, colors.HexColor("#CCCCCC"))]))
        story.append(t_dd)

    # --- Section 5: Network Plot ---
    story.append(Paragraph("<b>Traverse Network Diagram</b>", styles['Heading2']))
    story.append(diagram(result_series(r), width=540, height=230))
    story.append(Spacer(1, 6))
    story.append(Paragraph(
        "Note: Grid bearings clockwise from north (DDD.MMSS); horizontal grid distances in metres. "
        "Bowditch (Compass Rule) distributes linear misclosure proportionally to leg length.",
        note_style
    ))

    def add_header_footer(canvas, document):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#777777'))
        canvas.drawString(36, 20, "GEOADJUST Geodetic Network Adjustment Toolkit")
        canvas.drawRightString(576, 20, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=add_header_footer, onLaterPages=add_header_footer)
    return pdf_buffer.getvalue()


def _render_traverse():
    from workspace_state import saved_uploader, saved_editor, saved_choice, clear_controls, forget
    import streamlit as st

    st.header('📐 2D Traverse Network Adjustment')
    clear_controls('2d')
    st.caption('Bowditch Method (Compass Rule) — DDD.MMSS or decimal degrees')

    default_observer = st.session_state.get("app_auth", {}).get("username", "Surveyor")
    if "tr2_proj_meta" not in st.session_state:
        st.session_state["tr2_proj_meta"] = {
            "name": "",
            "date": None,
            "instrument": "",
            "observer": "",
        }

    # --- Project Settings ---
    st.subheader("📝 Project & Control Settings")
    meta = st.session_state["tr2_proj_meta"]
    col_m1, col_m2, col_m3, col_m4 = st.columns(4)
    with col_m1:
        proj_name = st.text_input("Project Name", placeholder="e.g. Traverse Survey", value=meta["name"], key="tr2_pname")
    with col_m2:
        proj_date = st.date_input("Date", value=meta["date"], key="tr2_pdate")
    with col_m3:
        proj_inst = st.text_input("Name of Instrument", placeholder="e.g. Topcon GTS-235N", value=meta["instrument"], key="tr2_pinst")
    with col_m4:
        proj_obs = st.text_input("Observer", placeholder="e.g. Observer name", value=meta["observer"], key="tr2_pobs")

    st.session_state["tr2_proj_meta"] = {
        "name": proj_name,
        "date": proj_date,
        "instrument": proj_inst,
        "observer": proj_obs,
    }

    col_cfg1, col_cfg2, col_cfg3 = st.columns(3)
    with col_cfg1:
        kind = saved_choice(st.radio, 'Traverse Type', ['Closed loop', 'Link (known start and end)'], key='tr2_kind')
    with col_cfg2:
        mode = saved_choice(st.radio, 'Observation Type', ['Bearing', 'Angle'], key='tr2_mode').lower()
    with col_cfg3:
        custom_filename_2d = st.text_input(
            "Output Filename Base",
            value="", placeholder="e.g. 2D_Traversal_Report",
            key="tr2_out_name"
        )

    angle_format = saved_choice(st.radio, "Bearing / angle input format", ["DDD.MMSS", "Decimal degrees"], horizontal=True, key="tr2_angle_format")
    st.caption("Grid bearings clockwise from north; horizontal distances in metres. DDD.MMSS: 90.1530 = 90°15′30″. Decimal degrees: 90.25833333.")
    closed = kind.startswith("Closed")
    st.subheader("Known station coordinates")
    c1, c2, c3 = st.columns(3)
    start_name = c1.text_input("Known start station", placeholder="e.g. A", key="tr2_known_start").strip()
    start = (number_example(c2.number_input, "Start Easting (m)", 1000., format="%.3f", key="tr2_e"),
             number_example(c3.number_input, "Start Northing (m)", 1000., format="%.3f", key="tr2_n"))
    end = None
    end_name = start_name
    if not closed:
        c1, c2, c3 = st.columns(3)
        end_name = c1.text_input("Known end station", placeholder="e.g. E", key="tr2_known_end").strip()
        end = (number_example(c2.number_input, "End Easting (m)", 1100., format="%.3f", key="tr2_ee"),
               number_example(c3.number_input, "End Northing (m)", 1100., format="%.3f", key="tr2_nn"))

    angle_direction = "clockwise"
    orientation = outgoing = None
    apply_ang = False
    if mode == "angle":
        angle_direction = saved_choice(
            st.radio,
            "Angle Direction (FROM → TO at AT)",
            ["clockwise", "counter-clockwise"],
            format_func=lambda x: "Clockwise (Angle to the Right)" if x == "clockwise" else "Counter-Clockwise (Angle to the Left)",
            horizontal=True,
            key="tr2_angle_dir",
        )
        dir_word = "clockwise" if angle_direction == "clockwise" else "counter-clockwise"
        st.info(f"AT = occupied station; FROM = backsight; TO = foresight. Angle is {dir_word} FROM → TO at AT. Distance is AT → TO.")
        if closed:
            st.caption("First FROM must be the last occupied station. The first angle closes the loop; enter the independently known first-leg bearing.")
        else:
            st.caption("Enter the known bearing from the start AT to its backsight FROM. For angular closure add a final AT=end, FROM=previous station, TO=known foresight row with blank distance.")
        orientation = st.text_input("Known first-leg bearing (AT → TO)" if closed else "Known start backsight bearing (AT → FROM)",
                                    placeholder="e.g. 90.0000" if closed else "e.g. 0.0000", key="tr2_orientation_" + ("closed" if closed else "link"))
        apply_ang = st.checkbox("Apply angular closure adjustment", True, key="tr2_angular")
        if not closed and apply_ang:
            outgoing = st.text_input("Known end outgoing bearing (AT → TO)", placeholder="e.g. 0.0000", key="tr2_final")

    # Separate manual records by observation type, traverse type and input notation.
    tag = mode + "_" + ("closed" if closed else "link") + "_" + ("dd" if angle_format == "Decimal degrees" else "dms")
    columns = fieldbook_columns(mode)
    if mode == "bearing":
        sample = pd.DataFrame([["A", "B", "90.0000", 100], ["B", "C", "0.0000", 100],
                               ["C", "D", "270.0000", 100], ["D", "A" if closed else "E", "180.0000" if closed else "90.0000", 100]], columns=columns)
    elif closed:
        sample = pd.DataFrame([["A", "D", "B", "90.0000", 100], ["B", "A", "C", "90.0000", 100],
                               ["C", "B", "D", "90.0000", 100], ["D", "C", "A", "90.0000", 100]], columns=columns)
    else:
        sample = pd.DataFrame([["A", "BS", "B", "90.0000", 100], ["B", "A", "E", "90.0000", 100],
                               ["E", "B", "FS", "180.0000", ""]], columns=columns)
    with st.expander("Input format & sample CSV"):
        st.dataframe(sample, hide_index=True, use_container_width=True)
        st.download_button("Download sample CSV", sample.to_csv(index=False), "Sample_2D_" + tag + ".csv", "text/csv", key="tr2_template")
    method = saved_choice(st.radio, "Select Data Input Method:", ["✍️ Manual Key-in", "📁 Upload CSV / Excel File"], horizontal=True, key="tr2_input")
    if method.startswith("✍️"):
        record_key = "tr2_records_" + tag
        editor_key = "tr2_records_editor_" + tag
        draft = "tr2_draft_" + tag + "_"
        pending = st.session_state.get(draft + "pending")
        if pending is not None:
            forget(draft + "pending")
            for col in columns:
                st.session_state[draft + col] = pending.get(col, "")
        records = st.session_state.setdefault(record_key, [])
        st.subheader("Enter observation")
        st.caption("Add one field observation at a time. The next station is suggested automatically; review it before submitting.")
        with st.form("traverse_fieldbook_" + tag):
            fields = st.columns(len(columns))
            values = {}
            for col, container in zip(columns, fields):
                default = start_name if not records and col == ("AT" if mode == "angle" else "FROM") else ""
                label = col if col not in ("Angle", "Bearing", "Distance") else (col + " (" + angle_format + ")" if col != "Distance" else "Distance (m)")
                example = {"AT":"e.g. A","FROM":"e.g. BM1","TO":"e.g. CP01","Angle":"e.g. 90.1530" if angle_format=="DDD.MMSS" else "e.g. 90.25833333",
                           "Bearing":"e.g. 90.1530" if angle_format=="DDD.MMSS" else "e.g. 90.25833333","Distance":"e.g. 100.000"}[col]
                values[col] = container.text_input(label, value=default, placeholder=example, key=draft + col)
            add = st.form_submit_button("➕ Add Observation Record", use_container_width=True)
        if add:
            try:
                row = {col: str(val).strip() for col, val in values.items()}
                names = [row[col] for col in columns if col in ("AT", "FROM", "TO")]
                if not all(names) or len(set(names)) != len(names):
                    raise ValueError("Complete distinct station names.")
                field = "Angle" if mode == "angle" else "Bearing"
                angle(row[field], angle_format)
                if row["Distance"]:
                    distance = float(row["Distance"])
                    if not math.isfinite(distance) or distance <= 0: raise ValueError("Distance must be positive.")
                    row["Distance"] = distance
                elif mode != "angle" or closed or row["AT"] != end_name:
                    raise ValueError("Distance is required except for the terminal link angle.")
                else: row["Distance"] = None
                records.append(row)
                nxt = {"FROM": row["AT"], "AT": row["TO"]} if mode == "angle" else {"FROM": row["TO"]}
                st.session_state[draft + "pending"] = nxt
                forget(editor_key)
                st.rerun()
            except (ValueError, TypeError) as exc:
                st.error(str(exc))
        df = pd.DataFrame(records, columns=columns)
        if len(df):
            st.subheader(f"Collected observations ({len(df)})")
            display = df.copy()
            display["Delete"] = False
            edited = saved_editor(st.data_editor, display, key=editor_key, hide_index=True, use_container_width=True,
                                  column_config={"Delete": st.column_config.CheckboxColumn("Delete")})
            if st.button("Save changes / delete selected", key="_tr2_save_" + tag):
                st.session_state[record_key] = edited.loc[~edited["Delete"].astype(bool), columns].to_dict("records")
                forget(editor_key)
                st.rerun()
    else:
        f = saved_uploader(st.file_uploader, "Upload Traverse File (.csv or .xlsx)", type=["csv", "xlsx"], key="tr2_upload_" + tag)
        if f is None: return
        try:
            raw = pd.read_csv(f, dtype=str) if f.name.lower().endswith(".csv") else pd.read_excel(f, dtype=str)
            df = normalize_fieldbook(raw, mode)
            st.dataframe(df, hide_index=True, use_container_width=True)
        except Exception as exc:
            st.error(str(exc)); return
    try:
        df = normalize_fieldbook(df, mode)
    except ValueError as exc:
        st.error(str(exc)); return
    st.subheader("Live traverse preview")
    controls_ready = complete(start_name,*start) and (closed or complete(end_name,*end)) and (mode!="angle" or (complete(orientation) and (closed or not apply_ang or complete(outgoing))))
    if not controls_ready:
        st.caption("Enter the known station names, coordinates and any required orientation bearings.")
    try:
        if not controls_ready:
            raise ValueError("Control inputs are not yet complete.")
        if mode == "bearing":
            preview = df.rename(columns={"FROM": "From", "TO": "To"})
            points, issue = preview_rows(preview, start, mode, None, angle_format, angle_direction)
        else:
            preview = df[df["Distance"].notna()].rename(columns={"AT": "From", "TO": "To"})
            initial = angle(orientation, angle_format)
            sign = 1.0 if angle_direction == "clockwise" else -1.0
            if not closed and len(preview):
                initial = (initial + sign * angle(preview.iloc[0]["Angle"], angle_format)) % 360
            preview = preview.copy()
            preview["Angle"] = [angle(v, angle_format) for v in preview["Angle"]]
            points, issue = preview_rows(preview, start, mode, initial, "Decimal degrees", angle_direction)
        if points:
            show_diagram(st, [("Traverse line", points, "#1E88E5")], (end_name, *(end or start)))
        if issue: st.warning(issue)
    except (ValueError, TypeError, KeyError) as exc:
        st.caption("Preview: " + str(exc))
    signature = repr((proj_name, proj_date, proj_inst, proj_obs, kind, mode, angle_format, angle_direction, start, end, start_name, end_name, orientation, apply_ang, outgoing, df.to_json(orient="split")))
    if st.button("🚀 Run 2D Bowditch Adjustment", type="primary", use_container_width=True, key="tr2_run", disabled=df.empty or not controls_ready):
        try:
            r = solve_fieldbook(df, start, end, start_name, end_name, mode, angle_format, orientation, apply_ang, outgoing, angle_direction=angle_direction)
            pdf = make_pdf(r, st.session_state["tr2_proj_meta"])
            st.session_state["tr2_result"] = (signature, r)
            st.session_state["tr2_result_report"] = (pdf, custom_filename_2d or "2D_Traversal_Report")
            st.success("2D Bowditch Adjustment Complete!")
        except (ValueError, TypeError, OverflowError) as exc:
            st.error(str(exc))

    saved = st.session_state.get('tr2_result')
    if not saved or saved[0] != signature:
        if saved:
            st.info('Inputs changed. Run the adjustment again to update results and report.')
        return

    r = saved[1]

    # --- Adjustment Statistical Summary ---
    st.markdown("---")
    st.subheader("📊 Adjustment Closure & Statistical Summary")
    dir_label = "Clockwise" if r.get("angle_direction", "clockwise") == "clockwise" else "Counter-Clockwise"
    st.caption(
        f"Method: Bowditch (Compass Rule) | Type: {'Closed Loop' if r['closed'] else 'Link'} | "
        f"Mode: {r['mode'].title()} (DDD.MMSS{', ' + dir_label if r['mode'] == 'angle' else ''}) | "
        f"Remaining Misclosure: {r['remaining']:.6f} m"
    )

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("Total Distance (m)", f"{r['total']:.3f}")
    m2.metric("Linear Misclosure (m)", f"{r['misclosure']:.4f}")
    m3.metric("Relative Precision", f"1:{r['precision']:,.0f}" if math.isfinite(r['precision']) else "Exact")
    m4.metric("Angular Misclosure", f"{r['angular_error']*3600:.2f}\"" if r['angular_error'] is not None else "N/A")
    m5.metric("Diff. Depart (m)", f"{r['fe']:.3f}")
    m6.metric("Diff. Latitude (m)", f"{r['fn']:.3f}")

    with st.expander("📋 Full Closure & Parameter Summary Table", expanded=False):
        st.dataframe(pd.DataFrame(summary(r), columns=['Parameter', 'Result']), use_container_width=True, hide_index=True)

    # --- Side-by-Side Tables ---
    col_tbl1, col_tbl2 = st.columns([1, 1.35])
    with col_tbl1:
        st.subheader("📍 Adjusted Station Coordinates")
        st.dataframe(
            r['stations'],
            use_container_width=True,
            hide_index=True,
            column_config={
                "Easting": st.column_config.NumberColumn("Adjusted Easting (m)", format="%.4f"),
                "Northing": st.column_config.NumberColumn("Adjusted Northing (m)", format="%.4f"),
            }
        )

    with col_tbl2:
        st.subheader("📏 Adjusted Observations & Corrections")
        st.dataframe(
            r['legs'],
            use_container_width=True,
            hide_index=True,
            column_config={
                "Distance (m)": st.column_config.NumberColumn("Distance (m)", format="%.3f"),
                "Depart (m)": st.column_config.NumberColumn("Depart (m)", format="%.3f"),
                "Latitude (m)": st.column_config.NumberColumn("Latitude (m)", format="%.3f"),
                "Correction Dep. (m)": st.column_config.NumberColumn("Correction Dep. (m)", format="%.3f"),
                "Correction Lat. (m)": st.column_config.NumberColumn("Correction Lat. (m)", format="%.3f"),
                "Adj Depart (m)": st.column_config.NumberColumn("Adj Depart (m)", format="%.3f"),
                "Adj Latitude (m)": st.column_config.NumberColumn("Adj Latitude (m)", format="%.3f"),
                "Adj Distance (m)": st.column_config.NumberColumn("Adj Distance (m)", format="%.3f"),
            }
        )

    st.subheader("🗺️ Traverse Network Diagram")
    show_diagram(st, result_series(r))

    st.markdown("---")

    # --- Download Official PDF Report Button ---
    pdf_bytes_2d, report_name = st.session_state["tr2_result_report"]
    st.session_state["_tr2_output_shown"] = True
    st.download_button(
        label="📄 Download Official PDF Report with Header",
        data=pdf_bytes_2d,
        file_name=f"{report_name}.pdf",
        mime="application/pdf",
        use_container_width=True,
        key="tr2_pdf"
    )


def render_traverse():
    import streamlit as st
    st.session_state["_tr2_output_shown"] = False
    try:
        _render_traverse()
    finally:
        saved = st.session_state.get("tr2_result")
        report = st.session_state.get("tr2_result_report")
        if saved and report and not st.session_state.get("_tr2_output_shown"):
            st.subheader("Last completed traverse adjustment")
            st.info("Saved result; it may not match current inputs. Recalculate if inputs changed.")
            st.dataframe(saved[1]["stations"], use_container_width=True, hide_index=True)
            st.download_button("Download saved PDF report", report[0], report[1] + ".pdf",
                               mime="application/pdf", key="tr2_saved_pdf")
