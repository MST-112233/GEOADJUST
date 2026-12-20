"""RTKLIB relative static carrier-phase adapter; never falls back to SPP."""
from pathlib import Path
import gzip, io, os, shutil, subprocess, tempfile, re
from datetime import datetime, timedelta
import numpy as np
import pandas as pd
from network_3d import COLS, covariance

MAX_BYTES=150*1024*1024

def file_bytes(upload):
    raw=upload.getvalue()
    if len(raw)>MAX_BYTES: raise ValueError("File exceeds 150 MiB")
    if raw[:2]==b'\x1f\x8b':
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f: raw=f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES: raise ValueError("Decompressed file exceeds 150 MiB")
    return raw

def _epoch(fields, two_digit=False):
    try:
        y,mo,d,h,mi=map(int,fields[:5]); sec=float(fields[5])
        if two_digit: y += 1900 if y>=80 else 2000
        return pd.Timestamp(datetime(y,mo,d,h,mi)+timedelta(seconds=sec))
    except (ValueError,TypeError,IndexError,OverflowError): return None

def _body_times(raw,version):
    first=last=None; body=False
    for line in io.BytesIO(raw):
        if not body:
            if line[60:].strip()==b"END OF HEADER": body=True
            continue
        if version>=3:
            if not line.startswith(b">"): continue
            fields=line[1:].split()
            if len(fields)<8 or fields[6] not in (b"0",b"1"): continue
        else:
            if len(line)<32 or line[:1]!=b" " or line[28:29] not in (b"0",b"1"): continue
            fields=line[:26].split()
            if len(fields)!=6: continue
        t=_epoch(fields,version<3)
        if t is not None:
            if first is None: first=t
            last=t
    return first,last

def inspect_rinex(raw,name,expected):
    lines=raw[:1024*1024].decode("ascii",errors="replace").splitlines()
    if not lines or "RINEX VERSION / TYPE" not in lines[0]: raise ValueError(f"{name}: invalid RINEX header")
    try: version=float(lines[0][:9]); typ=lines[0][20:21]
    except Exception as e: raise ValueError(f"{name}: invalid version") from e
    if not 2<=version<4 or (typ!="O" if expected=="obs" else typ not in "NGHJLPC"):
        raise ValueError(f"{name}: expected RINEX 2/3 {expected}")
    result={"Filename":name,"Version":version,"Station":Path(name).stem[:4].upper(),"X":np.nan,"Y":np.nan,"Z":np.nan,
            "East":0.,"North":0.,"Up":np.nan,"Antenna":"","Antenna serial":"","Receiver":"","Start":"",
            "_start":None,"_end":None,"_system":"GPS"}
    for line in lines[1:]:
        label=line[60:].strip()
        if label=="END OF HEADER":
            if expected=="obs":
                # Use actual observation epoch endpoints where available.
                first,last=_body_times(raw,version)
                result["_start"]=first if first is not None else result["_start"]
                result["_end"]=last if last is not None else result["_end"]
                result["Start"]=str(result["_start"]) if result["_start"] is not None else "Unknown"
            return result
        if label=="MARKER NAME" and line[:60].strip(): result["Station"]=line[:60].strip()
        if label=="APPROX POSITION XYZ":
            result.update(zip(["X","Y","Z"],map(float,line[:60].split()[:3])))
        if label=="ANTENNA: DELTA H/E/N":
            result.update(zip(["Up","East","North"],map(float,line[:60].split()[:3])))
        if label=="ANT # / TYPE":
            result["Antenna"]=line[20:40].strip(); result["Antenna serial"]=line[:20].strip()
        if label=="REC # / TYPE / VERS": result["Receiver"]=line[20:40].strip()
        if label=="TIME OF FIRST OBS":
            result["_start"]=_epoch(line[:43].split())
            result["_system"]=line[48:51].strip() or "GPS"
        if label=="TIME OF LAST OBS": result["_end"]=_epoch(line[:43].split())
    raise ValueError(f"{name}: missing END OF HEADER; decompress Hatanaka files separately")

def executable():
    return shutil.which(os.getenv("RTKLIB_BIN","rnx2rtkp"))

def parse_static_solution(text,base_xyz, min_ratio=3.,allow_float=False,min_sat=5,max_std=.1):
    """RTKLIB XYZ .pos format, GPST date + time. Cross terms are signed sqrt."""
    header=next((l for l in text.splitlines() if l.startswith("%") and "x-ecef" in l.lower()),None)
    if not header or "sdxy" not in header.lower() or "sdyz" not in header.lower() or "sdzx" not in header.lower():
        raise ValueError("Unexpected RTKLIB XYZ covariance output")
    candidates=[]
    for line in text.splitlines():
        if not line.strip() or line.startswith("%"): continue
        p=line.split()
        if len(p)!=15 or not re.match(r"\d{4}/\d{2}/\d{2}$",p[0]):
            raise ValueError("Unexpected static solution record")
        x,y,z,q,ns,sx,sy,sz,sxy,syz,szx,age,ratio=map(float,p[2:])
        if not np.isfinite([x,y,z,q,ns,sx,sy,sz,sxy,syz,szx,age,ratio]).all(): continue
        if q not in (1,2) or (q==2 and not allow_float) or (q==1 and ratio<min_ratio) or ns<min_sat: continue
        if min(sx,sy,sz)<=0 or max(sx,sy,sz)>max_std: continue
        v=np.array([x,y,z])-base_xyz
        signed=lambda a: a*abs(a)
        row=dict(zip(COLS[2:], [*v,sx*sx,signed(sxy),signed(szx),sy*sy,signed(syz),sz*sz]))
        try: covariance(row)
        except (ValueError,np.linalg.LinAlgError): continue
        candidates.append((row,{"Quality":"Fixed" if q==1 else "Float","Satellites":int(ns),"Ratio":ratio,"Age (s)":age,
                               "Max XYZ SD (m)":max(sx,sy,sz),"Epoch GPST":" ".join(p[:2])}))
    if not candidates: raise ValueError("No accepted relative solution: check overlap, NAV, ambiguity, satellite count and precision.")
    if len(candidates)!=1: raise ValueError("Expected one accepted static solution; verify RTKLIB out-solstatic=single.")
    return candidates[0]

def auto_interval(overlap_min):
    """Automatic processing interval (s) from the common observation span."""
    try: m=float(overlap_min)
    except (TypeError,ValueError): return 30
    if not np.isfinite(m): return 30
    return 5 if m<=30 else 15 if m<=120 else 30 if m<=720 else 60

def phase_rms(path):
    """RMS of carrier-phase residuals (m) from the RTKLIB solution-status file."""
    try:
        acc=n=0
        for line in Path(path).read_text(errors="replace").splitlines():
            if not line.startswith("$SAT"): continue
            p=line.split(",")
            if len(p)<10 or int(float(p[9]))!=1: continue
            r=float(p[8])
            if r!=0 and np.isfinite(r): acc+=r*r; n+=1
        return float(np.sqrt(acc/n)) if n else np.nan
    except (OSError,ValueError,IndexError): return np.nan

def _text(v):
    return v.decode("utf-8",errors="replace") if isinstance(v,bytes) else str(v or "")

def _run_one(idx,pair,stations,obs,nav,root,exe,settings,atx,aliases):
    """Process one baseline. Never raises: every outcome is a QC row."""
    tag=f"baseline_{idx+1:03d}"; out=root/(tag+".pos"); cfg=root/(tag+".conf")
    logs={}; row=None
    if isinstance(pair,dict):
        a,b=pair["a"],pair["b"]; sid=pair["session"]; overlap=pair.get("overlap")
        if a is None or b is None:
            # Every requested pair appears in QC, even when no valid data exist.
            return {"ID":tag,"From":pair["From"],"To":pair["To"],"Session":sid,
                    "Result":"Not processed","Reason":pair.get("reason","No usable observation pair"),
                    "Base occupation":np.nan,"Rover occupation":np.nan,"Input overlap (min)":np.nan},None,logs
    else:
        a,b=pair; sid=stations.iloc[a].get("Session",""); overlap=np.nan
    base=stations.iloc[a]; rover=stations.iloc[b]
    summary={"ID":tag,"From":base["Station"],"To":rover["Station"],
             "Base observation":base["Filename"],"Rover observation":rover["Filename"],
             "Session":sid,"Base occupation":a+1,"Rover occupation":b+1,"Input overlap (min)":overlap,
             "Base antenna":base["Antenna"],"Rover antenna":rover["Antenna"],
             "Base calibration":base.get("Calibration",""),"Rover calibration":rover.get("Calibration",""),
             "Base ARP (m)":base.get("ARP (m)",np.nan),"Rover ARP (m)":rover.get("ARP (m)",np.nan)}
    try:
        xyz=base[["X","Y","Z"]].to_numpy(float)
        if not np.isfinite(xyz).all() or not 6e6<np.linalg.norm(xyz)<7e6: raise ValueError("Enter valid base marker ECEF coordinates")
        rxyz=rover[["X","Y","Z"]].to_numpy(float)
        length_km=float(np.linalg.norm(rxyz-xyz)/1000) if np.isfinite(rxyz).all() else np.nan
        summary["Approx. length (km)"]=length_km
        opts={"pos1-posmode":"static","pos1-frequency":settings["frequency"],"pos1-soltype":2,
              "pos1-elmask":settings["elevation"],"pos1-navsys":settings["navsys"],
              "pos1-sateph":"brdc","pos1-ionoopt":"brdc","pos1-tropopt":"saas","pos1-posopt2":"on",
              "pos2-armode":"continuous","pos2-arthres":settings["ratio"],
              "out-solformat":"xyz","out-timesys":"gpst","out-timeform":"hms","out-solstatic":"single",
              "out-outhead":"on","out-outopt":"on","out-fieldsep":"",
              "ant2-postype":"xyz","ant2-pos1":xyz[0],"ant2-pos2":xyz[1],"ant2-pos3":xyz[2]}
        for j,station in [(1,rover),(2,base)]:
            for axis,col in [("e","East"),("n","North"),("u","Up")]:
                val=float(station[col])
                if not np.isfinite(val): raise ValueError("Invalid antenna offset")
                opts[f"ant{j}-antdel{axis}"]=val
            opts[f"ant{j}-anttype"]=aliases.get(b if j==1 else a,"GEOUNCAL")
        if atx: opts["file-rcvantfile"]=str(root/"calibration.atx")
        cfg.write_text("\n".join(f"{k} ={v}" for k,v in opts.items())+"\n",encoding="ascii")
        logs[tag+".conf"]=cfg.read_text()
        cmd=[exe,"-k",str(cfg),"-p","3","-f",str(settings["freq_num"]),"-m",str(settings["elevation"]),
             "-v",str(settings["ratio"]),"-c","-e","-t","-r",*map(str,xyz)]
        # Decimating the processing interval is the biggest speed-up for long static files.
        interval=auto_interval(overlap) if not settings.get("interval") else int(settings["interval"])
        summary["Interval (s)"]=interval
        cmd+=["-ti",str(interval),"-y","2","-o",str(out),obs[b],obs[a],*nav]
        # No user time limit; a fixed safety cap only protects the server from a hung process.
        proc=subprocess.run(cmd,cwd=root,capture_output=True,text=True,errors="replace",timeout=settings.get("timeout",7200))
        logs[tag+".log"]=proc.stdout+"\n"+proc.stderr
        if out.exists(): logs[tag+".pos"]=out.read_text(errors="replace")
        if proc.returncode!=0 or not out.exists(): raise ValueError(f"RTKLIB failed (exit {proc.returncode})")
        r,quality=parse_static_solution(logs[tag+".pos"],xyz,settings["ratio"],settings["float"],settings["min_sat"],settings["max_std"])
        row={"From":base["Station"],"To":rover["Station"],**r,"ID":tag,"Session":sid}
        summary.update(quality,Result="Accepted",**{"RMS (m)":phase_rms(root/(tag+".pos.stat"))})
    except subprocess.TimeoutExpired as e:
        summary.update(Result="Rejected",Reason=f"RTKLIB exceeded the {e.timeout:g} s safety limit for this baseline (very long vector or file); use a larger interval")
        logs[tag+".log"]=_text(e.stdout)+"\n"+_text(e.stderr)+"\n"+summary["Reason"]
        if out.exists(): logs[tag+".partial.pos"]=out.read_text(errors="replace")
    except Exception as e:  # a worker must never take down the whole batch
        summary.update(Result="Rejected",Reason=f"{type(e).__name__}: {e}")
        logs.setdefault(tag+".log",str(e))
    return summary,row,logs

def process_pairs(obs_raw,nav_raw,stations,pairs,settings,progress=None,atx=None,aliases=None,partial=None):
    """Run all baselines (several rnx2rtkp processes in parallel).

    progress(fraction) is called from the calling thread only.
    partial(qc_rows) is optional and receives the QC rows finished so far.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    exe=executable()
    if not exe: raise RuntimeError("rnx2rtkp is not installed or not on PATH")
    aliases=aliases or {}
    results={}
    with tempfile.TemporaryDirectory(prefix="geoadjust_") as tmp:
        root=Path(tmp)
        obs=[]
        for i,raw in enumerate(obs_raw):
            p=root/f"obs{i}.obs"; p.write_bytes(raw); obs.append(str(p))
        nav=[]
        for i,raw in enumerate(nav_raw):
            p=root/f"nav{i}.nav"; p.write_bytes(raw); nav.append(str(p))
        if atx:
            p=root/"calibration.atx"; p.write_bytes(atx)
        workers=max(1,min(int(settings.get("workers",3)),len(pairs) or 1,os.cpu_count() or 1))
        done=0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures={pool.submit(_run_one,idx,pair,stations,obs,nav,root,exe,settings,atx,aliases):idx for idx,pair in enumerate(pairs)}
            for fut in as_completed(futures):
                idx=futures[fut]
                try: results[idx]=fut.result()
                except Exception as e:
                    results[idx]=({"ID":f"baseline_{idx+1:03d}","Result":"Rejected","Reason":f"{type(e).__name__}: {e}"},None,{})
                done+=1
                if progress: progress(done/len(pairs))
                if partial: partial([results[k][0] for k in sorted(results)])
    rows=[];qc=[];logs={}
    for idx in sorted(results):
        s,r,l=results[idx]
        qc.append(s)
        if r is not None: rows.append(r)
        logs.update(l)
    return pd.DataFrame(rows,columns=COLS+["ID","Session"]),pd.DataFrame(qc),logs
