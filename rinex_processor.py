"""RTKLIB relative static carrier-phase adapter; never falls back to SPP."""
from pathlib import Path
import gzip, io, os, shutil, subprocess, tempfile, re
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

def inspect_rinex(raw,name,expected):
    lines=raw[:1024*1024].decode("ascii",errors="replace").splitlines()
    if not lines or "RINEX VERSION / TYPE" not in lines[0]: raise ValueError(f"{name}: invalid RINEX header")
    try: version=float(lines[0][:9]); typ=lines[0][20:21]
    except Exception as e: raise ValueError(f"{name}: invalid version") from e
    if not 2<=version<4 or (typ!="O" if expected=="obs" else typ not in "NGHJLPC"):
        raise ValueError(f"{name}: expected RINEX 2/3 {expected}")
    result={"Filename":name,"Version":version,"Station":Path(name).stem[:4].upper(),"X":np.nan,"Y":np.nan,"Z":np.nan,
            "East":0.,"North":0.,"Up":0.,"Antenna":"","Start":"","End":""}
    for line in lines[1:]:
        label=line[60:].strip()
        if label=="END OF HEADER": return result
        if label=="MARKER NAME" and line[:60].strip(): result["Station"]=line[:60].strip()
        if label=="APPROX POSITION XYZ":
            result.update(zip(["X","Y","Z"],map(float,line[:60].split()[:3])))
        if label=="ANTENNA: DELTA H/E/N":
            result.update(zip(["Up","East","North"],map(float,line[:60].split()[:3])))
        if label=="ANT # / TYPE": result["Antenna"]=line[20:40].strip()
        if label=="TIME OF FIRST OBS": result["Start"]=line[:60].strip()
        if label=="TIME OF LAST OBS": result["End"]=line[:60].strip()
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

def process_pairs(obs_raw,nav_raw,stations,pairs,settings,progress=None,atx=None):
    exe=executable()
    if not exe: raise RuntimeError("rnx2rtkp is not installed or not on PATH")
    rows=[]; qc=[]; logs={}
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
        for idx,(a,b) in enumerate(pairs):
            base=stations.iloc[a]; rover=stations.iloc[b]
            tag=f"baseline_{idx+1:03d}"; out=root/(tag+".pos"); cfg=root/(tag+".conf")
            summary={"ID":tag,"From":base["Station"],"To":rover["Station"],
                     "Base observation":base["Filename"],"Rover observation":rover["Filename"]}
            try:
                xyz=base[["X","Y","Z"]].to_numpy(float)
                if not np.isfinite(xyz).all() or not 6e6<np.linalg.norm(xyz)<7e6: raise ValueError("Enter valid base marker ECEF coordinates")
                opts={"pos1-posmode":"static","pos1-frequency":settings["frequency"],"pos1-soltype":2,
                      "pos1-elmask":settings["elevation"],"pos1-navsys":settings["navsys"],
                      "pos1-sateph":"brdc","pos1-ionoopt":"brdc","pos1-tropopt":"saas",
                      "pos2-armode":"continuous","pos2-arthres":settings["ratio"],
                      "out-solformat":"xyz","out-timesys":"gpst","out-timeform":"hms","out-solstatic":"single",
                      "out-outhead":"on","out-outopt":"on","out-fieldsep":"",
                      "ant2-postype":"xyz","ant2-pos1":xyz[0],"ant2-pos2":xyz[1],"ant2-pos3":xyz[2]}
                for j,station in [(1,rover),(2,base)]:
                    for axis,col in [("e","East"),("n","North"),("u","Up")]:
                        val=float(station[col])
                        if not np.isfinite(val): raise ValueError("Invalid antenna offset")
                        opts[f"ant{j}-antdel{axis}"]=val
                    if atx: opts[f"ant{j}-anttype"]=str(station["Antenna"]).replace("\n","").replace("\r","")
                if atx: opts["file-rcvantfile"]=str(root/"calibration.atx")
                cfg.write_text("\n".join(f"{k} ={v}" for k,v in opts.items())+"\n",encoding="ascii")
                cmd=[exe,"-k",str(cfg),"-p","3","-f",str(settings["freq_num"]),"-m",str(settings["elevation"]),
                     "-v",str(settings["ratio"]),"-c","-e","-t","-r",*map(str,xyz),"-o",str(out),obs[b],obs[a],*nav]
                proc=subprocess.run(cmd,cwd=root,capture_output=True,text=True,errors="replace",timeout=180)
                logs[tag+".log"]=proc.stdout+"\n"+proc.stderr
                logs[tag+".conf"]=cfg.read_text()
                if out.exists(): logs[tag+".pos"]=out.read_text(errors="replace")
                if proc.returncode!=0 or not out.exists(): raise ValueError(f"RTKLIB failed (exit {proc.returncode})")
                r,quality=parse_static_solution(logs[tag+".pos"],xyz,settings["ratio"],settings["float"],settings["min_sat"],settings["max_std"])
                rows.append({"From":base["Station"],"To":rover["Station"],**r})
                summary.update(quality,Result="Accepted")
            except (ValueError,OSError,subprocess.TimeoutExpired) as e:
                summary.update(Result="Rejected",Reason=str(e))
            qc.append(summary)
            if progress: progress((idx+1)/len(pairs))
    return pd.DataFrame(rows,columns=COLS),pd.DataFrame(qc),logs
