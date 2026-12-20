"""Occupation grouping, independent same-session vectors and minimum datum control."""
import math, re
from itertools import combinations
import numpy as np
import pandas as pd
from network_3d import station_names

def to_xyz(lat,lon,h):
    from pyproj import Transformer
    v=np.array([lat,lon,h],float)
    if not np.isfinite(v).all() or not -90<=v[0]<=90 or not -180<=v[1]<=180: raise ValueError("Invalid latitude / longitude / ellipsoidal height")
    xyz=np.array(Transformer.from_crs(4979,4978,always_xy=True).transform(v[1],v[0],v[2]))
    if not 6e6<np.linalg.norm(xyz)<7e6: raise ValueError("Invalid marker coordinates")
    return xyz

def to_llh(xyz):
    from pyproj import Transformer
    if not np.isfinite(xyz).all() or not 6e6<np.linalg.norm(xyz)<7e6: return [np.nan]*3
    lon,lat,h=Transformer.from_crs(4978,4979,always_xy=True).transform(*xyz)
    return [lat,lon,h]

def decimal_to_dms(value, axis):
    """DDD MM SS.sssss + hemisphere; round before splitting to carry 60 seconds."""
    limit=90 if axis=="lat" else 180
    try: v=float(value)
    except (ValueError,TypeError): return ""
    if not math.isfinite(v): return ""
    if abs(v)>limit: raise ValueError(f"Invalid {axis} coordinate")
    hemi=("S" if math.copysign(1,v)<0 else "N") if axis=="lat" else ("W" if math.copysign(1,v)<0 else "E")
    ticks=round(abs(v)*3600*100000)
    d,rest=divmod(ticks,3600*100000); m,sec=divmod(rest,60*100000)
    return f"{d:d} {m:02d} {sec/100000:08.5f} {hemi}"

def dms_to_decimal(value, axis):
    """Parse DDD MM SS, sign or N/S/E/W; also accept decimal degrees."""
    if value is None or pd.isna(value) or not str(value).strip(): return np.nan
    t=str(value).strip().upper()
    t=t.translate(str.maketrans({c:" " for c in "°º'′"+chr(34)+"″"}))
    hm=re.search(r"([NSEW])$",t)
    hemi=hm.group(1) if hm else None
    if hemi:
        t=t[:hm.start()].strip()
        if hemi not in (("N","S") if axis=="lat" else ("E","W")): raise ValueError(f"Incorrect hemisphere for {axis}")
    parts=t.split()
    if len(parts) not in (1,3): raise ValueError(f"Enter {axis} as DDD MM SS.sssss with hemisphere or sign")
    try: vals=[float(v) for v in parts]
    except ValueError: raise ValueError(f"Invalid {axis} coordinate") from None
    if not np.isfinite(vals).all(): raise ValueError(f"Invalid {axis} coordinate")
    negative=parts[0].startswith("-")
    if hemi and ((negative and hemi in ("N","E")) or (parts[0].startswith("+") and hemi in ("S","W"))):
        raise ValueError(f"Conflicting sign and hemisphere in {axis}")
    if len(vals)==3:
        deg,m,sec=vals
        if abs(deg)!=int(abs(deg)) or not 0<=m<60 or not 0<=sec<60: raise ValueError(f"Invalid {axis}: minutes/seconds must be under 60")
        mag=abs(deg)+m/60+sec/3600
    else: mag=abs(vals[0])
    if mag>(90 if axis=="lat" else 180): raise ValueError(f"Invalid {axis} coordinate range")
    return -mag if negative or hemi in ("S","W") else mag

def dms_table(table):
    out=table.copy()
    for col,axis in [("Latitude","lat"),("Longitude","lon")]:
        out[col]=out[col].map(lambda v: decimal_to_dms(v,axis))
    return out

def decimal_table(table):
    out=table.copy()
    for col,axis in [("Latitude","lat"),("Longitude","lon")]:
        values=[]
        for _,r in out.iterrows():
            try: values.append(dms_to_decimal(r[col],axis))
            except ValueError as e: raise ValueError(f"{r.get('Station','Station')}: {e}") from e
        out[col]=values
    return out

def group_occupations(info):
    """Greedy grouping by a shared common time interval (not mere transitive overlap)."""
    groups=[]; out={}
    for i in sorted(range(len(info)),key=lambda i:(info[i]["_start"] or pd.Timestamp.max,i)):
        s,e,t=info[i]["_start"],info[i]["_end"],info[i]["_system"]
        assigned=False
        if s is not None and e is not None and s<e:
            for n,g in enumerate(groups):
                a,b,system=g
                if a is not None and b is not None and t==system and max(a,s)<min(b,e):
                    groups[n]=(max(a,s),min(b,e),t); out[i]=str(n+1); assigned=True; break
        if not assigned: groups.append((s,e,t)); out[i]=str(len(groups))
    return [out[i] for i in range(len(info))]

def overlap_seconds(a,b):
    if a["_system"]!=b["_system"] or any(x is None for x in [a["_start"],a["_end"],b["_start"],b["_end"]]): return 0.
    return max(0.,(min(a["_end"],b["_end"])-max(a["_start"],b["_start"])).total_seconds())

class Forest:
    def __init__(self): self.parent={}
    def root(self,x):
        self.parent.setdefault(x,x)
        while self.parent[x]!=x: x=self.parent[x]
        return x
    def add(self,a,b):
        x,y=self.root(a),self.root(b)
        if x==y: return False
        self.parent[y]=x; return True

UNAVAILABLE="No common session"
BASELINE_COLUMNS=["Use","From","To","Session","Baseline length (km)"]
USER_SESSIONS=[str(i) for i in range(1,6)]

def session_key(x):
    return (0,int(x)) if str(x).isdigit() else (1,str(x))

def session_options(options):
    """Sessions 1-5 are always selectable; extra detected sessions are appended."""
    found={sid for opts in options.values() for sid in opts}
    return sorted(set(USER_SESSIONS)|found,key=session_key)

def baseline_catalog(stations,info):
    """Exactly one row per unordered station pair, with real occupation choices.

    Session IDs are inferred from chronologically grouped occupations. An earlier
    long occupation may support a later session only if it actually overlaps the
    later occupation. For each pair/session, the longest overlap is selected,
    with stable occupation-index tie breaking.
    """
    groups=group_occupations(info)
    names=sorted(set(stations["Station"]))
    by_name={n:[] for n in names}
    for i,n in enumerate(stations["Station"]): by_name[n].append(i)
    options={}; rows=[]
    for a,b in combinations(names,2):
        alternatives={}
        for i in by_name[a]:
            for j in by_name[b]:
                overlap=overlap_seconds(info[i],info[j])
                if overlap<=0: continue
                later=max((i,j),key=lambda k:(info[k]["_start"],k))
                sid=groups[later] if groups[i]!=groups[j] else groups[i]
                choice={"a":i,"b":j,"session":sid,"overlap":overlap/60,
                        "From":a,"To":b}
                old=alternatives.get(sid)
                if old is None or (choice["overlap"],-i,-j)>(old["overlap"],-old["a"],-old["b"]):
                    alternatives[sid]=choice
        options[(a,b)]=alternatives
        ordered=sorted(alternatives,key=lambda k:(-alternatives[k]["overlap"],session_key(k)))
        row={"Use":False,"From":a,"To":b,"Session":ordered[0] if ordered else UNAVAILABLE,"Baseline length (km)":np.nan}
        if ordered:
            chosen=alternatives[ordered[0]]
            try: row["Baseline length (km)"]=np.linalg.norm(to_xyz(*stations.iloc[chosen["a"]][["Latitude","Longitude","Height"]])-to_xyz(*stations.iloc[chosen["b"]][["Latitude","Longitude","Height"]]))/1000
            except (ValueError,TypeError): pass
        else:
            try: row["Baseline length (km)"]=np.linalg.norm(to_xyz(*stations.iloc[by_name[a][0]][["Latitude","Longitude","Height"]])-to_xyz(*stations.iloc[by_name[b][0]][["Latitude","Longitude","Height"]]))/1000
            except (ValueError,TypeError): pass
        rows.append(row)
    df=pd.DataFrame(rows,columns=BASELINE_COLUMNS)
    forests={}
    # Prefer shorter vectors, then a real alternate session if the first closes a cycle.
    for i,row in df.sort_values(["Baseline length (km)","From","To"],na_position="last").iterrows():
        opts=options[(row["From"],row["To"])]
        for sid in sorted(opts,key=lambda k:(-opts[k]["overlap"],session_key(k))):
            if forests.setdefault(sid,Forest()).add(row["From"],row["To"]):
                df.at[i,"Use"]=True;df.at[i,"Session"]=sid;break
    return df,options

def candidate_pairs(stations,info):
    """Public table; use baseline_catalog when occupation choices are needed."""
    return baseline_catalog(stations,info)[0]

def resolve_baselines(selected,options,single=False):
    """Resolve editable session choices to occupation indices; never fabricate overlap."""
    forests={};seen=set();plan=[]
    for idx,row in selected.reset_index(drop=True).iterrows():
        a,b,sid=row["From"],row["To"],str(row["Session"])
        k=(a,b)
        if a>=b or k in seen: raise ValueError(f"Duplicate or reverse baseline: {a} – {b}")
        seen.add(k); alt=options.get(k,{})
        if not alt:
            if single:
                plan.append({"a":None,"b":None,"session":UNAVAILABLE,"overlap":None,
                             "From":a,"To":b,"reason":"No overlapping observation files in the same time system"})
                continue
            raise ValueError(f"{a} – {b}: no overlapping observation session; untick this baseline.")
        if sid not in alt:
            raise ValueError(f"{a} – {b}: session {sid} has no overlapping observations for this pair. Available session(s): {', '.join(sorted(alt,key=session_key))}.")
        if not single and not forests.setdefault(sid,Forest()).add(a,b):
            raise ValueError(f"Session {sid} contains a closed loop ({a} – {b}). Untick a baseline or choose another available session.")
        plan.append(dict(alt[sid]))
    return plan

def validate_pairs(selected,options,single=False):
    return resolve_baselines(selected,options,single)

def components(df):
    f=Forest()
    for a,b in zip(df["From"],df["To"]): f.add(a,b)
    groups={}
    for s in station_names(df): groups.setdefault(f.root(s),[]).append(s)
    return list(groups.values())

def control_defaults(df,coords):
    groups=components(df); minimum=set(); maximum=set()
    for group in groups:
        valid=[s for s in group if s in coords and np.isfinite(coords[s]).all()]
        minimum.update(valid[:1]); maximum.update(valid[:2])
    return pd.DataFrame([{"Station":s,"Minimum":s in minimum,"Maximum":s in maximum,
                         **dict(zip(["Latitude","Longitude","Height"],coords.get(s,[np.nan]*3)))} for s in station_names(df)])

def fixed_controls(controls,df,mode):
    active=set(station_names(df))
    picked=controls[controls[mode].astype(bool)&controls["Station"].isin(active)]
    fixed={r["Station"]:to_xyz(r["Latitude"],r["Longitude"],r["Height"]) for _,r in picked.iterrows()}
    for g in components(df):
        count=len(set(g)&set(fixed))
        if count==0: raise ValueError("Each connected component requires at least one fixed station: "+", ".join(g))
        if mode=="Minimum" and count!=1: raise ValueError("Minimum constraint requires exactly one fixed station per connected component: "+", ".join(g))
    return fixed
