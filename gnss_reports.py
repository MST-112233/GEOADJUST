"""Compact, original GEOADJUST reports. No proprietary layout reproduction."""
import io, re, zipfile
from datetime import datetime, timezone
from xml.sax.saxutils import escape
import pandas as pd
import numpy as np
from network_3d import covariance, COLS
from gnss_sessions import to_llh

def safe_cell(value):
    """Prevent spreadsheet formula injection and strip illegal XML control characters."""
    if not isinstance(value,str): return value
    x=re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]"," ",value)
    if x.lstrip().startswith(("=","+","-","@")): x="'"+x
    return x

def csv_bytes(df):
    safe=df.copy()
    for col in safe.select_dtypes(include=["object","string"]).columns:
        safe[col]=safe[col].map(safe_cell)
    return safe.to_csv(index=False).encode("utf-8-sig")

def excel_bytes(tables):
    buf=io.BytesIO()
    with pd.ExcelWriter(buf,engine="openpyxl") as w:
        for name,df in tables.items():
            safe=df.copy()
            for col in safe.select_dtypes(include=["object","string"]).columns:
                safe[col]=safe[col].map(safe_cell)
            safe.to_excel(w,sheet_name=name[:31],index=name=="Coordinate covariance")
            ws=w.sheets[name[:31]]; ws.freeze_panes="A2"; ws.auto_filter.ref=ws.dimensions
            from openpyxl.utils import get_column_letter
            for j,col in enumerate(safe.columns,1):
                ws.column_dimensions[get_column_letter(j+(name=="Coordinate covariance"))].width=min(38,max(12,len(str(col))+2,*(len(str(x))+2 for x in safe[col].head(150))))
    return buf.getvalue()

def vector_summary(baselines,qc,stations):
    from pyproj import Geod
    g=Geod(ellps="WGS84")
    rows=[]
    for _,r in baselines.iterrows():
        q=qc[qc["ID"]==r["ID"]].iloc[0]
        a=stations.iloc[int(q["Base occupation"])-1][["X","Y","Z"]].to_numpy(float)
        b=a+r[COLS[2:5]].to_numpy(float)
        lat,lon,h=to_llh(a); lat2,lon2,h2=to_llh(b)
        p,l=np.radians([lat,lon])
        R=np.array([[-np.sin(l),np.cos(l),0],[-np.sin(p)*np.cos(l),-np.sin(p)*np.sin(l),np.cos(p)],[np.cos(p)*np.cos(l),np.cos(p)*np.sin(l),np.sin(p)]])
        C=R@covariance(r)@R.T
        az,_,dist=g.inv(lon,lat,lon2,lat2)
        rows.append({"ID":r["ID"],"Session":r["Session"],"From":r["From"],"To":r["To"],"Solution":q["Quality"],
                     "H SD (m)":np.sqrt(max(0,C[0,0]+C[1,1])),"V SD (m)":np.sqrt(max(0,C[2,2])),
                     "Azimuth (deg)":az%360,"Ellipsoid distance (m)":dist,"Delta h (m)":h2-h,"Ratio":q["Ratio"],"Satellites":q["Satellites"]})
    return pd.DataFrame(rows)

def metadata_table(meta): return pd.DataFrame(list(meta.items()),columns=["Field","Value"])

def pdf_report(title,meta,sections,notes=()):
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,LongTable,TableStyle,KeepTogether
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4,landscape
    from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
    from reportlab.lib.enums import TA_LEFT
    buf=io.BytesIO()
    doc=SimpleDocTemplate(buf,pagesize=landscape(A4),leftMargin=32,rightMargin=32,topMargin=35,bottomMargin=39,title=title)
    style=getSampleStyleSheet()
    heading=ParagraphStyle("GHeading",parent=style["Heading2"],fontSize=13,textColor=colors.HexColor("#124E61"),spaceBefore=14,spaceAfter=6,keepWithNext=True)
    body=ParagraphStyle("GBody",parent=style["BodyText"],fontSize=9,leading=12,spaceAfter=5)
    cell=ParagraphStyle("GCell",parent=body,fontSize=8,leading=10,spaceAfter=0)
    header=ParagraphStyle("GHeader",parent=cell,textColor=colors.white,fontName="Helvetica-Bold")
    title_style=ParagraphStyle("GTitle",parent=style["Title"],fontSize=21,leading=24,alignment=TA_LEFT,textColor=colors.HexColor("#123A50"),spaceAfter=14)
    story=[Paragraph(escape(title),title_style)]
    def fmt(x,col=""):
        if pd.isna(x): return "N/A"
        if isinstance(x,(float,np.floating)):
            if "Latitude" in col or "Longitude" in col: return f"{x:.9f}"
            if "Var_" in col or "Cov_" in col: return f"{x:.6e}"
            return f"{x:.4f}" if abs(x)<1e7 else f"{x:.6g}"
        # Avoid a single unbounded solver diagnostic making the entire PDF fail.
        val=re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]"," ",str(x))
        return val if len(val)<=320 else val[:292]+" ... [see QC CSV / logs]"
    def add_table(name,df):
        if df is None or df.empty: return
        story.append(Paragraph(escape(name),heading))
        if len(df.columns)>15: raise ValueError("Report table has too many columns; use separate sections")
        data=[[Paragraph(escape(str(c)),header) for c in df.columns]]
        data += [[Paragraph(escape(fmt(v,str(c))),cell) for c,v in zip(df.columns,r)] for r in df.itertuples(index=False,name=None)]
        from reportlab.pdfbase.pdfmetrics import stringWidth
        weights=[]
        for c in df.columns:
            samples=[fmt(x,str(c)) for x in df[c].head(100)]
            measured=max([stringWidth(str(c),"Helvetica-Bold",8)]+[stringWidth(x,"Helvetica",8) for x in samples])
            weights.append(min(205,max(36,measured+14)))
        # Reserve room for IDs, then distribute across text and numeric columns.
        widths=[doc.width*w/sum(weights) for w in weights]
        if "ID" in df.columns and len(df.columns)>8:
            j=list(df.columns).index("ID"); need=max(0,61-widths[j])
            if need:
                total_other=doc.width-widths[j]
                widths=[w*(1-need/total_other) if i!=j else w+need for i,w in enumerate(widths)]
        t=LongTable(data,repeatRows=1,colWidths=widths,splitInRow=1)
        t.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#185A70")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#EEF5F7")]),("VALIGN",(0,0),(-1,-1),"TOP"),("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4),("LINEBELOW",(0,0),(-1,0),.6,colors.HexColor("#185A70"))]))
        story.append(t)
    pairs=list(meta.items())
    meta_rows=[]
    for i in range(0,len(pairs),2):
        k,v=pairs[i]; k2,v2=pairs[i+1] if i+1<len(pairs) else ("","")
        meta_rows.append([k,v,k2,v2])
    add_table("Project information",pd.DataFrame(meta_rows,columns=["Field","Value","Parameter","Setting"]))
    for note in notes: story.append(Paragraph(escape(note),body))
    for name,df in sections: add_table(name,df)
    def footer(canvas,doc):
        canvas.setStrokeColor(colors.HexColor("#C8DCE4")); canvas.line(32,29,doc.pagesize[0]-32,29)
        canvas.setFillColor(colors.HexColor("#465E69")); canvas.setFont("Helvetica",8)
        canvas.drawString(32,17,"GEOADJUST  |  GNSS survey quality report")
        canvas.drawRightString(doc.pagesize[0]-32,17,f"Page {doc.page}")
    doc.build(story,onFirstPage=footer,onLaterPages=footer)
    return buf.getvalue()

def processing_sections(baselines,qc,stations,summary):
    accepted=int((qc["Result"]=="Accepted").sum()); rejected=int((qc["Result"]=="Rejected").sum()); unavailable=len(qc)-accepted-rejected
    occ=stations.copy()
    return [
        ("Processing overview",pd.DataFrame([{"Requested":len(qc),"Attempted":accepted+rejected,"Accepted":accepted,"Rejected":rejected,"Not processed":unavailable,
                 "Fixed":int((qc.get("Quality",pd.Series(dtype=str))=="Fixed").sum()),"Float":int((qc.get("Quality",pd.Series(dtype=str))=="Float").sum())}])),
        ("Accepted baselines - local precision (1 sigma)",summary.rename(columns={"Satellites":"Sats","Ellipsoid distance (m)":"Ellip. dist. (m)","Azimuth (deg)":"Az. (deg)"})),
        ("Quality decisions",qc.reindex(columns=["ID","Session","From","To","Result","Quality","Ratio","Satellites","Max XYZ SD (m)","Epoch GPST","Reason"])),
        ("Baseline occupation links",qc.reindex(columns=["ID","Session","Base occupation","Rover occupation","Input overlap (min)","Base observation","Rover observation"]).rename(columns={"Base occupation":"Base occ.","Rover occupation":"Rover occ."})),
        ("Occupation details",occ.reindex(columns=["Occupation","Station","Filename","Receiver","Antenna","Start","Latitude","Longitude","Height"])),
        ("Antenna height and calibration",occ.reindex(columns=["Occupation","Station","Antenna","Method","Measured (m)","Header ARP (m)","ARP (m)","Up","Calibration"]).rename(columns={"Occupation":"Occ.","Up":"Solver Up (m)","East":"East (m)","North":"North (m)"})),
        ("Observed vectors (m) and covariance components (m²)",baselines.reindex(columns=["ID","dX","dY","dZ","Var_dX","Cov_dXdY","Cov_dXdZ","Var_dY","Cov_dYdZ","Var_dZ"])),
    ]

def adjustment_sections(result,active,controls):
    stations=result["stations"]; residuals=result["residuals"].copy()
    for c in ["ID","Session"]:
        if c in active: residuals.insert(0,c,active[c].to_numpy())
    stats=result["stats"]
    controls=controls.copy()
    controls["Held fixed"]=controls["Station"].isin(set(stations.loc[stations["Status"]=="Fixed","Station"]))
    return [("Network summary",pd.DataFrame([{k:stats[k] for k in ["Baselines","Stations","Fixed stations","Unknown parameters","Degrees of freedom"]}])),
        ("Global chi-square test",pd.DataFrame([{k:stats[k] for k in ["vTPv","Variance factor","Chi-square lower","Chi-square upper","Chi-square","Confidence"]}])),
        ("Fixed control selection",controls),
        ("Adjusted coordinates (decimal degrees / ellipsoidal metres)",stations[["Station","Status","Latitude (deg)","Longitude (deg)","Ellipsoidal h (m)"]]),
        ("Adjusted coordinates (ECEF metres)",stations[["Station","X (m)","Y (m)","Z (m)"]]),
        ("Coordinate precision and confidence ellipse (mm)",stations[["Station","sE (mm)","sN (mm)","sU (mm)","Ellipse major (mm)","Ellipse minor (mm)","Ellipse azimuth (deg)"]]),
        ("Observed vector corrections",residuals.reindex(columns=[c for c in ["ID","Session","From","To","Length (m)","vX (mm)","vY (mm)","vZ (mm)","Standardized vX","Standardized vY","Standardized vZ"] if c in residuals])),
        ("Loop closures",result["loops"])]


def processing_artifacts(meta,baselines,qc,logs,stations,signature=""):
    """Build a completed-run snapshot. Each exporter is isolated: PDF failure
    cannot suppress Excel, QC CSV, baseline CSV, or the raw solver files."""
    meta=dict(meta)
    meta["Completed (UTC)"]=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    qc=qc.copy(); baselines=baselines.copy(); stations=stations.copy()
    files={};errors={}
    mandatory_cols=["ID","Session","From","To","Result","Quality","Ratio","Satellites","Max XYZ SD (m)","Reason"]
    for c in mandatory_cols:
        if c not in qc: qc[c]=pd.Series(index=qc.index,dtype=object)
    result=qc["Result"]
    counts={"Requested":len(qc),"Accepted":int((result=="Accepted").sum()),"Rejected":int((result=="Rejected").sum()),
            "Not processed":int((result=="Not processed").sum())}
    def export(name,fn):
        try: files[name]=fn()
        except Exception as e: errors[name]=f"{type(e).__name__}: {str(e)[:500]}"
    export("qc_csv",lambda:csv_bytes(qc))
    export("vectors_csv",lambda:csv_bytes(baselines))
    def log_bytes():
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as arc:
            for name,content in logs.items(): arc.writestr(name,content)
            arc.writestr("processing_qc.csv",files.get("qc_csv",b""))
            arc.writestr("baseline_vectors.csv",files.get("vectors_csv",b""))
        return buf.getvalue()
    export("logs",log_bytes)
    try: summary=vector_summary(baselines,qc,stations)
    except Exception as e:
        summary=pd.DataFrame()
        errors["summary"]=f"{type(e).__name__}: {str(e)[:500]}"
    tables={"Project":metadata_table(meta),"Summary":summary,"Processing QC":qc,"Vectors":baselines,
            "Occupations":stations.drop(columns=["X","Y","Z"],errors="ignore")}
    export("excel",lambda:excel_bytes(tables))
    notes=["Coordinates are marker coordinates; WGS84 ellipsoid, no datum or epoch transformation.",
           "Baseline pairs are processed individually. Shared occupation data may be correlated.",
           "H SD and V SD are one-sigma formal standard deviations. Nominal antenna geometry does not provide PCV.",
           "Long diagnostic messages may be shortened in the PDF. Full messages are available in the QC CSV and solver logs."]
    if "summary" in errors: notes.append("Derived precision summary could not be generated; raw vectors and QC are retained.")
    try:
        sections=processing_sections(baselines,qc,stations,summary)
        files["pdf"]=pdf_report("GNSS baseline processing report",meta,sections,notes)
    except Exception as e:
        errors["pdf_detail"]=f"{type(e).__name__}: {str(e)[:500]}"
        # A compact, truthful fallback retains the key quality decisions.
        try:
            compact=[("Processing overview",pd.DataFrame([counts])),
                     ("Quality decisions",qc.reindex(columns=["ID","Session","From","To","Result","Reason"])),
                     ("Baseline vectors (m)",baselines.reindex(columns=["ID","From","To","dX","dY","dZ"]))]
            files["pdf"]=pdf_report("GNSS baseline processing report - compact",meta,compact,
                                    notes+["Detailed PDF layout failed. This compact report contains the actual results; download the full Excel/QC CSV for all details."])
        except Exception as e2: errors["pdf"]=f"{type(e2).__name__}: {str(e2)[:500]}"
    return {"signature":signature,"meta":meta,"counts":counts,"summary":summary,"qc":qc,"files":files,"errors":errors}
