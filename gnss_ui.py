"""GEOADJUST GNSS workspace; import this module from the existing app.py."""
import hashlib, io, json, zipfile
import numpy as np
import pandas as pd
import streamlit as st
from network_3d import COLS, normalize_baselines, station_names, loop_closures, adjust_3d_network
from rinex_processor import file_bytes, inspect_rinex, process_pairs, executable
from gnss_sessions import (to_xyz,to_llh,group_occupations,candidate_pairs,validate_pairs,
                           control_defaults,fixed_controls)
from gnss_antenna import (METHODS,GEOMETRY,GEOMETRY_COLUMNS,load_catalog,download_catalog,
                          parse_atx,select_model,geometry_for,parse_geometry,reduce_height,pair_antex)
from gnss_reports import (excel_bytes,pdf_report,metadata_table,vector_summary,
                          processing_sections,adjustment_sections)

NOTES=["Coordinates are marker coordinates. Latitude/longitude are decimal degrees; height is ellipsoidal metres. WGS84 ellipsoid conversion only; no datum or epoch transformation.",
       "Baseline covariance blocks are treated as independent. Baselines sharing occupations may be correlated; precision, loop closure and global tests are conditional on this assumption.",
       "Fixed controls are hard constraints. Coordinate uncertainty is a priori, conditioned on exact fixed controls; a passed test is not independent proof of accuracy."]

def digest(*things):
    h=hashlib.sha256()
    for t in things:
        if not isinstance(t,bytes): t=str(t).encode()
        h.update(len(t).to_bytes(8,"big")); h.update(t)
    return h.hexdigest()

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
    return {"Latitude":st.column_config.NumberColumn("Latitude (°)",format="%.9f",min_value=-90.,max_value=90.),
            "Longitude":st.column_config.NumberColumn("Longitude (°)",format="%.9f",min_value=-180.,max_value=180.),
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
                         customdata=subset["Height"],hovertemplate="%{text}<br>Lat %{y:.8f}°<br>Lon %{x:.8f}°<br>h %{customdata:.3f} m<extra></extra>"))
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
    table=st.data_editor(control_defaults(edges,coords),key=key,hide_index=True,disabled=["Station"],column_config=coordinate_columns(),use_container_width=True)
    return mode,table

def choose_model(row,models,key_prefix):
    name=str(row["Antenna"]); serial=str(row["Antenna serial"])
    model=select_model(models,name,serial); geometry=geometry_for(name)
    source=(f"ANTEX: {model.name} / {model.source}" if model else "Model geometry from supplied receiver list" if geometry else "Unknown antenna")
    with st.expander(f"{row['Occupation']} · {row['Station']} · {name or 'Unknown'} — {source}",expanded=not model and geometry is None):
        st.caption("A matching ANTEX applies frequency-dependent phase-centre offsets and variations. A geometry CSV only supplies a nominal vertical correction.")
        a,b=st.columns(2)
        atx=a.file_uploader("Override / assign ANTEX for this occupation",type=["atx","gz"],key=key_prefix+"_atx")
        geo=b.file_uploader("Antenna geometry CSV (metres)",type=["csv"],key=key_prefix+"_geo")
        if atx:
            model=select_model(uploaded_atx(atx.getvalue(),atx.name),name,serial)
            if model is None: raise ValueError(f"{row['Occupation']}: uploaded ATX does not match {name!r}. Edit antenna type to its exact ANTEX type and radome.")
        if geo: geometry=parse_geometry(geo.getvalue(),name)
        if geometry:
            st.dataframe(pd.DataFrame([[name,*geometry]],columns=GEOMETRY_COLUMNS),hide_index=True,use_container_width=True)
        if model:
            st.caption(f"Matched calibration: {model.name} | {model.source} | frequencies: {', '.join(model.pco)}")
        else:
            st.warning("No full ANTEX calibration. Nominal geometry is not frequency-dependent and has no PCV.")
        uncalibrated=False
        if not model and geometry is None:
            uncalibrated=st.checkbox("Allow processing without phase-centre calibration (ARP only)",key=key_prefix+"_uncal")
    return model,geometry,uncalibrated

def processing_downloads(meta,baselines,qc,logs,stations):
    summary=vector_summary(baselines,qc,stations)
    sections=processing_sections(baselines,qc,stations,summary)
    st.subheader("4. Baseline processing & quality control")
    a,b,c=st.columns(3)
    a.metric("Attempted",len(qc));b.metric("Accepted",len(baselines));c.metric("Rejected",len(qc)-len(baselines))
    if not summary.empty: st.dataframe(summary,hide_index=True,use_container_width=True)
    st.dataframe(qc,hide_index=True,use_container_width=True)
    notes=NOTES[:2]+["H SD = sqrt(sigma_E² + sigma_N²), V SD = sigma_U, both from reported baseline covariance rotated at the base marker. No confidence multiplier applied.",
            "Baseline azimuth, ellipsoid distance and height difference use the input base coordinate plus the processed vector; not adjusted coordinates. RMS, PDOP and tracking plots are not available in the single-static XYZ solution and are not fabricated.",
            "Manual antenna geometry uses a nominal scalar phase-centre correction without PCV. See occupation calibration status. ANTEX correction support depends on the RTKLIB build and signal mapping."]
    xlsx={"Project":metadata_table(meta),"Summary":summary,"Processing QC":qc,"Vectors":baselines,
          "Occupations":stations.drop(columns=["X","Y","Z"],errors="ignore")}
    z=io.BytesIO()
    with zipfile.ZipFile(z,"w",zipfile.ZIP_DEFLATED) as archive:
        for name,content in logs.items(): archive.writestr(name,content)
    a,b,c=st.columns(3)
    a.download_button("Download processing PDF",pdf_report("GNSS baseline processing report",meta,sections,notes),"GEOADJUST_baseline_processing.pdf",mime="application/pdf",key="g3_processing_pdf")
    b.download_button("Download processing Excel",excel_bytes(xlsx),"GEOADJUST_baseline_processing.xlsx",key="g3_processing_excel")
    c.download_button("Download solver logs",z.getvalue(),"GNSS_processing_logs.zip",key="g3_logs")

def render_gnss(observer=""):
    st.header("3D GNSS Network")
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
            st.caption(source+" — verify the calibration reference frame matches the coordinates and orbit products. No datum conversion is performed.")
            if not models: st.warning("No absolute antenna catalogue available. Use per-occupation ATX or nominal geometry.")
            st.download_button("Antenna geometry CSV template",pd.DataFrame([["TS30",.13,.0811,0.]],columns=GEOMETRY_COLUMNS).to_csv(index=False),"antenna_geometry_template.csv",key="g3_geo_template")
            st.caption("CSV values in metres: radius, nominal phase-centre height above ARP, signed ARP-minus-bottom measuring-point height. Confirm geometry using receiver documentation.")
            st.subheader("2. Station / session manager")
            rows=[]
            groups=group_occupations(info)
            for i,x in enumerate(info):
                lat,lon,h=to_llh(np.array([x[k] for k in "XYZ"],float))
                method=METHODS[0] if np.isfinite(x["Up"]) else METHODS[1]
                rows.append({"Occupation":i+1,"Session":groups[i],"Station":x["Station"],"Filename":x["Filename"],"Latitude":lat,"Longitude":lon,"Height":h,
                             "Antenna":x["Antenna"],"Antenna serial":x["Antenna serial"],"Receiver":x["Receiver"],"Method":method,
                             "Measured (m)":x["Up"],"Header ARP (m)":x["Up"],"East":x["East"],"North":x["North"],"Start":x["Start"]})
            st.caption("Edit station, file display name, session, marker coordinates and antenna information. Filename changes are labels only; the original uploaded observation stays attached to its occupation ID. RINEX height is automatically read when available. To enter a pole height (e.g. 2.000 m), select Vertical to ARP / mounting base and enter Measured / pole height.")
            session=st.data_editor(pd.DataFrame(rows),key="g3_sessions_"+file_sig,hide_index=True,
                      disabled=["Occupation","Receiver","Header ARP (m)","Start"],use_container_width=True,
                      column_config={**coordinate_columns(),"Session":st.column_config.TextColumn("Session ID"),
                           "Method":st.column_config.SelectboxColumn("Antenna height method",options=METHODS,required=True),
                           "Measured (m)":st.column_config.NumberColumn("Measured / pole height (m)",min_value=0.,max_value=100.,format="%.4f"),
                           "Header ARP (m)":st.column_config.NumberColumn("RINEX ARP (m)",format="%.4f"),
                           "East":st.column_config.NumberColumn("East offset (m)",format="%.4f"),
                           "North":st.column_config.NumberColumn("North offset (m)",format="%.4f")})
            for c in ["Station","Filename","Session","Antenna","Antenna serial"]:
                session[c]=session[c].fillna("").astype(str).str.strip()
            if (session[["Station","Filename","Session"]]=="").any().any(): raise ValueError("Station, filename and session cannot be empty")
            coords=first_coords(session)
            st.markdown("**Antenna calibration and height reduction**")
            models_by_row={}; height_errors={}; solver=session.copy()
            for i,row in session.iterrows():
                try:
                    model,geo,uncal=choose_model(row,models,"g3_ant_"+file_sig+"_"+str(i))
                    up,arp,method=reduce_height(row["Method"],row["Measured (m)"],row["Header ARP (m)"],model,geo,uncal)
                    models_by_row[i]=model
                    solver.loc[i,"Up"]=up;solver.loc[i,"ARP (m)"]=arp
                    if row["Method"]==METHODS[0]: solver.loc[i,"Measured (m)"]=row["Header ARP (m)"]
                    solver.loc[i,"Calibration"]=method+(f" — {model.name} / {model.source}" if model else "")
                except Exception as e:
                    height_errors[i]=str(e)
                    st.warning(f"Occupation {i+1}: {e}")
                    solver.loc[i,"Calibration"]="Unresolved"
            st.dataframe(solver.reindex(columns=["Occupation","Station","Method","Measured (m)","ARP (m)","Up","Calibration"]),
                         column_config={"Up":st.column_config.NumberColumn("Solver Up (m)",format="%.4f")},hide_index=True,use_container_width=True)
            st.caption("ANTEX mode: solver Up = ARP height; RTKLIB applies PCO/PCV separately. Nominal geometry mode: solver Up = ARP + scalar phase-centre height. No double correction.")
            st.markdown("**Session baselines**")
            candidates=candidate_pairs(session,info)
            if candidates.empty:
                st.error("No overlapping different-station occupations in the same session. Verify session IDs and observation times.")
                return
            pair_key=digest(file_sig,candidates.drop(columns=["Use","Approx. length (m)"]).to_csv(index=False))[:20]
            selected=st.data_editor(candidates,key="g3_pairs_"+pair_key,hide_index=True,disabled=[c for c in candidates if c!="Use"],use_container_width=True)
            chosen=selected[selected["Use"]].reset_index(drop=True)
            pair_error=""
            try: pairs=validate_pairs(chosen)
            except ValueError as e: pairs=[]; pair_error=str(e); st.error(pair_error)
            st.caption("Each session is an open-loop forest. The default selects short overlapping vectors without cycles. Repeated occupations in subsequent sessions can close an earlier network loop.")
            if not chosen.empty:
                constraints=control_editor(chosen,coords,"g3_pre_controls_"+digest(pair_key,chosen[["From","To"]].to_csv(index=False),repr(coords))[:20],"g3_pre_mode")
                con_mode,con_table=constraints
                extra=pd.DataFrame([{"Station":n,**dict(zip(["Latitude","Longitude","Height"],v))} for n,v in coords.items() if n not in set(con_table["Station"])])
                map_network(pd.concat([con_table,extra],ignore_index=True),chosen,con_table.loc[con_table[con_mode],"Station"].tolist())
            else:
                st.info("Select at least one baseline.")
                return
            st.subheader("3. Static processing settings")
            a,b,c=st.columns(3)
            freq=a.selectbox("Frequencies",[1,2,3],index=1,key="g3_freq")
            mask=b.number_input("Elevation mask (°)",5,45,15,key="g3_mask")
            systems=c.multiselect("Constellations",["GPS","GLONASS","Galileo","BeiDou","QZSS"],default=["GPS"],key="g3_systems")
            a,b,c=st.columns(3)
            ratio=a.number_input("Minimum ambiguity ratio",1.,10.,3.,.1,key="g3_ratio")
            sat=b.number_input("Minimum satellites",4,40,5,key="g3_sat")
            sd=c.number_input("Maximum XYZ SD (m)",.001,2.,.10,.001,format="%.3f",key="g3_sd")
            allow=st.checkbox("Allow float solutions",False,key="g3_float")
            involved={i for pair in pairs for i in pair}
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
            # The selected fixed control coordinates also become solver base coordinates.
            selected_controls=con_table[con_table[con_mode]]
            explicit_coords={r["Station"]:r[["Latitude","Longitude","Height"]].to_numpy(float) for _,r in selected_controls.iterrows()}
            for i,row in solver.iterrows():
                try:
                    xyz=to_xyz(*explicit_coords.get(row["Station"],row[["Latitude","Longitude","Height"]].to_numpy(float)))
                    solver.loc[i,["X","Y","Z"]]=xyz
                    if row["Station"] in explicit_coords: solver.loc[i,["Latitude","Longitude","Height"]]=explicit_coords[row["Station"]]
                except ValueError:
                    if i in {a for a,b in pairs}: issues.append(f"Occupation {i+1}: base marker position is invalid")
                if i in involved and not np.isfinite(row[["East","North"]].to_numpy(float)).all(): issues.append(f"Occupation {i+1}: invalid horizontal offset")
            for msg in issues: st.error(msg)
            settings={"freq_num":freq,"frequency":{1:"l1",2:"l1+l2",3:"l1+l2+l5"}[freq],"elevation":mask,
                      "navsys":sum({"GPS":1,"GLONASS":4,"Galileo":8,"BeiDou":32,"QZSS":16}[s] for s in systems),
                      "ratio":ratio,"min_sat":sat,"max_std":sd,"float":allow}
            proc_meta={**meta,"Processing":"Relative static, combined forward/backward; broadcast ephemeris",
                       "Frequencies":freq,"Constellations":", ".join(systems),"Elevation mask (deg)":mask,
                       "Min ratio":ratio,"Min satellites":sat,"Max SD (m)":sd,"Float allowed":allow,"Catalogue":source}
            source_sig=digest(file_sig,solver.to_csv(index=False),chosen.to_csv(index=False),json.dumps(settings),atx)
            verified=st.checkbox("I verified the antenna measurement methods, heights, session assignment and base coordinates.",key="g3_proc_verify_"+source_sig[:16])
            if st.button("Process selected baselines",key="g3_run",type="primary",disabled=not executable() or not pairs or bool(issues) or not systems or not verified or len(pairs)>30):
                st.session_state.pop("g3_processed",None)
                bar=st.progress(0.)
                with st.spinner("Running RTKLIB relative static processing"):
                    vectors,quality,logs=process_pairs(ob,nb,solver,pairs,settings,bar.progress,atx if aliases else None,aliases)
                    overlap={(int(r["Base occupation"]),int(r["Rover occupation"])):r["Overlap (min)"] for _,r in chosen.iterrows()}
                    quality["Input overlap (min)"]=[overlap.get((int(a),int(b)),np.nan) for a,b in zip(quality["Base occupation"],quality["Rover occupation"])]
                st.session_state["g3_processed"]=(source_sig,(vectors,quality,logs))
            if len(pairs)>30: st.error("Select no more than 30 baselines per batch.")
            if st.session_state.get("g3_processed",(None,))[0]==source_sig:
                df,qc,logs=st.session_state["g3_processed"][1]
                occupations=solver.copy()
                processing_downloads(proc_meta,df,qc,logs,solver)
                if df.empty: st.error("No baseline accepted. Review the processing report and logs."); return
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
        con_mode,con_table=control_editor(active,coords,"g3_import_controls_"+digest(source_sig,station_names(active))[:16],"g3_import_mode")
        map_network(con_table,active,con_table.loc[con_table[con_mode],"Station"].tolist())
    else:
        con_mode,con_table=constraints
        con_table=con_table[con_table["Station"].isin(station_names(active))].copy()
        st.caption("The fixed-control ticks are taken from the station/session manager. Revisit that section to modify them.")
        st.dataframe(con_table,hide_index=True,use_container_width=True)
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
