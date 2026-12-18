"""Drop-in Streamlit GNSS workspace for GEOADJUST."""
import hashlib
import io
import json
import zipfile
from itertools import combinations
from xml.sax.saxutils import escape
import numpy as np
import pandas as pd
import streamlit as st
from network_3d import COLS, normalize_baselines, station_names, loop_closures, adjust_3d_network
from rinex_processor import file_bytes, inspect_rinex, process_pairs, executable

def digest(*things):
    h=hashlib.sha256()
    for t in things:
        if not isinstance(t,bytes): t=str(t).encode()
        h.update(len(t).to_bytes(8,"big")); h.update(t)
    return h.hexdigest()

def excel_bytes(tables):
    buf=io.BytesIO()
    with pd.ExcelWriter(buf,engine="openpyxl") as w:
        for name,df in tables.items():
            safe=df.copy()
            for col in safe.select_dtypes(include=["object","string"]).columns:
                safe[col]=safe[col].map(lambda x: "'"+x if isinstance(x,str) and x.startswith(("=","+","-","@")) else x)
            safe.to_excel(w,sheet_name=name[:31],index=(name=="Coordinate covariance"))
    return buf.getvalue()

def pdf_bytes(title,meta,result,baselines,qc):
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, LongTable, TableStyle
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    buf=io.BytesIO(); doc=SimpleDocTemplate(buf,pagesize=landscape(A4),leftMargin=25,rightMargin=25,topMargin=25,bottomMargin=25)
    styles=getSampleStyleSheet(); story=[Paragraph(escape(title),styles["Title"])]
    for k,v in meta.items(): story.append(Paragraph(escape(f"{k}: {v}"),styles["Normal"]))
    story.append(Paragraph("Covariances are a priori, conditioned on hard-fixed controls. Cross-baseline correlations are assumed zero. Statistical tests are conditional on this assumption.",styles["Normal"]))
    def table(name,df):
        if df.empty: return
        story.extend([Spacer(1,12),Paragraph(escape(name),styles["Heading2"])])
        def val(x):
            if pd.isna(x): return "—"
            return f"{x:.6g}" if isinstance(x,(float,np.floating)) else str(x)
        data=[[Paragraph(escape(str(c)),styles["BodyText"]) for c in df.columns]]
        data += [[Paragraph(escape(val(x)),styles["BodyText"]) for x in r] for r in df.itertuples(index=False,name=None)]
        t=LongTable(data,repeatRows=1,colWidths=[doc.width/len(df.columns)]*len(df.columns))
        t.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#dce8ef")),("GRID",(0,0),(-1,-1),.35,colors.lightgrey),("VALIGN",(0,0),(-1,-1),"TOP")]))
        story.append(t)
    table("Adjustment statistics",pd.DataFrame(list(result["stats"].items()),columns=["Statistic","Value"]))
    table("Adjusted coordinates (ECEF)",result["stations"][["Station","X (m)","Y (m)","Z (m)","Status"]].round(4).astype({"X (m)":str,"Y (m)":str,"Z (m)":str}))
    table("Geodetic coordinates",result["stations"][["Station","Latitude (deg)","Longitude (deg)","Ellipsoidal h (m)"]].round(9).astype(str))
    table("Precision and horizontal confidence ellipse",result["stations"][["Station","sE (mm)","sN (mm)","sU (mm)","Ellipse major (mm)","Ellipse minor (mm)","Ellipse azimuth (deg)"]])
    table("Residuals (observed baseline corrections)",result["residuals"][["From","To","Length (m)","vX (mm)","vY (mm)","vZ (mm)"]])
    table("Loop closures",result["loops"])
    table("Baseline processing QC",qc[[k for k in ["From","To","Result","Quality","Satellites","Ratio","Max XYZ SD (m)","Reason"] if k in qc.columns]])
    doc.build(story); return buf.getvalue()

def plot_network(coords,df):
    import plotly.graph_objects as go
    fig=go.Figure(); xyz=coords.set_index("Station")
    x=[]; y=[]; z=[]
    origin=coords[["X (m)","Y (m)","Z (m)"]].iloc[0].to_numpy()
    for _,r in df.iterrows():
        a=xyz.loc[r["From"],["X (m)","Y (m)","Z (m)"]].to_numpy(float)-origin
        b=xyz.loc[r["To"],["X (m)","Y (m)","Z (m)"]].to_numpy(float)-origin
        x += [a[0],b[0],None]; y += [a[1],b[1],None]; z += [a[2],b[2],None]
    fig.add_scatter3d(x=x,y=y,z=z,mode="lines",name="Baselines",line=dict(color="#7894ab",width=4))
    for status,group in coords.groupby("Status"):
        p=group[["X (m)","Y (m)","Z (m)"]].to_numpy()-origin
        fig.add_scatter3d(x=p[:,0],y=p[:,1],z=p[:,2],text=group["Station"],mode="markers+text",name=status,
                          marker=dict(size=6,color="#ef9a45" if status=="Fixed" else "#2f91c6"))
    fig.update_layout(scene=dict(xaxis_title="Relative X (m)",yaxis_title="Relative Y (m)",zaxis_title="Relative Z (m)",aspectmode="data"),height=500,margin=dict(l=0,r=0,t=10,b=0))
    st.plotly_chart(fig,use_container_width=True)

def render_gnss(observer=""):
    st.header("3D GNSS Processing & Network Adjustment")
    st.caption("Relative static carrier-phase baseline processing • ECEF weighted least squares")
    c1,c2,c3=st.columns(3)
    project=c1.text_input("Project name","3D GNSS Control Network",key="g3_project")
    date=c2.date_input("Survey date",key="g3_date")
    frame=c3.text_input("Reference frame / epoch","WGS 84 / specify epoch",key="g3_frame")
    mode=st.radio("Input method",["Import baseline CSV / Excel","Process RINEX observation + navigation"],horizontal=True,key="g3_mode")
    df=None; qc=pd.DataFrame(); logs={}; source_sig=""
    approximate={}
    if mode.startswith("Import"):
        st.subheader("1 · Import baseline vectors")
        st.caption("dX,dY,dZ = TO minus FROM (m); six covariance elements in m². Headers CXX / Var_X / Var_dX are accepted.")
        template=pd.DataFrame([["A","B",100.,200.,10.,.0001,0,0,.0001,0,.0001]],columns=COLS)
        st.download_button("CSV input template",template.to_csv(index=False),"baseline_template.csv",key="g3_template")
        f=st.file_uploader("Baseline file",type=["csv","xlsx"],key="g3_baseline")
        header=st.checkbox("File has column headers",True,key="g3_header")
        direction=st.radio("First columns",["From, To","To, From"],horizontal=True,key="g3_direction",disabled=header)
        if f:
            try:
                raw=f.getvalue()
                read=pd.read_excel if f.name.lower().endswith(".xlsx") else pd.read_csv
                imported=read(io.BytesIO(raw),header=0 if header else None,dtype=str)
                df=normalize_baselines(imported,header,direction=="From, To")
                source_sig=digest(raw,header,direction)
            except Exception as e: st.error(str(e))
    else:
        st.subheader("1 · Import observation sessions")
        if executable(): st.success("RTKLIB rnx2rtkp detected")
        else: st.warning("RTKLIB executable not detected. Install it on the Streamlit server; CSV/Excel mode remains available.")
        c1,c2=st.columns(2)
        obs=c1.file_uploader("RINEX observation files (2 or more)",accept_multiple_files=True,key="g3_obs")
        nav=c2.file_uploader("RINEX navigation files",accept_multiple_files=True,key="g3_nav")
        cal=st.file_uploader("Optional receiver antenna calibration (ANTEX)",type=["atx"],key="g3_atx")
        st.caption("Uncompressed RINEX 2/3 and gzip supported. Decompress compact/Hatanaka files first. Each observation file is a session; select overlapping sessions at different stations.")
        if obs and nav:
            try:
                if not 2<=len(obs)<=20 or len(nav)>20: raise ValueError("Upload 2–20 observations and up to 20 NAV files")
                if sum(f.size for f in obs+nav)>300*1024*1024: raise ValueError("Combined uploaded size exceeds 300 MiB.")
                ob=[file_bytes(f) for f in obs]; nb=[file_bytes(f) for f in nav]
                if sum(map(len,ob+nb))>300*1024*1024: raise ValueError("Combined decompressed size exceeds 300 MiB.")
                info=pd.DataFrame([inspect_rinex(r,f.name,"obs") for r,f in zip(ob,obs)])
                for r,f in zip(nb,nav): inspect_rinex(r,f.name,"nav")
                file_sig=digest(*ob,*nb,*[f.name for f in obs+nav])
                st.subheader("2 · Station / session manager")
                st.warning("Header XYZ is approximate. Enter known marker coordinates where available. Verify antenna offsets (East/North/Up) in metres; offsets are monument to antenna reference point.")
                session=st.data_editor(info,key="g3_sessions_"+file_sig[:16],hide_index=True,disabled=["Filename","Version","Start","End"],use_container_width=True)
                session["Station"]=session["Station"].astype(str).str.strip()
                if (session["Station"]=="").any() or session["Station"].isna().any(): raise ValueError("Enter all station names")
                for _,s in session.iterrows():
                    xyz=s[["X","Y","Z"]].to_numpy(float)
                    if np.isfinite(xyz).all() and 6e6<np.linalg.norm(xyz)<7e6: approximate[s["Station"]]=xyz
                pairs=[(a,b) for a,b in combinations(range(len(session)),2) if session.iloc[a]["Station"]!=session.iloc[b]["Station"]]
                if not pairs: raise ValueError("At least two different station IDs required")
                labels={f"{a+1}: {session.iloc[a]['Station']} → {b+1}: {session.iloc[b]['Station']}":(a,b) for a,b in pairs}
                choice=st.multiselect("Session pairs to process (first is base)",list(labels),default=list(labels)[:min(10,len(labels))],key="g3_pairs_"+digest(tuple(labels))[:12])
                st.subheader("3 · Relative static processing settings")
                a,b,c=st.columns(3)
                freq=a.selectbox("Frequencies",[1,2,3],index=1,key="g3_freq")
                mask=b.number_input("Elevation mask (deg)",5,45,15,key="g3_mask")
                systems=c.multiselect("Constellations",["GPS","GLONASS","Galileo","BeiDou","QZSS"],default=["GPS"],key="g3_systems")
                a,b,c=st.columns(3)
                ratio=a.number_input("Minimum ambiguity ratio",1.,10.,3.,.1,key="g3_ratio")
                sat=b.number_input("Minimum satellites",4,40,5,key="g3_sat")
                sd=c.number_input("Maximum XYZ standard deviation (m)",.001,2.,.10,.001,format="%.3f",key="g3_sd")
                allow=st.checkbox("Allow float solutions (lower confidence)",False,key="g3_float")
                st.caption("Static or rapid-static sessions use the same relative static solver. Forward/backward combined, broadcast ephemeris. Rapid-static performance depends on observation quality and duration.")
                if not cal: st.warning("No ANTEX provided: antenna offsets are applied, but receiver phase-centre variations are not calibrated.")
                settings={"freq_num":freq,"frequency":{1:"l1",2:"l1+l2",3:"l1+l2+l5"}[freq],
                          "elevation":mask,"navsys":sum({"GPS":1,"GLONASS":4,"Galileo":8,"BeiDou":32,"QZSS":16}[s] for s in systems),
                          "ratio":ratio,"min_sat":sat,"max_std":sd,"float":allow}
                atx=cal.getvalue() if cal else None
                source_sig=digest(file_sig,session.to_csv(index=False),choice,json.dumps(settings),atx or b"")
                if st.button("Process selected baselines",key="g3_run",type="primary",disabled=not executable() or not choice or not systems or len(choice)>30):
                    st.session_state.pop("g3_processed",None)
                    bar=st.progress(0.0)
                    with st.spinner("Running RTKLIB static processing"):
                        result=process_pairs(ob,nb,session,[labels[x] for x in choice],settings,bar.progress,atx)
                    st.session_state["g3_processed"]=(source_sig,result)
                if len(choice)>30: st.error("Select at most 30 pairs per batch.")
                if st.session_state.get("g3_processed",(None,))[0]==source_sig:
                    df,qc,logs=st.session_state["g3_processed"][1]
                    st.subheader("4 · Processing results and quality control")
                    st.dataframe(qc,hide_index=True,use_container_width=True)
                    z=io.BytesIO()
                    with zipfile.ZipFile(z,"w",zipfile.ZIP_DEFLATED) as archive:
                        for name,content in logs.items(): archive.writestr(name,content)
                    st.download_button("Download processing logs and POS files",z.getvalue(),"GNSS_processing_logs.zip",key="g3_logs")
                    if df.empty: st.error("No accepted baselines. Review QC and logs."); df=None
                elif "g3_processed" in st.session_state: st.info("Input/settings changed. Reprocess to obtain current results.")
            except Exception as e: st.error(f"RINEX: {e}")
    if df is None or df.empty: return
    st.subheader("Baseline vector review")
    st.dataframe(df,hide_index=True,use_container_width=True)
    st.download_button("Export baseline CSV",df.to_csv(index=False),"GNSS_baselines.csv",key="g3_export_bl")
    review=df.copy(); review.insert(0,"Use",True)
    selected=st.data_editor(review,key="g3_review_"+source_sig[:16],disabled=COLS,hide_index=True,use_container_width=True)
    active=selected.loc[selected["Use"],COLS].reset_index(drop=True)
    if active.empty: st.info("Select at least one baseline."); return
    loops=loop_closures(active)
    st.subheader("Loop closure")
    if loops.empty: st.info("No redundant loop in selected network.")
    else: st.dataframe(loops,hide_index=True,use_container_width=True)
    st.warning("Adjustment assumes independent baseline covariance blocks. Baselines sharing sessions may be correlated; loop and chi-square results are conditional, not independent proof of accuracy.")
    st.subheader("5 · Fixed controls and network adjustment")
    names=station_names(active)
    coord_type=st.radio("Control coordinate format",["ECEF XYZ (m)","Geodetic latitude / longitude / ellipsoidal h"],horizontal=True,key="g3_coord_type")
    from pyproj import Transformer
    geo=Transformer.from_crs(4978,4979,always_xy=True)
    ecef=Transformer.from_crs(4979,4978,always_xy=True)
    cc=["X","Y","Z"] if coord_type.startswith("ECEF") else ["Latitude","Longitude","Height"]
    control_rows=[]
    for n in names:
        v=approximate.get(n,[np.nan]*3)
        if cc[0]=="Latitude" and np.isfinite(v).all():
            lon,lat,h=geo.transform(*v); v=[lat,lon,h]
        control_rows.append({"Station":n,"Fixed":False,**dict(zip(cc,v))})
    ctr=st.data_editor(pd.DataFrame(control_rows),key="g3_controls_"+digest(source_sig,names,coord_type)[:16],
                       disabled=["Station"],hide_index=True,use_container_width=True)
    st.caption("Mark only independently known control coordinates as fixed. One fixed station = minimum constraint for ECEF vectors; multiple = constrained. Geodetic input uses WGS84 ellipsoid (no datum/epoch transformation).")
    conf=st.selectbox("Confidence level",[.90,.95,.99],index=1,format_func=lambda x:f"{x:.0%}",key="g3_conf")
    confirmed=st.checkbox("I verified control coordinates, reference frame and covariance assumptions.",key="g3_confirm_"+digest(ctr.to_csv(index=False),frame,active.to_csv(index=False),source_sig)[:16])
    adj_sig=digest(source_sig,active.to_csv(index=False),ctr.to_csv(index=False),conf,frame)
    if st.button("Run 3D least-squares adjustment",key="g3_adjust",type="primary",disabled=not confirmed):
        st.session_state.pop("g3_adjusted",None)
        try:
            fixed={}
            for _,r in ctr[ctr["Fixed"]].iterrows():
                v=r[cc].to_numpy(float)
                if cc[0]=="Latitude":
                    lat,lon,h=v
                    if not -90<=lat<=90 or not -180<=lon<=180: raise ValueError("Invalid latitude/longitude")
                    v=ecef.transform(lon,lat,h)
                fixed[r["Station"]]=v
            st.session_state["g3_adjusted"]=(adj_sig,adjust_3d_network(active,fixed,conf))
        except Exception as e: st.error(f"Adjustment failed: {e}")
    if st.session_state.get("g3_adjusted",(None,))[0]!=adj_sig: return
    r=st.session_state["g3_adjusted"][1]; s=r["stats"]
    st.subheader("6 · Adjusted network and reports")
    a,b,c,d=st.columns(4)
    a.metric("Stations",s["Stations"]); b.metric("DOF",s["Degrees of freedom"])
    c.metric("Variance factor",f"{s['Variance factor']:.4f}" if s["Degrees of freedom"] else "N/A")
    d.metric("Chi-square",s["Chi-square"])
    if s["Chi-square"]=="Failed": st.warning("Global test failed; review residuals, weights and control consistency before use.")
    st.caption("Reported coordinate precision and confidence ellipses are a priori, not variance-factor rescaled. Fixed controls are treated as exact.")
    st.dataframe(r["stations"],hide_index=True,use_container_width=True)
    plot_network(r["stations"],active)
    with st.expander("Residuals and standardized residuals",expanded=True): st.dataframe(r["residuals"],hide_index=True,use_container_width=True)
    with st.expander("Statistics"): st.dataframe(pd.DataFrame(list(s.items()),columns=["Statistic","Value"]),hide_index=True)
    metadata={"Project":project,"Date":str(date),"Observer":observer,"Reference frame / epoch":frame,"Input method":mode}
    tables={"Project":pd.DataFrame(list(metadata.items()),columns=["Field","Value"]),"Input baselines":active,"Adjusted coordinates":r["stations"],
            "Residuals":r["residuals"],"Loop closures":r["loops"],"Statistics":pd.DataFrame(list(s.items()),columns=["Statistic","Value"]),
            "Coordinate covariance":r["coordinate_covariance"],"Processing QC":qc}
    a,b,c=st.columns(3)
    a.download_button("Excel report",excel_bytes(tables),"GNSS_adjustment.xlsx",key="g3_xlsx")
    b.download_button("Coordinate CSV",r["stations"].to_csv(index=False),"GNSS_adjusted_coordinates.csv",key="g3_coordcsv")
    c.download_button("PDF report",pdf_bytes("GEOADJUST | GNSS Adjustment Report",metadata,r,active,qc),"GNSS_adjustment.pdf",key="g3_pdf")
