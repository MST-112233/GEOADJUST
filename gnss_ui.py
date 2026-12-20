"""GEOADJUST GNSS workspace; import this module from the existing app.py."""
import hashlib, io, json, threading, time, uuid, zipfile
import numpy as np
import pandas as pd
import streamlit as st
from network_3d import COLS, normalize_baselines, station_names, loop_closures, adjust_3d_network
from rinex_processor import file_bytes, inspect_rinex, process_pairs, executable
from gnss_sessions import (to_xyz,to_llh,baseline_catalog,resolve_baselines,UNAVAILABLE,
                           control_defaults,fixed_controls,dms_table,decimal_table,decimal_to_dms)
from gnss_antenna import (METHODS,HEADER_METHOD,MOUNT_METHOD,PHASE_METHOD,SPECIAL_METHODS,GEOMETRY_COLUMNS,OPTIONAL_COLUMNS,load_catalog,download_catalog,
                          parse_atx,select_model,geometry_for,read_geometry,identify_uploaded_atx,reduce_height,pair_antex)
from gnss_reports import (excel_bytes,pdf_report,metadata_table,vector_summary,
                          processing_sections,adjustment_sections,processing_artifacts)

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

def _start_job(sid,sig,ob,nb,solver,plans,settings,atx,aliases,proc_meta):
    job={"sig":sig,"state":"running","done":0,"total":len(plans),"rows":[],"result":None,
         "report":None,"error":"","started":time.time(),"loaded":False}
    solver=solver.copy()
    def work():
        try:
            def prog(f): job["done"]=int(round(f*len(plans)))
            def part(rows): job["rows"]=list(rows)
            vectors,quality,logs=process_pairs(ob,nb,solver,plans,settings,prog,atx,aliases,part)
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
    job=_jobs().get(sid)
    if job is None: return
    if job["state"]!="running":
        st.rerun(); return
    total=max(1,job["total"]); done=job["done"]
    st.progress(min(1.,done/total),text=f"RTKLIB: {done} of {job['total']} baselines finished · {int(time.time()-job['started'])} s elapsed")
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
    return {"Latitude":st.column_config.TextColumn("Latitude (DDD MM SS)",help="Example: 001 30 00.00000 N"),
            "Longitude":st.column_config.TextColumn("Longitude (DDD MM SS)",help="Example: 103 30 00.00000 E"),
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
    if "Session" not in edges: edges["Session"]="Imported baselines"
    for j,(session,g) in enumerate(edges.groupby("Session",sort=True)):
        x=[];y=[];labels=[]
        for _,r in g.iterrows():
            a,b=r["From"],r["To"]
            if a not in loc.index or b not in loc.index: continue
            p,q=loc.loc[a],loc.loc[b]
            x.extend([p["Longitude"],q["Longitude"],None]);y.extend([p["Latitude"],q["Latitude"],None])
            labels.extend([f"{a} → {b}",f"{a} → {b}",None])
        fig.add_trace(go.Scatter(x=x,y=y,mode="lines",name=str(session),text=labels,hovertemplate="%{text}<extra>%{fullData.name}</extra>",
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
    mode=st.radio("Adjustment constraint",["Minimum","Maximum"],format_func=lambda x:"Minimum — one fixed station per connected network" if x=="Minimum" else "Maximum — multiple known controls",
                  horizontal=True,key=mode_key)
    st.caption("Defaults are suggestions only: minimum = first valid coordinate per connected component; maximum = first two. Tick/untick either column. Only independently known marker coordinates should be held fixed; edit inaccurate coordinates here.")
    table=st.data_editor(dms_table(control_defaults(edges,coords)),key=key,hide_index=True,disabled=["Station"],column_config=coordinate_columns(),use_container_width=True)
    return mode,decimal_table(table)

def choose_model(row,models,key_prefix):
    """Known models need no user action. Unknown or special-method geometry gets
    a single upload control; uploaded data are parsed automatically."""
    name=str(row["Antenna"]); serial=str(row["Antenna serial"]); method=row["Method"]
    if name.strip().upper() in ("UNKNOWN","N/A","UNDEFINED","NOT SPECIFIED"): name=""
    model=select_model(models,name,serial); geometry=geometry_for(name); special={}
    needs_upload=(model is None and geometry is None) or method in SPECIAL_METHODS or (method==PHASE_METHOD and model is not None and "G01" not in model.pco)
    if needs_upload:
        label=f"{row['Station']} (occupation {row['Occupation']}) — {name or 'Unknown antenna'}"
        files=st.file_uploader(label+" · upload ATX / CSV",type=["atx","gz","csv"],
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

def processing_downloads(report,last=False):
    """Render download buttons before detailed tables. Data are a saved run,
    not reconstructed from potentially changed form inputs."""
    st.subheader("Baseline processing report downloads")
    meta=report["meta"];counts=report["counts"];files=report["files"]
    st.caption(f"{meta.get('Project','GNSS project')} | {meta.get('Completed (UTC)','')} | {meta.get('Workflow','Baseline processing')}")
    if last:
        st.info("Last completed processing run. This report may not match the current form inputs.")
    else:
        st.success("Baseline processing finished. Your report is ready to download.")
    columns=st.columns(4)
    for col,(label,value) in zip(columns,counts.items()): col.metric(label,value)
    # Each format is available independently; an error in one never hides others.
    items=[("pdf","Download processing PDF","GEOADJUST_baseline_processing.pdf","application/pdf"),
           ("excel","Download processing Excel","GEOADJUST_baseline_processing.xlsx","application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
           ("qc_csv","Download processing QC CSV","GNSS_processing_QC.csv","text/csv"),
           ("vectors_csv","Download baseline vectors CSV","GNSS_baseline_vectors.csv","text/csv"),
           ("logs","Download solver logs","GNSS_processing_logs.zip","application/zip")]
    for n in range(0,len(items),2):
        cols=st.columns(2)
        for col,(key,label,name,mime) in zip(cols,items[n:n+2]):
            if key in files:
                col.download_button(label,files[key],name,mime=mime,key="g3_report_download_"+key)
    if report["errors"]:
        st.warning("One or more detailed report features could not be generated. Available downloads above still contain the completed results.")
        with st.expander("Report generation diagnostics"):
            for part,msg in report["errors"].items(): st.text(f"{part}: {msg}")
    if not report["summary"].empty:
        st.dataframe(report["summary"],hide_index=True,use_container_width=True)
    st.dataframe(report["qc"].reindex(columns=["ID","Session","From","To","Result","Quality","Ratio","Satellites","Max XYZ SD (m)","Reason"]),hide_index=True,use_container_width=True)

def _render_gnss_workflow(observer="",report_context=None):
    a,b,c=st.columns(3)
    project=a.text_input("Project name","3D GNSS Control Network",key="g3_project")
    date=b.date_input("Survey date",key="g3_date")
    frame=c.text_input("Reference frame / epoch","WGS 84 / specify epoch",key="g3_frame")
    mode=st.radio("Input method",["Import baseline CSV / Excel","Process RINEX observation + navigation"],horizontal=True,key="g3_mode")
    meta={"Project":project,"Survey date":str(date),"Observer":observer,"Reference frame / epoch":frame,"Input method":mode}
    df=None; qc=pd.DataFrame(); source_sig=""; coords={}; constraints=None; occupations=None
    if mode.startswith("Import"):
        st.subheader("1. Import baseline vectors")
        st.caption("dX, dY, dZ = TO minus FROM in metres. Covariance elements in m².")
        template=pd.DataFrame([["A","B",100.,200.,10.,.0001,0.,0.,.0001,0.,.0001]],columns=COLS)
        st.download_button("Baseline CSV template",template.to_csv(index=False),"baseline_template.csv",key="g3_template")
        f=st.file_uploader("Baseline file",type=["csv","xlsx"],key="g3_baseline")
        header=st.checkbox("File has column headers",True,key="g3_header")
        direction=st.radio("First columns",["From, To","To, From"],horizontal=True,key="g3_direction",disabled=header)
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
    else:
        st.subheader("1. Import GNSS observations")
        if executable(): st.success("RTKLIB rnx2rtkp detected")
        else: st.warning("RTKLIB rnx2rtkp not installed on server. CSV / Excel adjustment still works.")
        a,b=st.columns(2)
        obs=a.file_uploader("RINEX observation files (2–20)",accept_multiple_files=True,key="g3_obs")
        nav=b.file_uploader("RINEX navigation files",accept_multiple_files=True,key="g3_nav")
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
                method=HEADER_METHOD if np.isfinite(x["Up"]) else MOUNT_METHOD
                rows.append({"Occupation":i+1,"Station":x["Station"],"Filename":x["Filename"],"Latitude":lat,"Longitude":lon,"Height":h,
                             "Antenna":x["Antenna"],"Antenna serial":x["Antenna serial"],"Receiver":x["Receiver"],"Method":method,
                             "Measured (m)":x["Up"],"Start":x["Start"]})
            st.caption("Coordinates: DDD MM SS.sssss N/S/E/W. Edit station, filename label, coordinates, antenna type, measurement method and height. RINEX header H is already mark-to-ARP; correct the displayed height if necessary.")
            display=dms_table(pd.DataFrame(rows))
            edited=st.data_editor(display,key="g3_sessions_v2_"+file_sig,hide_index=True,
                      disabled=["Occupation","Receiver","Start"],use_container_width=True,
                      column_config={**coordinate_columns(),
                           "Method":st.column_config.SelectboxColumn("Antenna height method",options=METHODS,required=True),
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
                    name,model,geo,special=choose_model(row,models,"g3_ant_v2_"+file_sig+"_"+str(i))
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
                statuses.append({"Station":row["Station"],"Occupation":int(row["Occupation"]),"Detected antenna":label,"Status":status})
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
            session_ids=sorted({sid for opts in options.values() for sid in opts})
            selected=st.data_editor(candidates,key="g3_pairs_v2_"+pair_key,hide_index=True,
                disabled=[c for c in candidates if c not in (["Session"] if single else ["Use","Session"])],use_container_width=True,
                column_config={"Session":st.column_config.SelectboxColumn("Session ID",options=session_ids+[UNAVAILABLE],required=True),
                    "Baseline length (km)":st.column_config.NumberColumn("Baseline length (km)",format="%.4f"),
                    "Available sessions":st.column_config.TextColumn("Available sessions",help="Only these observation sessions have overlapping data for this station pair.")})
            if single: selected["Use"]=True
            chosen=selected[selected["Use"]].reset_index(drop=True)
            plans=[];pair_error=""
            try: plans=resolve_baselines(chosen,options,single)
            except ValueError as e: pair_error=str(e);st.error(pair_error)
            st.caption(f"{len(coords)} unique stations · {len(candidates)} unique baselines. Lengths are approximate ECEF distances from input coordinates. Choose only a listed available session.")
            if single:
                st.info("All station pairs will be requested; the same-session loop restriction is disabled. Only the baseline processing report is generated. Pairs without overlap are listed as not processed.")
            else:
                st.caption("Selected network vectors must remain open-loop within each session. Only another available observation session can close a network loop.")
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
            a,b,c=st.columns(3)
            freq=a.selectbox("Frequencies",[1,2,3],index=1,key="g3_freq")
            mask=b.number_input("Elevation mask (°)",5,45,15,key="g3_mask")
            systems=c.multiselect("Constellations",["GPS","GLONASS","Galileo","BeiDou","QZSS"],default=["GPS"],key="g3_systems")
            a,b=st.columns(2)
            ratio=DEFAULT_AMBIGUITY_RATIO
            sat=a.number_input("Minimum satellites",4,40,5,key="g3_sat")
            sd=b.number_input("Maximum XYZ SD (m)",.001,2.,.10,.001,format="%.3f",key="g3_sd")
            allow=st.checkbox("Allow float solutions",False,key="g3_float")
            a,b,c=st.columns(3)
            interval=a.selectbox("Processing interval",[0,15,30,60],index=2,key="g3_interval",
                                 format_func=lambda x:"All epochs (slowest)" if x==0 else f"{x} s",
                                 help="Decimates observations before processing. 30 s is normal for static baselines and is much faster than 1 s data.")
            timeout=b.number_input("Time limit per baseline (s)",30,900,120,30,key="g3_timeout")
            max_km=c.number_input("Maximum baseline length (km, 0 = no limit)",0.,5000.,100.,10.,key="g3_maxkm",
                                  help="Longer pairs are listed as 'Not processed' in the report. Broadcast-ephemeris single-baseline processing cannot resolve very long vectors.")
            involved={i for pair in plans for i in (pair["a"],pair["b"]) if i is not None}
            bases={pair["a"] for pair in plans if pair["a"] is not None}
            issues=[f"Occupation {i+1}: {height_errors[i]}" for i in sorted(involved) if i in height_errors]
            atx,aliases=pair_antex({i:models_by_row.get(i) for i in involved})
            # Check GPS patterns used by the chosen number of frequencies; other
            # constellations depend on the RTKLIB build's frequency mapping.
            if "GPS" in systems:
                required=set(["G01","G02","G05"][:freq])
                for i in sorted(involved):
                    m=models_by_row.get(i)
                    if m and not required<=set(m.pco): issues.append(f"Occupation {i+1}: ANTEX lacks GPS pattern(s) {', '.join(sorted(required-set(m.pco)))}")
            if systems!=["GPS"]: st.warning("Multi-constellation antenna signal mapping depends on RTKLIB version. Verify receiver calibrations and solution logs.")
            # Selected fixed controls are passed to the solver only in network mode.
            for i,row in solver.iterrows():
                try:
                    xyz=to_xyz(*explicit_coords.get(row["Station"],row[["Latitude","Longitude","Height"]].to_numpy(float)))
                    solver.loc[i,["X","Y","Z"]]=xyz
                    if row["Station"] in explicit_coords: solver.loc[i,["Latitude","Longitude","Height"]]=explicit_coords[row["Station"]]
                except ValueError:
                    if i in bases: issues.append(f"Occupation {i+1}: base marker position is invalid")
                if i in involved and not np.isfinite(row[["East","North"]].to_numpy(float)).all(): issues.append(f"Occupation {i+1}: invalid horizontal offset")
            for msg in issues: st.error(msg)
            settings={"freq_num":freq,"frequency":{1:"l1",2:"l1+l2",3:"l1+l2+l5"}[freq],"elevation":mask,
                      "navsys":sum({"GPS":1,"GLONASS":4,"Galileo":8,"BeiDou":32,"QZSS":16}[s] for s in systems),
                      "ratio":ratio,"min_sat":sat,"max_std":sd,"float":allow,
                      "interval":int(interval),"timeout":float(timeout),"max_km":float(max_km) if max_km>0 else None,"workers":3}
            proc_meta={**meta,"Processing":"Relative static, combined forward/backward; broadcast ephemeris",
                       "Frequencies":freq,"Constellations":", ".join(systems),"Elevation mask (deg)":mask,
                       "Min ratio":ratio,"Min satellites":sat,"Max SD (m)":sd,"Float allowed":allow,"Catalogue":source,
                       "Processing interval (s)":int(interval) or "All epochs","Time limit per baseline (s)":int(timeout),"Max baseline length (km)":max_km or "No limit",
                       "Workflow":"Single baseline processing only" if single else "Network baseline processing"}
            source_sig=digest(file_sig,solver.to_csv(index=False),chosen.to_csv(index=False),json.dumps(plans),json.dumps(settings),atx,single)
            verified=st.checkbox("I verified the antenna measurement methods, heights, session assignment and base coordinates.",key="g3_proc_verify_"+source_sig[:16])
            if len(plans)>30: st.caption("Large batch: processing is sequential and may take considerable time.")
            sid=st.session_state.setdefault("g3_sid",uuid.uuid4().hex)
            job=_jobs().get(sid)
            running=bool(job and job["state"]=="running")
            if st.button("Process all baselines" if single else "Process selected baselines",key="g3_run",type="primary",
                         disabled=running or not executable() or not plans or bool(issues) or bool(pair_error) or not systems or not verified):
                st.session_state.pop("g3_processed",None)
                st.session_state.pop("g3_last_processing_report",None)
                job=_start_job(sid,source_sig,ob,nb,solver,plans,settings,atx if aliases else None,aliases,proc_meta)
                running=True
            if running:
                st.info("RTKLIB is running in the background. You can leave this page open; the report appears here automatically when it finishes.")
                report_context["shown"]=True
                _job_monitor(sid)
                return
            if job and job["state"] in ("done","failed") and not job["loaded"] and job["sig"]==source_sig:
                job["loaded"]=True
                if job["error"]: st.error(f"Processing stopped early: {job['error']}")
                if job["result"] is not None:
                    st.session_state["g3_processed"]=(source_sig,job["result"])
                    if job["report"] is not None: st.session_state["g3_last_processing_report"]=job["report"]
            if st.session_state.get("g3_processed",(None,))[0]==source_sig:
                df,qc,logs=st.session_state["g3_processed"][1]
                occupations=solver.copy()
                report=st.session_state.get("g3_last_processing_report")
                if not report or report.get("signature")!=source_sig:
                    report=processing_artifacts(proc_meta,df,qc,logs,solver,source_sig)
                    st.session_state["g3_last_processing_report"]=report
                report_context["shown"]=True
                processing_downloads(report)
                if df.empty: st.warning("No baseline accepted. The processing report contains rejection reasons.")
                if single or df.empty: return
            elif "g3_processed" in st.session_state: st.info("Inputs changed; process again for current results.")
        except Exception as e:
            st.error(f"RINEX: {e}")
            return

    if df is None or df.empty: return
    st.subheader("Baseline review and loop closure")
    review=df.copy();review.insert(0,"Use",True)
    chosen=st.data_editor(review,key="g3_review_"+source_sig[:16],disabled=list(df.columns),hide_index=True,use_container_width=True)
    active=chosen.loc[chosen["Use"],list(df.columns)].reset_index(drop=True)
    st.download_button("Export selected vectors (CSV)",active.to_csv(index=False),"GNSS_baselines.csv",key="g3_export_bl")
    if active.empty: st.info("Select at least one baseline.");return
    loops=loop_closures(active)
    if loops.empty: st.info("No network loop in the selected baseline set.")
    else: st.dataframe(loops,hide_index=True,use_container_width=True)
    st.warning(NOTES[1])
    st.subheader("5. Fixed control and least-squares adjustment")
    if constraints is None:
        try: con_mode,con_table=control_editor(active,coords,"g3_import_controls_v2_"+digest(source_sig,station_names(active))[:16],"g3_import_mode")
        except ValueError as e: st.error(str(e));return
        map_network(con_table,active,con_table.loc[con_table[con_mode],"Station"].tolist())
    else:
        con_mode,con_table=constraints
        con_table=con_table[con_table["Station"].isin(station_names(active))].copy()
        st.caption("The fixed-control ticks are taken from the station/session manager. Revisit that section to modify them.")
        st.dataframe(dms_table(con_table),hide_index=True,use_container_width=True)
    conf=st.selectbox("Confidence level",[.90,.95,.99],index=1,format_func=lambda x:f"{x:.0%}",key="g3_conf")
    fixed={}; control_error=""
    try: fixed=fixed_controls(con_table,active,con_mode)
    except Exception as e: control_error=str(e);st.warning(control_error)
    adj_sig=digest(source_sig,active.to_csv(index=False),con_table.to_csv(index=False),con_mode,conf,frame)
    confirmed=st.checkbox("I confirmed the selected controls are independently known marker coordinates, reference frame and covariance assumptions.",key="g3_confirm_"+adj_sig[:16])
    if st.button("Run 3D least-squares adjustment",key="g3_adjust",type="primary",disabled=not confirmed or bool(control_error)):
        st.session_state.pop("g3_adjusted",None)
        try: st.session_state["g3_adjusted"]=(adj_sig,adjust_3d_network(active,fixed,conf))
        except Exception as e: st.error(f"Adjustment failed: {e}")
    if st.session_state.get("g3_adjusted",(None,))[0]!=adj_sig:return
    r=st.session_state["g3_adjusted"][1];s=r["stats"]
    st.subheader("6. Adjusted network and reports")
    a,b,c,d=st.columns(4)
    a.metric("Stations",s["Stations"]);b.metric("DOF",s["Degrees of freedom"]);c.metric("Variance factor",f"{s['Variance factor']:.4f}" if s["Degrees of freedom"] else "N/A");d.metric("Chi-square",s["Chi-square"])
    if s["Chi-square"]=="Failed": st.warning("Global test failed; review weights, residuals and controls before use.")
    if s["Unknown parameters"]==0: st.info("All stations held fixed. This is a residual consistency check, not estimation of new coordinates.")
    st.dataframe(r["stations"][["Station","Status","Latitude (deg)","Longitude (deg)","Ellipsoidal h (m)","sE (mm)","sN (mm)","sU (mm)"]],hide_index=True,use_container_width=True)
    view=r["stations"].rename(columns={"Latitude (deg)":"Latitude","Longitude (deg)":"Longitude","Ellipsoidal h (m)":"Height"})
    map_network(view,active,list(fixed))
    with st.expander("Full coordinates and precision"): st.dataframe(r["stations"],hide_index=True,use_container_width=True)
    with st.expander("Residuals",expanded=True): st.dataframe(r["residuals"],hide_index=True,use_container_width=True)
    with st.expander("Adjustment statistics"): st.dataframe(metadata_table(s).astype(str),hide_index=True)
    meta={**meta,"Constraint":con_mode,"Confidence":f"{conf:.0%}"}
    sections=adjustment_sections(r,active,con_table)
    tables={"Project":metadata_table(meta),"Input baselines":active,"Controls":con_table,"Adjusted coordinates":r["stations"],
            "Residuals":sections[-2][1],"Loop closures":r["loops"],"Statistics":metadata_table(s),
            "Coordinate covariance":r["coordinate_covariance"],"Processing QC":qc}
    if occupations is not None: tables["Occupations"]=occupations
    a,b,c=st.columns(3)
    a.download_button("Download adjustment PDF",pdf_report("3D network adjustment report",meta,sections,NOTES),"GEOADJUST_adjustment.pdf",mime="application/pdf",key="g3_pdf")
    b.download_button("Download adjustment Excel",excel_bytes(tables),"GEOADJUST_adjustment.xlsx",key="g3_xlsx")
    c.download_button("Download coordinate CSV",r["stations"].to_csv(index=False),"GNSS_adjusted_coordinates.csv",key="g3_coordcsv")


def render_gnss(observer=""):
    """Keep the most recent completed processing export accessible even when
    input widgets change, uploads are cleared or a different mode is selected."""
    st.header("3D GNSS Network")
    previous_report_slot=st.empty()
    context={"shown":False}
    try:
        _render_gnss_workflow(observer,context)
    finally:
        report=st.session_state.get("g3_last_processing_report")
        if report and not context["shown"]:
            with previous_report_slot.container():
                processing_downloads(report,last=True)
