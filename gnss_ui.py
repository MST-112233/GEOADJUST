"""GEOADJUST GNSS workspace; import this module from the existing app.py."""
import hashlib, io, json, threading, time, uuid
import numpy as np
import pandas as pd
import streamlit as st
from input_fields import complete, number_example
from workspace_state import saved_uploader, saved_editor, saved_choice, clear_controls, forget
from network_3d import COLS, normalize_baselines, station_names, loop_closures, adjust_3d_network
from rinex_processor import file_bytes, inspect_rinex, process_pairs, executable
from gnss_sessions import (to_xyz,to_llh,baseline_catalog,resolve_baselines,UNAVAILABLE,session_options,
                           control_defaults,fixed_controls,dms_table,decimal_table,decimal_to_dms)
from gnss_constraints import constraint_checks,vertical_blocks
from gnss_antenna import (METHODS,HEADER_METHOD,MOUNT_METHOD,PHASE_METHOD,SPECIAL_METHODS,GEOMETRY_COLUMNS,OPTIONAL_COLUMNS,load_catalog,download_catalog,
                          parse_atx,select_model,geometry_for,read_geometry,identify_uploaded_atx,reduce_height,pair_antex)
from gnss_reports import metadata_table,processing_artifacts,adjustment_artifacts

USER_METHODS=[m for m in METHODS if m!=HEADER_METHOD]

DEFAULT_AMBIGUITY_RATIO=3.0

NOTES=["Coordinates are marker coordinates. Latitude/longitude are decimal degrees; height is ellipsoidal metres. WGS84 ellipsoid conversion only; no datum or epoch transformation.",
       "Baseline covariance blocks are treated as independent. Baselines sharing occupations may be correlated; precision, loop closure and global tests are conditional on this assumption.",
       "Fixed controls are hard constraints. Coordinate uncertainty is a priori, conditioned on exact fixed controls; a passed test is not independent proof of accuracy."]

def digest(*things):
    h=hashlib.sha256()
    for t in things:
        if not isinstance(t,bytes): t=str(t).encode()
        h.update(len(t).to_bytes(8,"big")); h.update(t)
    return h.hexdigest()

@st.cache_resource(show_spinner=False)
def _jobs():
    """Process-wide registry of background processing jobs, keyed by browser session.

    The Tracking tab auto-refreshes the whole script every 10 s, and Streamlit
    aborts a running script on every rerun. Processing therefore runs in a
    background thread that no rerun can interrupt; the UI only reads its state.
    """
    return {}

def discard_job(sid):
    """Detach cleared/expired processing results; a running worker cannot publish again."""
    if sid:
        _jobs().pop(sid, None)

def _start_job(sid,sig,ob,nb,solver,plans,settings,atx,aliases,proc_meta,precise=None):
    job={"sig":sig,"state":"running","done":0,"total":len(plans),"rows":[],"result":None,
         "report":None,"error":"","started":time.time(),"loaded":False}
    solver=solver.copy()
    def work():
        try:
            def prog(f): job["done"]=int(round(f*len(plans)))
            def part(rows): job["rows"]=list(rows)
            vectors,quality,logs=process_pairs(ob,nb,solver,plans,settings,prog,atx,aliases,part,precise)
            job["result"]=(vectors,quality,logs)
            job["report"]=processing_artifacts(proc_meta,vectors,quality,logs,solver,sig)
            job["state"]="done"
        except Exception as e:
            job["error"]=f"{type(e).__name__}: {e}"
            try:
                if job["rows"]:
                    quality=pd.DataFrame(job["rows"]); vectors=pd.DataFrame(columns=COLS+["ID","Session"]); logs={"error.txt":job["error"]}
                    job["result"]=(vectors,quality,logs)
                    job["report"]=processing_artifacts(proc_meta,vectors,quality,logs,solver,sig)
            except Exception as e2: job["error"]+=f" | report: {type(e2).__name__}: {e2}"
            job["state"]="failed"
        job["finished"]=time.time()
    threading.Thread(target=work,daemon=True,name="geoadjust-rtklib").start()
    _jobs()[sid]=job
    return job

@st.fragment(run_every=2)
def _job_monitor(sid):
    """Live progress. Polls every 2 s and triggers one full rerun when the job ends."""
    from portal_auth import session_authorized
    if not session_authorized(st.session_state.get("app_auth",{})):
        st.rerun(); return
    job=_jobs().get(sid)
    if job is None: return
    if job["state"]!="running":
        st.rerun(); return
    total=max(1,job["total"]); done=job["done"]
    st.progress(min(1.,done/total),text=f"RTKLIB: {done} of {job['total']} s finished · {int(time.time()-job['started'])} s elapsed")
    if job["rows"]:
        st.dataframe(pd.DataFrame(job["rows"]).reindex(columns=["ID","From","To","Result","Reason"]),hide_index=True,use_container_width=True)

@st.cache_data(show_spinner=False,max_entries=24)
def cached_rinex(raw,name,expected): return inspect_rinex(raw,name,expected)

@st.cache_resource(show_spinner=False,ttl=86400)
def antenna_catalog(use_online):
    try:
        models,source=load_catalog()
        if models or not use_online: return models,source
        return download_catalog()
    except Exception as e: return [],f"ANTEX unavailable: {e}"

@st.cache_data(show_spinner=False,max_entries=24)
def uploaded_atx(raw,name): return parse_atx(raw,name)

def coordinate_columns():
    return {"Latitude":st.column_config.TextColumn("Latitude",help="Degrees minutes seconds, e.g. 1 30 00.00000 N"),
            "Longitude":st.column_config.TextColumn("Longitude",help="Degrees minutes seconds, e.g. 103 30 00.00000 E"),
            "Height":st.column_config.NumberColumn("Ellipsoidal h (m)",format="%.4f")}

def map_network(coords,edges,controls=None):
    """Local geographic-coordinate plot, no external tile service."""
    import plotly.graph_objects as go
    from plotly.colors import qualitative
    valid=coords.dropna(subset=["Latitude","Longitude"])
    if valid.empty:
        st.info("Enter station latitude and longitude to display the network.")
        return
    loc=valid.set_index("Station")
    fig=go.Figure()
    edges=edges.copy()
    if "Session" not in edges: edges["Session"]="Imported s"
    for j,(session,g) in enumerate(edges.groupby("Session",sort=True)):
        x=[];y=[];labels=[]
        for _,r in g.iterrows():
            a,b=r["From"],r["To"]
            if a not in loc.index or b not in loc.index: continue
            p,q=loc.loc[a],loc.loc[b]
            x.extend([p["Longitude"],q["Longitude"],None]);y.extend([p["Latitude"],q["Latitude"],None])
            labels.extend([f"{a} → {b}",f"{a} → {b}",None])
        fig.add_trace(go.Scatter(x=x,y=y,mode="lines",name=f"Session {session}" if str(session).isdigit() else str(session),text=labels,hovertemplate="%{text}<extra>%{fullData.name}</extra>",
                                  line=dict(width=3,color=qualitative.Dark24[j%24])))
    fixed=set(controls or [])
    for status,subset in [("Other stations",valid[~valid["Station"].isin(fixed)]),("Selected controls",valid[valid["Station"].isin(fixed)])]:
        if subset.empty: continue
        fig.add_trace(go.Scatter(x=subset["Longitude"],y=subset["Latitude"],text=subset["Station"],mode="markers+text",
                         textposition="top center",name=status,marker=dict(size=11,color="#D97706" if status=="Selected controls" else "#155E75",
                         symbol="diamond" if status=="Selected controls" else "circle",line=dict(width=1,color="white")),
                         customdata=np.array([[decimal_to_dms(r.Latitude,"lat"),decimal_to_dms(r.Longitude,"lon"),r.Height] for r in subset.itertuples()],dtype=object),
                         hovertemplate="%{text}<br>Lat %{customdata[0]}<br>Lon %{customdata[1]}<br>h %{customdata[2]:.3f} m<extra></extra>"))
    scale=max(.05,float(np.cos(np.radians(valid["Latitude"].mean()))))
    fig.update_layout(height=470,margin=dict(l=12,r=12,t=15,b=10),legend=dict(orientation="h"),
                      xaxis=dict(title="Longitude (°)",constrain="domain",tickformat=".5f"),
                      yaxis=dict(title="Latitude (°)",scaleanchor="x",scaleratio=1/scale,tickformat=".5f"),
                      hovermode="closest")
    st.plotly_chart(fig,use_container_width=True)

def first_coords(sessions):
    coords={}
    for _,r in sessions.iterrows():
        v=r[["Latitude","Longitude","Height"]].to_numpy(float)
        if r["Station"] not in coords or not np.isfinite(coords[r["Station"]]).all():
            coords[r["Station"]]=v
    return coords

def control_editor(edges,coords,key,mode_key):
    mode=saved_choice(st.radio, "Adjustment constraint (for the adjusted coordinates)",["Minimum","Maximum"],format_func=lambda x:"Minimum constraint — one fixed station" if x=="Minimum" else "Maximum constraint — multiple fixed stations",
                  horizontal=True,key=mode_key)
    st.caption("Tick the stations to hold fixed in each constraint column. Coordinates read from RINEX are approximate until verified. Select fixed controls explicitly and replace approximate coordinates with independently known values.")
    base=control_defaults(edges,coords)
    base[["Minimum","Maximum"]]=False
    table=saved_editor(st.data_editor, dms_table(base),key=key,hide_index=True,disabled=["Station"],
                         column_config={**coordinate_columns(),
                                        "Minimum":st.column_config.CheckboxColumn("Minimum constraint",help="Fix one station per connected network"),
                                        "Maximum":st.column_config.CheckboxColumn("Maximum constraint",help="Fix several known stations")},use_container_width=True)
    return mode,decimal_table(table)

def choose_model(row,models,key_prefix):
    """Known models need no user action. Unknown or special-method geometry gets
    a single upload control; uploaded data are parsed automatically."""
    name=str(row["Antenna"]); serial=str(row["Antenna serial"]); method=row["Method"]
    if name.strip().upper() in ("UNKNOWN","N/A","UNDEFINED","NOT SPECIFIED"): name=""
    model=select_model(models,name,serial); geometry=geometry_for(name); special={}
    needs_upload=(model is None and geometry is None) or method in SPECIAL_METHODS or (method==PHASE_METHOD and model is not None and "G01" not in model.pco)
    if needs_upload:
        label=f"{row['Station']} — {name or 'Unknown antenna'}"
        files=saved_uploader(st.file_uploader, label+" · upload ATX / CSV",type=["atx","gz","csv"],
                   accept_multiple_files=True,key=key_prefix+"_files",
                   help="For special measurement methods, include a CSV with verified method offset and radius.")
        files=files or []
        atxs=[f for f in files if f.name.lower().endswith((".atx",".gz"))]
        csvs=[f for f in files if f.name.lower().endswith(".csv")]
        if len(atxs)>1 or len(csvs)>1: raise ValueError("Upload at most one ATX and one geometry CSV per occupation")
        if atxs:
            model=identify_uploaded_atx(uploaded_atx(atxs[0].getvalue(),atxs[0].name),name,serial)
            if not name: name=model.name
        if csvs:
            name,geometry,special=read_geometry(csvs[0].getvalue(),name)
        if model is None and geometry is None: raise ValueError("Upload matching ATX or antenna geometry CSV")
    return name,model,geometry,special

def processing_downloads(report,last=False,sig=""):
    """Processing results as a software-style table with Save tick boxes, plus a ZIP
    (PDF + CSV). Data come from a saved run, not from possibly changed form inputs.
    Returns the IDs ticked 'Save' (None when the run is shown read-only)."""
    st.subheader("4. Baseline processing results")
    meta=report["meta"];counts=report["counts"];files=report["files"]
    st.caption(f"{meta.get('Project','GNSS project')} | {meta.get('Completed (UTC)','')} | {meta.get('Workflow','Baseline processing')}")
    if last: st.info("Last completed processing run. This report may not match the current form inputs.")
    else: st.success("Baseline processing finished. Your report is ready to download.")
    for col,(label,value) in zip(st.columns(len(counts)),counts.items()): col.metric(label,value)
    if "zip" in files:
        st.download_button("Download baseline processing results (ZIP: PDF + one CSV)",files["zip"],"GEOADJUST_baseline_processing.zip",
                           mime="application/zip",key="g3_report_zip"+("_last" if last else ""),type="primary")
    if report["errors"]:
        st.warning("Part of the detailed report could not be generated. The ZIP still contains the available results.")
        with st.expander("Report generation diagnostics"):
            for part,msg in report["errors"].items(): st.text(f"{part}: {msg}")
    saved=None
    summary=report["summary"]
    if not summary.empty:
        table=pd.DataFrame({"Save":True,"Observation":summary["Observation"],"Solution type":summary["Solution type"],
                            "Horiz. precision (95%) (m)":summary["Horiz. precision (95%) (m)"],
                            "Vert. precision (95%) (m)":summary["Vert. precision (95%) (m)"],
                            "RMS (m)":summary["RMS (m)"],"Length (m)":summary["Length (m)"],
                            "Acceptance":summary["Acceptance"] if "Acceptance" in summary else ""})
        cfg={c:st.column_config.NumberColumn(c,format="%.3f") for c in ["Horiz. precision (95%) (m)","Vert. precision (95%) (m)","RMS (m)","Length (m)"]}
        if last:
            st.dataframe(table.drop(columns="Save"),hide_index=True,use_container_width=True,column_config=cfg)
        else:
            edited=saved_editor(st.data_editor, table,key="g3_save_"+sig[:16],hide_index=True,disabled=[c for c in table if c!="Save"],
                                  column_config={"Save":st.column_config.CheckboxColumn("Save"),**cfg},use_container_width=True)
            saved=summary.loc[edited["Save"].to_numpy(bool),"ID"].tolist()
            st.caption(f"{len(saved)} observations selected for saving. Only ticked baselines are used in the network adjustment.")
    with st.expander("Quality decisions for every requested baseline",expanded=summary.empty):
        st.dataframe(report["qc"].reindex(columns=["ID","Session","From","To","Result","Quality","Acceptance","Strategy","Ratio","Satellites","Interval (s)","Acceptance note","Reason"]),hide_index=True,use_container_width=True)
    return saved

def direct_adjustment_downloads(art, key_prefix):
    files = art["files"]
    a,b = st.columns(2)
    if "pdf" in files:
        a.download_button("Download PDF report", files["pdf"], "GEOADJUST_3D_adjustment_report.pdf",
                          mime="application/pdf", key=key_prefix+"_pdf", use_container_width=True)
    if "csv" in files:
        b.download_button("Download CSV results", files["csv"], "GEOADJUST_3D_results.csv",
                          mime="text/csv", key=key_prefix+"_csv", use_container_width=True)
    for kind, message in art.get("errors", {}).items():
        st.warning(f"{kind.upper()} report: {message}")

def imported_baseline_adjustment(df, source_sig, meta, context):
    """One direct adjustment using every imported vector and explicit known controls."""
    if df is None or df.empty:
        return
    st.caption(f"{len(df)} baseline vectors imported · {len(station_names(df))} stations")
    st.dataframe(df, hide_index=True, use_container_width=True)
    st.subheader("Known control coordinates")

    coord_fmt = saved_choice(
        st.radio,
        "Control coordinate format",
        ["Latitude, Longitude, Height", "ECEF X, Y, Z (m)"],
        horizontal=True,
        key="g3_direct_coord_fmt",
    )

    names = station_names(df)
    conf = 0.95
    fixed = {}
    controls = None

    if coord_fmt == "Latitude, Longitude, Height":
        st.caption(
            "Tick each independently known station to hold fixed and enter latitude, longitude "
            "and ellipsoidal height. At least one fixed control is required in every connected component."
        )
        base = pd.DataFrame(
            {"Station": names, "Fixed": False, "Latitude": "", "Longitude": "", "Height": np.nan}
        )
        table = saved_editor(
            st.data_editor,
            base,
            key="g3_direct_controls_llh_" + digest(source_sig)[:16],
            hide_index=True,
            disabled=["Station"],
            use_container_width=True,
            column_config={
                **coordinate_columns(),
                "Fixed": st.column_config.CheckboxColumn("Known / fixed"),
            },
        )
        try:
            controls = decimal_table(table)
            fixed = fixed_controls(controls, df, "Fixed")
        except Exception as exc:
            st.info(str(exc))
    else:
        st.caption(
            "Tick each independently known station to hold fixed and enter Earth-centred "
            "Cartesian X, Y, Z coordinates in metres. At least one fixed control is required "
            "in every connected component."
        )
        base = pd.DataFrame(
            {"Station": names, "Fixed": False, "X (m)": np.nan, "Y (m)": np.nan, "Z (m)": np.nan}
        )
        table = saved_editor(
            st.data_editor,
            base,
            key="g3_direct_controls_xyz_" + digest(source_sig)[:16],
            hide_index=True,
            disabled=["Station"],
            use_container_width=True,
            column_config={
                "Fixed": st.column_config.CheckboxColumn("Known / fixed"),
                "X (m)": st.column_config.NumberColumn("X (m)", format="%.4f"),
                "Y (m)": st.column_config.NumberColumn("Y (m)", format="%.4f"),
                "Z (m)": st.column_config.NumberColumn("Z (m)", format="%.4f"),
            },
        )
        try:
            ctrl_rows = []
            for _, row in table.iterrows():
                stn = str(row["Station"]).strip()
                is_fixed = bool(row["Fixed"])
                x, y, z = row["X (m)"], row["Y (m)"], row["Z (m)"]
                if is_fixed:
                    if not all(pd.notna(v) and np.isfinite(float(v)) for v in (x, y, z)):
                        raise ValueError(f"Enter valid numeric X, Y, Z coordinates for fixed station '{stn}'.")
                    xyz = np.array([float(x), float(y), float(z)], dtype=float)
                    if not (6e6 < np.linalg.norm(xyz) < 7e6):
                        raise ValueError(
                            f"Station '{stn}' XYZ coordinates must be valid Earth-centred metres."
                        )
                    fixed[stn] = xyz
                    lat, lon, h = to_llh(xyz)
                    ctrl_rows.append(
                        {"Station": stn, "Fixed": True, "Latitude": lat, "Longitude": lon, "Height": h}
                    )
                else:
                    ctrl_rows.append(
                        {"Station": stn, "Fixed": False, "Latitude": np.nan, "Longitude": np.nan, "Height": np.nan}
                    )
            if not fixed:
                raise ValueError(f"Each connected component requires at least one fixed station: {', '.join(names)}")
            controls = pd.DataFrame(ctrl_rows)
        except Exception as exc:
            st.info(str(exc))

    sig = digest(source_sig, coord_fmt, table.to_csv(index=False), meta, "direct_import_v3")
    if st.button("Run adjustment", type="primary", key="g3_direct_run", disabled=not fixed):
        try:
            result = adjust_3d_network(df, fixed, conf, include_loops=False)
            art = adjustment_artifacts(
                {**meta, "Confidence": "95%", "Workflow": "All imported baseline vectors"},
                result,
                df,
                controls,
                "Known controls",
                None,
                include_loops=False,
            )
            st.session_state["g3_adjusted"] = (sig, result, None, art)
            st.success("Adjustment completed.")
        except Exception as exc:
            st.error(f"Adjustment failed: {exc}")

saved = st.session_state.get("g3_adjusted")
    if saved and saved[0] == sig:
        context["adjustment_shown"] = True
        st.subheader("Adjusted Final Coordinates")
        direct_adjustment_downloads(saved[3], "g3_direct_download")
        st.dataframe(
            saved[1]["stations"][
                ["Station", "Status", "X (m)", "Y (m)", "Z (m)", "Latitude (deg)", "Longitude (deg)", "Ellipsoidal h (m)"]
            ],
            hide_index=True,
            use_container_width=True,
        )

def _render_gnss_workflow(observer="",report_context=None):
    a,b,c=st.columns(3)
    project=a.text_input("Project name",placeholder="e.g. 3D GNSS Control Network",key="g3_project")
    date=b.date_input("Survey date",value=None,key="g3_date")
    frame=c.text_input("Datum (blank = WGS 84)",placeholder="e.g. WGS 84",key="g3_datum") or "WGS 84"
    mode=saved_choice(st.radio, "Input method",["Import baseline CSV / Excel","Process RINEX observation + navigation"],horizontal=True,key="g3_mode")
    meta={"Project":project,"Survey date":str(date) if date is not None else "","Observer":observer,"Datum":frame,"Input method":mode}
    df=None; qc=pd.DataFrame(); source_sig=""; coords={}; constraints=None; occupations=None; save_ids=None; processing_report=None
    if mode.startswith("Import"):
        st.subheader("1. Import baseline vectors")
        st.caption("dX, dY, dZ = TO minus FROM in metres. Covariance elements in m².")
        template=pd.DataFrame([["A","B",100.,200.,10.,.0001,0.,0.,.0001,0.,.0001]],columns=COLS)
        st.download_button("Baseline CSV template",template.to_csv(index=False),"baseline_template.csv",key="g3_template")
        f=saved_uploader(st.file_uploader, "Baseline file",type=["csv","xlsx"],key="g3_baseline")
        header=st.checkbox("File has column headers",True,key="g3_header")
        direction=saved_choice(st.radio, "First columns",["From, To","To, From"],horizontal=True,key="g3_direction",disabled=header)
        if f:
            try:
                raw=f.getvalue()
                read=pd.read_excel if f.name.lower().endswith(".xlsx") else pd.read_csv
                imported=read(io.BytesIO(raw),header=0 if header else None,dtype=str)
                df=normalize_baselines(imported,header,direction=="From, To")
                if header and "Session" in imported: df["Session"]=imported["Session"].fillna("Imported").astype(str)
                if header and "ID" in imported: df["ID"]=imported["ID"].astype(str)
                source_sig=digest(raw,header,direction)
            except Exception as e: st.error(str(e))
        imported_baseline_adjustment(df, source_sig, meta, report_context)
        return
    else:
        st.subheader("1. Import GNSS observations")
        if st.button("Clear baseline processing results (keep uploaded RINEX and settings)", key="_g3_clear_processing"):
            discard_job(st.session_state.get("g3_sid"))
            forget("g3_sid", "g3_processed", "g3_last_processing_report", "g3_adjusted")
            from workspace_state import checkpoint
            checkpoint()
            st.rerun()
        if not executable(): st.warning("RTKLIB rnx2rtkp not installed on server. CSV / Excel adjustment still works.")
        a,b=st.columns(2)
        obs=saved_uploader(a.file_uploader, "RINEX observation files (2–20)",accept_multiple_files=True,key="g3_obs")
        nav=saved_uploader(b.file_uploader, "RINEX navigation files",accept_multiple_files=True,key="g3_nav")
        st.caption("RINEX 2/3, optionally gzip. Decompress compact/Hatanaka files first. Occupations are grouped into overlapping observation sessions.")
        if not obs or not nav: return
        try:
            if not 2<=len(obs)<=20 or len(nav)>20: raise ValueError("Upload 2–20 observation files and up to 20 navigation files")
            if sum(f.size for f in obs+nav)>300*1024*1024: raise ValueError("Combined uploaded size exceeds 300 MiB")
            ob=[file_bytes(f) for f in obs]; nb=[file_bytes(f) for f in nav]
            if sum(map(len,ob+nb))>300*1024*1024: raise ValueError("Combined decompressed size exceeds 300 MiB")
            if len({digest(x) for x in ob})!=len(ob): raise ValueError("Duplicate observation files detected")
            info=[cached_rinex(r,f.name,"obs") for r,f in zip(ob,obs)]
            for r,f in zip(nb,nav): cached_rinex(r,f.name,"nav")
            file_sig=digest(*ob,*nb,*[f.name for f in obs+nav])[:20]
            online=st.checkbox("Automatically retrieve official IGS20 ANTEX if no server catalogue exists",True,key="g3_catalog_online")
            with st.spinner("Checking antenna catalogue"):
                models,source=antenna_catalog(online)
            # Keep the main workspace concise; catalog configuration is still available.
            if not models: st.caption("Absolute ANTEX catalogue unavailable; known nominal geometry is still available.")
            with st.expander("Antenna catalogue and CSV template"):
                st.caption(source+" — verify the calibration reference frame matches coordinates and orbit products.")
                template=pd.DataFrame([["TS30",.13,.0811,0.,*([None]*len(OPTIONAL_COLUMNS))]],columns=GEOMETRY_COLUMNS+OPTIONAL_COLUMNS)
                st.download_button("Antenna geometry CSV template",template.to_csv(index=False),"antenna_geometry_template.csv",key="g3_geo_template")
                st.caption("All dimensions are metres. Special measurement-point offsets = ARP minus measuring point; radius 0 for vertical measurement, nonzero for slant. Fill only manufacturer-verified values.")
            st.subheader("2. Station / session manager")
            rows=[]
            for i,x in enumerate(info):
                lat,lon,h=to_llh(np.array([x[k] for k in "XYZ"],float))
                rows.append({"Occupation":i+1,"Station":x["Station"],"Filename":x["Filename"],"Latitude":lat,"Longitude":lon,"Height":h,
                             "Antenna":x["Antenna"],"Antenna serial":x["Antenna serial"],"Receiver":x["Receiver"],"Method":MOUNT_METHOD,
                             "Measured (m)":x["Up"],"Start":x["Start"]})
            st.caption("Coordinates: degrees minutes seconds with N/S/E/W. Edit station, filename label, coordinates, antenna type / serial, antenna method and height. The antenna height is read from the RINEX header; the default method is Bottom of antenna mount (CORS). Correct the height if necessary.")
            display=dms_table(pd.DataFrame(rows))
            edited=saved_editor(st.data_editor, display,key="g3_sessions_v3_"+file_sig,hide_index=True,
                      disabled=["Occupation","Receiver","Start"],use_container_width=True,
                      column_order=["Station","Filename","Latitude","Longitude","Height","Antenna","Antenna serial","Receiver","Method","Measured (m)","Start"],
                      column_config={**coordinate_columns(),
                           "Antenna serial":st.column_config.TextColumn("Antenna serial",help="Read from the observation file header"),
                           "Method":st.column_config.SelectboxColumn("Antenna method",options=USER_METHODS,required=True),
                           "Measured (m)":st.column_config.NumberColumn("Antenna height (m)",min_value=0.,max_value=100.,format="%.4f")})
            session=decimal_table(edited)
            for c in ["Station","Filename","Antenna","Antenna serial"]:
                session[c]=session[c].fillna("").astype(str).str.strip()
            if (session[["Station","Filename"]]=="").any().any(): raise ValueError("Station and filename cannot be empty")
            coords=first_coords(session)
            st.markdown("**Antenna calibration and height reduction**")
            models_by_row={};height_errors={};solver=session.copy();statuses=[]
            # Original RINEX H/E/N stays attached to the occupation. E/N are not
            # displayed/edited and are not silently set to zero.
            solver["Header ARP (m)"]=[x["Up"] for x in info]
            solver["East"]=[x["East"] for x in info];solver["North"]=[x["North"] for x in info]
            for i,row in session.iterrows():
                status="❓ Upload ATX / CSV";label=row["Antenna"] or "Unknown"
                try:
                    name,model,geo,special=choose_model(row,models,"g3_ant_v3_"+file_sig+"_"+str(i))
                    label=name or label
                    status="✅ ANTEX" if model else "✅ Geometry (nominal)"
                    models_by_row[i]=model
                    up,arp,method=reduce_height(row["Method"],row["Measured (m)"],row["Measured (m)"],model,geo,special=special)
                    solver.loc[i,"Antenna"]=name
                    solver.loc[i,"Up"]=up;solver.loc[i,"ARP (m)"]=arp
                    solver.loc[i,"Calibration"]=method+(f" — {model.name} / {model.source}" if model else "")
                except Exception as e:
                    height_errors[i]=str(e)
                    status="❓ "+str(e)
                    solver.loc[i,"Calibration"]="Unresolved"
                statuses.append({"Station":row["Station"],"Detected antenna":label,"Status":status})
            st.dataframe(pd.DataFrame(statuses),hide_index=True,use_container_width=True)
            st.caption("✅ Found and used automatically. ❓ Requires matching file or verified measurement geometry. Nominal geometry is not full ANTEX PCV.")
            st.markdown("**Session baselines**")
            single=st.checkbox("Single baseline processing only",False,key="g3_single_baseline")
            candidates,options=baseline_catalog(session,info)
            if candidates.empty:
                st.error("At least two distinct station names are required.")
                return
            if single: candidates["Use"]=True
            pair_key=digest(file_sig,tuple((a,b,tuple(sorted(opts))) for (a,b),opts in options.items()),single)[:20]
            selected=saved_editor(st.data_editor, candidates,key="g3_pairs_v3_"+pair_key,hide_index=True,
                disabled=[c for c in candidates if c not in (["Session"] if single else ["Use","Session"])],use_container_width=True,
                column_config={"Session":st.column_config.SelectboxColumn("Session",options=session_options(options)+[UNAVAILABLE],required=True,
                                   help="Choose session 1-5. Only sessions in which both stations were observed at the same time can be used; the default is the best available session."),
                    "Baseline length (km)":st.column_config.NumberColumn("Baseline length (km)",format="%.4f")})
            if single: selected["Use"]=True
            chosen=selected[selected["Use"]].reset_index(drop=True)
            plans=[];pair_error=""
            try: plans=resolve_baselines(chosen,options,single)
            except ValueError as e: pair_error=str(e);st.error(pair_error)
            st.caption(f"{len(coords)} unique stations · {len(candidates)} unique baselines. Lengths are approximate ECEF distances from the input coordinates.")
            if single:
                st.info("All station pairs will be requested; the same-session loop restriction is disabled. Only the baseline processing report is generated. Pairs without overlap are listed as not processed.")
            else:
                st.caption("Each session must stay open-loop (no closed loop inside one session). Baselines of a later session close loops with session 1 or other sessions, which forms the network.")
            view=pd.DataFrame([{"Station":n,**dict(zip(["Latitude","Longitude","Height"],v))} for n,v in coords.items()])
            if chosen.empty:
                st.info("Select at least one baseline.");return
            map_edges=chosen[chosen["Session"]!=UNAVAILABLE]
            if single:
                map_network(view,map_edges)
                explicit_coords={}
            else:
                constraints=control_editor(chosen,coords,"g3_pre_controls_v2_"+digest(pair_key,chosen[["From","To"]].to_csv(index=False),repr(coords))[:20],"g3_pre_mode")
                con_mode,con_table=constraints
                extra=view[~view["Station"].isin(con_table["Station"])]
                map_network(pd.concat([con_table,extra],ignore_index=True),map_edges,con_table.loc[con_table[con_mode],"Station"].tolist())
                selected_controls=con_table[con_table[con_mode]]
                explicit_coords={r["Station"]:r[["Latitude","Longitude","Height"]].to_numpy(float) for _,r in selected_controls.iterrows()}
            st.subheader("3. Static processing settings")
            st.caption("Grey values are examples only. Fill processing settings or explicitly load the recommended settings below.")
            if st.button("Use recommended processing settings", key="_g3_defaults"):
                for k,v in {"g3_mask":15,"g3_sat":5,"g3_interval_s":30,"g3_ratio":DEFAULT_AMBIGUITY_RATIO,
                            "g3_h_flag_c":.05,"g3_h_flag_p":1.,"g3_h_fail_c":.10,"g3_h_fail_p":1.,
                            "g3_v_flag_c":.10,"g3_v_flag_p":1.,"g3_v_fail_c":.20,"g3_v_fail_p":1.}.items():
                    st.session_state[k]=v
            a,b,c=st.columns(3)
            freq=saved_choice(a.selectbox, "Frequency",[1,2,3],index=1,key="g3_freq",
                             format_func=lambda x:{1:"Single frequency (L1)",2:"Dual frequency (L1+L2)",3:"Multiple frequencies (L1+L2+L5)"}[x])
            mask=number_example(b.number_input,"Elevation mask (°)",15,min_value=0,max_value=45,key="g3_mask")
            systems=saved_choice(c.multiselect, "Constellations",["GPS","GLONASS","Galileo","BeiDou","QZSS"],default=["GPS"],key="g3_systems")
            a,b,c=st.columns(3)
            sat=number_example(a.number_input,"Minimum satellites",5,min_value=4,max_value=40,key="g3_sat")
            imode=saved_choice(b.selectbox, "Interval",["Auto","Custom"],key="g3_interval_mode",
                              help="Auto picks 5 s (up to 30 min of common data), 15 s (up to 2 h), 30 s (up to 12 h) or 60 s (longer). Custom: minimum 1 s.")
            isec=number_example(c.number_input,"Custom interval (s)",30,min_value=1,max_value=300,step=1,key="g3_interval_s",disabled=imode=="Auto")
            interval=0 if imode=="Auto" else isec
            a,b,c=st.columns(3)
            solution_type=saved_choice(a.selectbox, "Solution type",["Fixed","Float"],key="g3_soltype",
                                      help="Fixed: integer ambiguities are resolved when possible. Float: the processor is forced to create float solutions only.")
            residuals=b.checkbox("Generate residuals (RMS)",True,key="g3_residuals")
            auto_strategy=c.checkbox("Automatic processing strategy",True,key="g3_auto_strategy",
                                     help="Chooses ionosphere / troposphere handling from the baseline length and, if the ambiguities are not fixed, tries the next option. Slower but fixes more baselines.")
            allow=st.checkbox("Allow float solutions (when ambiguities cannot be fixed)",False,key="g3_float")
            precise_up=saved_uploader(st.file_uploader, "Precise ephemeris (optional): SP3 orbit and CLK clock files",accept_multiple_files=True,
                                        type=["sp3","clk","eph","gz","z","sp3_30s","clk_30s","clk_05s"],key="g3_precise",
                                        help="Ephemeris type is Automatic: broadcast when nothing is uploaded, precise when files are provided. Strongly recommended for baselines longer than about 100 km.")
            precise=[(f.name,f.getvalue()) for f in (precise_up or [])]
            with st.expander("Quality — acceptance criteria (Trimble Business Center defaults)"):
                st.caption("A baseline is flagged / fails when its horizontal or vertical precision (95%) exceeds the constant + ppm of baseline length.")
                crit={}
                for label,key,defs in [("If horizontal precision >","h",((0.05,1.0),(0.10,1.0))),("If vertical precision >","v",((0.10,1.0),(0.20,1.0)))]:
                    c0,c1,c2,c3,c4=st.columns([1.4,1,1,1,1])
                    c0.markdown(f"**{label}**")
                    fc=number_example(c1.number_input,"Flag (m)",defs[0][0],min_value=0.0,max_value=10.0,step=0.005,format="%.3f",key=f"g3_{key}_flag_c")
                    fp=number_example(c2.number_input,"Flag (ppm)",defs[0][1],min_value=0.0,max_value=100.0,step=0.5,key=f"g3_{key}_flag_p")
                    lc=number_example(c3.number_input,"Fail (m)",defs[1][0],min_value=0.0,max_value=10.0,step=0.005,format="%.3f",key=f"g3_{key}_fail_c")
                    lp=number_example(c4.number_input,"Fail (ppm)",defs[1][1],min_value=0.0,max_value=100.0,step=0.5,key=f"g3_{key}_fail_p")
                    crit[f"{key}_flag"]=(fc,fp); crit[f"{key}_fail"]=(lc,lp)
                ratio=number_example(st.number_input,"Ambiguity validation ratio (RTKLIB)",DEFAULT_AMBIGUITY_RATIO,min_value=1.5,max_value=10.0,step=0.5,key="g3_ratio",
                                      help="Ratio of the best two integer candidates. RTKLIB default 3.0; lower values fix more baselines but accept weaker fixes.")
            if not complete(mask,sat,interval,ratio,*[v for pair in crit.values() for v in pair]):
                st.info("Complete numeric processing settings before processing.")
                return
            involved={i for pair in plans for i in (pair["a"],pair["b"]) if i is not None}
            bases={pair["a"] for pair in plans if pair["a"] is not None}
            issues=[f"{solver.loc[i,'Station']}: {height_errors[i]}" for i in sorted(involved) if i in height_errors]
            atx,aliases=pair_antex({i:models_by_row.get(i) for i in involved})
            # Check GPS patterns used by the chosen number of frequencies; other
            # constellations depend on the RTKLIB build's frequency mapping.
            if "GPS" in systems:
                required=set(["G01","G02","G05"][:freq])
                for i in sorted(involved):
                    m=models_by_row.get(i)
                    if m and not required<=set(m.pco): issues.append(f"{solver.loc[i,'Station']}: ANTEX lacks GPS pattern(s) {', '.join(sorted(required-set(m.pco)))}")
            if systems!=["GPS"]: st.warning("Multi-constellation antenna signal mapping depends on RTKLIB version. Verify receiver calibrations and solution logs.")
            # Selected fixed controls are passed to the solver only in network mode.
            for i,row in solver.iterrows():
                try:
                    xyz=to_xyz(*explicit_coords.get(row["Station"],row[["Latitude","Longitude","Height"]].to_numpy(float)))
                    solver.loc[i,["X","Y","Z"]]=xyz
                    if row["Station"] in explicit_coords: solver.loc[i,["Latitude","Longitude","Height"]]=explicit_coords[row["Station"]]
                except ValueError:
                    if i in bases: issues.append(f"{row['Station']}: base marker position is invalid")
                if i in involved and not np.isfinite(row[["East","North"]].to_numpy(float)).all(): issues.append(f"{row['Station']}: invalid horizontal offset")
            for msg in issues: st.error(msg)
            settings={"freq_num":freq,"frequency":{1:"l1",2:"l1+l2",3:"l1+l2+l5"}[freq],"elevation":mask,
                      "navsys":sum({"GPS":1,"GLONASS":4,"Galileo":8,"BeiDou":32,"QZSS":16}[s] for s in systems),
                      "ratio":ratio,"min_sat":sat,"max_std":1000.0,"float":allow or solution_type=="Float","interval":interval,"workers":3,
                      "solution_type":solution_type,"residuals":residuals,"auto_strategy":auto_strategy,"criteria":crit}
            proc_meta={**meta,"Processing":"Relative static, combined forward/backward; "+("precise ephemeris" if precise else "broadcast ephemeris"),
                       "Solution type":solution_type,"Automatic strategy":"Yes" if auto_strategy else "No",
                       "Acceptance (h flag/fail)":f"{crit['h_flag'][0]:g} m + {crit['h_flag'][1]:g} ppm / {crit['h_fail'][0]:g} m + {crit['h_fail'][1]:g} ppm",
                       "Acceptance (v flag/fail)":f"{crit['v_flag'][0]:g} m + {crit['v_flag'][1]:g} ppm / {crit['v_fail'][0]:g} m + {crit['v_fail'][1]:g} ppm",
                       "Frequencies":freq,"Constellations":", ".join(systems),"Elevation mask (deg)":mask,
                       "Min ratio":ratio,"Min satellites":sat,"Float allowed":allow,"Catalogue":source,
                       "Interval (s)":interval or "Auto",
                       "Workflow":"Single baseline processing only" if single else "Network baseline processing"}
            source_sig=digest(file_sig,solver.to_csv(index=False),chosen.to_csv(index=False),json.dumps(plans),json.dumps(settings),atx,single,*[digest(n,b) for n,b in precise])
            verified=st.checkbox("I verified the antenna measurement methods, heights, session assignment and base coordinates.",key="g3_proc_verify_"+source_sig[:16])
            sid=st.session_state.setdefault("g3_sid",uuid.uuid4().hex)
            job=_jobs().get(sid)
            running=bool(job and job["state"]=="running")
            if st.button("Process all baselines" if single else "Process selected baselines",key="g3_run",type="primary",
                         disabled=running or not executable() or not plans or bool(issues) or bool(pair_error) or not systems or not verified):
                job=_start_job(sid,source_sig,ob,nb,solver,plans,settings,atx if aliases else None,aliases,proc_meta,precise)
                running=True
            if running:
                st.info("RTKLIB is running in the background. You can leave this page open; the report appears here automatically when it finishes.")
                report_context["shown"]=True
                _job_monitor(sid)
                return
            if job and job["state"] in ("done","failed") and not job["loaded"] and job["sig"]==source_sig:
                if job["error"]: st.error(f"Processing stopped early: {job['error']}")
                if job["result"] is not None:
                    st.session_state["g3_processed"]=(source_sig,job["result"])
                    if job["report"] is not None: st.session_state["g3_last_processing_report"]=job["report"]
                from workspace_state import checkpoint
                checkpoint()
                job["loaded"]=True
            if st.session_state.get("g3_processed",(None,))[0]==source_sig:
                df,qc,logs=st.session_state["g3_processed"][1]
                occupations=solver.copy()
                report=st.session_state.get("g3_last_processing_report")
                if not report or report.get("signature")!=source_sig:
                    report=processing_artifacts(proc_meta,df,qc,logs,solver,source_sig)
                    st.session_state["g3_last_processing_report"]=report
                report_context["shown"]=True
                processing_report=report
                save_ids=processing_downloads(report,sig=source_sig)
                if df.empty: st.warning("No baseline accepted. The processing report contains rejection reasons.")
                if single or df.empty: return
            elif "g3_processed" in st.session_state: st.info("Inputs changed; process again for current results.")
        except Exception as e:
            st.error(f"RINEX: {e}")
            return

    if df is None or df.empty: return
    st.subheader("Selected baselines and loop closure")
    if save_ids is not None:
        active=df[df["ID"].isin(save_ids)].reset_index(drop=True)
    else:
        review=df.copy();review.insert(0,"Use",True)
        chosen=saved_editor(st.data_editor, review,key="g3_review_"+source_sig[:16],disabled=list(df.columns),hide_index=True,use_container_width=True)
        active=chosen.loc[chosen["Use"],list(df.columns)].reset_index(drop=True)
    if active.empty: st.info("Select at least one baseline.");return
    loops=loop_closures(active)
    if loops.empty: st.info("No network loop in the selected baseline set.")
    else: st.dataframe(loops,hide_index=True,use_container_width=True)
    st.warning(NOTES[1])
    st.subheader("5. Adjustment constraint")
    if constraints is None:
        try: con_mode,con_table=control_editor(active,coords,"g3_import_controls_v2_"+digest(source_sig,station_names(active))[:16],"g3_import_mode")
        except ValueError as e: st.error(str(e));return
        map_network(con_table,active,con_table.loc[con_table[con_mode],"Station"].tolist())
    else:
        con_mode,con_table=constraints
        con_table=con_table[con_table["Station"].isin(station_names(active))].copy()
        st.caption("The fixed-station ticks are taken from the station/session manager. Revisit that section to modify them.")
        st.dataframe(dms_table(con_table),hide_index=True,use_container_width=True,
                     column_config={"Minimum":st.column_config.CheckboxColumn("Minimum constraint"),"Maximum":st.column_config.CheckboxColumn("Maximum constraint")})
    names=station_names(active)
    st.markdown("**Constraint checks (automatic)**")
    st.caption("Minimum: each station is fixed in turn and every other connected station is compared with its known coordinates. Maximum: several stations are fixed and the remaining stations are compared. Results include the 3D vector of each difference.")
    a,b=st.columns(2)
    run_min=a.checkbox("Minimum constraint — fix 1 station at a time",True,key="g3_run_min")
    run_max=b.checkbox("Maximum constraint — fix several stations",True,key="g3_run_max")
    sizes=[]
    if run_max:
        options=list(range(2,len(names)))
        if options:
            sizes=saved_choice(st.multiselect, "Number of fixed stations (all combinations are checked)",options,default=[len(names)-1],key="g3_max_sizes_"+str(len(names)))
            st.caption("The stations ticked in the Maximum constraint column are also checked as one extra case when fewer than all stations are ticked.")
        else: st.caption("Maximum constraint checks need at least 3 stations.")
    conf=saved_choice(st.selectbox, "Confidence level",[.90,.95,.99],index=1,format_func=lambda x:f"{x:.0%}",key="g3_conf")
    fixed={}; control_error=""
    try: fixed=fixed_controls(con_table,active,con_mode)
    except Exception as e: control_error=str(e);st.warning(control_error)
    custom_fixed=con_table.loc[con_table["Maximum"].astype(bool),"Station"].tolist()
    adj_sig=digest(source_sig,active.to_csv(index=False),con_table.to_csv(index=False),con_mode,conf,frame,run_min,run_max,sizes)
    confirmed=st.checkbox("I confirmed the selected controls are independently known marker coordinates, datum and covariance assumptions.",key="g3_confirm_"+adj_sig[:16])
    if st.button("Run 3D least-squares adjustment",key="g3_adjust",type="primary",disabled=not confirmed or bool(control_error)):
        try:
            res=adjust_3d_network(active,fixed,conf)
            checks=None
            if run_min or run_max:
                known={}
                for _,row in con_table.iterrows():
                    try: known[row["Station"]]=to_xyz(row["Latitude"],row["Longitude"],row["Height"])
                    except (ValueError,TypeError): pass
                try:
                    with st.spinner("Running minimum / maximum constraint checks"):
                        checks=constraint_checks(active,known,conf,run_min,run_max,sizes,custom_fixed)
                except Exception as e: st.warning(f"Constraint checks were not run: {e}")
            meta_adj={**meta,"Constraint":con_mode,"Confidence":f"{conf:.0%}"}
            art=adjustment_artifacts(meta_adj,res,active,con_table,con_mode,checks,processing_report)
            st.session_state["g3_adjusted"]=(adj_sig,res,checks,art)
        except Exception as e: st.error(f"Adjustment failed: {e}")
    if st.session_state.get("g3_adjusted",(None,))[0]!=adj_sig:return
    report_context["adjustment_shown"] = True
    _,r,checks,art=st.session_state["g3_adjusted"];s=r["stats"]
    st.subheader("6. Adjusted network and reports")
    has_processing=bool(processing_report)
    if "zip" in art["files"]:
        st.download_button("Download results (ZIP: "+("baseline processing + adjustment" if has_processing else "adjustment")+" PDF + one CSV)",art["files"]["zip"],
                           "GEOADJUST_3D_results.zip",mime="application/zip",key="g3_results_zip",type="primary")
    if art["errors"]:
        with st.expander("Report generation diagnostics"):
            for part,msg in art["errors"].items(): st.text(f"{part}: {msg}")
    a,b,c,d=st.columns(4)
    a.metric("Stations",s["Stations"]);b.metric("DOF",s["Degrees of freedom"]);c.metric("Variance factor",f"{s['Variance factor']:.4f}" if s["Degrees of freedom"] else "N/A");d.metric("Chi-square",s["Chi-square"])
    if s["Chi-square"]=="Failed": st.warning("Global test failed; review weights, residuals and controls before use.")
    if s["Unknown parameters"]==0: st.info("All stations held fixed. This is a residual consistency check, not estimation of new coordinates.")
    st.dataframe(dms_table(r["stations"].rename(columns={"Latitude (deg)":"Latitude","Longitude (deg)":"Longitude"}))[["Station","Status","Latitude","Longitude","Ellipsoidal h (m)","sE (mm)","sN (mm)","sU (mm)"]],hide_index=True,use_container_width=True)
    view=r["stations"].rename(columns={"Latitude (deg)":"Latitude","Longitude (deg)":"Longitude","Ellipsoidal h (m)":"Height"})
    map_network(view,active,list(fixed))
    if checks:
        st.subheader("Constraint check summary (3D vector)")
        st.dataframe(checks["overview"],hide_index=True,use_container_width=True)
        fmt={c:st.column_config.NumberColumn(c,format="%.4f") for c in ["Mean 3D (m)","RMS 3D (m)","Max 3D (m)"]}
        for series in ("Minimum","Maximum"):
            sm=checks["summary"][checks["summary"]["Constraint"]==series]
            if sm.empty: continue
            st.markdown(f"**{series} constraint**")
            st.dataframe(sm.drop(columns=["Constraint"]),hide_index=True,use_container_width=True,column_config=fmt)
        if checks["skipped"]: st.caption("No usable known coordinates for: "+", ".join(checks["skipped"])+" (not fixed or checked).")
        with st.expander("Known, estimated and difference for each checked station"):
            for case,g in checks["detail"].groupby("Case",sort=False):
                st.markdown(f"**{case} — fixed station(s): {g['Fixed station(s)'].iloc[0]}**")
                cols=st.columns(min(3,len(g)))
                for n,(name,blk) in enumerate(vertical_blocks(g)):
                    with cols[n%len(cols)]:
                        st.caption(f"Station: {name}")
                        st.dataframe(blk.set_index(""),use_container_width=True,column_config={c:st.column_config.NumberColumn(c,format="%.4f") for c in ["X (m)","Y (m)","Z (m)"]})
    from network_3d import relative_precision
    st.subheader("Relative precision of observed lines")
    st.dataframe(relative_precision(r,active,conf),hide_index=True,use_container_width=True,
                 column_config={c:st.column_config.NumberColumn(c,format="%.4f") for c in relative_precision(r,active,conf).columns if "(m)" in c})
    with st.expander("Full coordinates and precision"): st.dataframe(r["stations"],hide_index=True,use_container_width=True)
    with st.expander("Residuals",expanded=True): st.dataframe(r["residuals"],hide_index=True,use_container_width=True)
    with st.expander("Adjustment statistics"): st.dataframe(metadata_table(s).astype(str),hide_index=True)


def render_gnss(observer=""):
    """Keep the most recent completed processing export accessible even when
    input widgets change, uploads are cleared or a different mode is selected."""
    st.header("3D GNSS Network")
    clear_controls("gnss")
    previous_report_slot=st.empty()
    context={"shown":False,"adjustment_shown":False}
    try:
        _render_gnss_workflow(observer,context)
    finally:
        report=st.session_state.get("g3_last_processing_report")
        if report and not context["shown"] and str(st.session_state.get("g3_mode","")).startswith("Process"):
            with previous_report_slot.container():
                processing_downloads(report,last=True)

       saved = st.session_state.get("g3_adjusted")
        if saved and not context["adjustment_shown"]:
            _, result, checks, art = saved
            st.subheader("Last completed 3D adjustment")
            st.info("Saved result; it may not match the current inputs. Run adjustment again for changed inputs.")
            st.dataframe(
                result["stations"][
                    ["Station", "Status", "X (m)", "Y (m)", "Z (m)", "Latitude (deg)", "Longitude (deg)", "Ellipsoidal h (m)"]
                ],
                hide_index=True,
                use_container_width=True,
            )
            direct_adjustment_downloads(art, "g3_saved_download")
            if "zip" in art["files"] and str(st.session_state.get("g3_mode", "")).startswith("Process"):
                st.download_button(
                    "Download saved 3D adjustment (ZIP)",
                    art["files"]["zip"],
                    "GEOADJUST_3D_results.zip",
                    mime="application/zip",
                    key="g3_saved_adjustment_zip",
                )
