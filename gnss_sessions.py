"""Occupation grouping, independent same-session vectors and minimum datum control."""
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
                    groups[n]=(max(a,s),min(b,e),t); out[i]=f"S{n+1:02}"; assigned=True; break
        if not assigned: groups.append((s,e,t)); out[i]=f"S{len(groups):02}"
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

def candidate_pairs(sessions,info):
    rows=[]
    for a in range(len(sessions)):
        x=sessions.iloc[a]
        for b in range(a+1,len(sessions)):
            y=sessions.iloc[b]
            if x["Session"]!=y["Session"] or x["Station"]==y["Station"]: continue
            overlap=overlap_seconds(info[a],info[b])
            if overlap<=0: continue
            try: length=float(np.linalg.norm(to_xyz(*x[["Latitude","Longitude","Height"]])-to_xyz(*y[["Latitude","Longitude","Height"]])))
            except ValueError: length=np.nan
            rows.append({"Use":False,"Session":x["Session"],"From":x["Station"],"To":y["Station"],
                         "Base occupation":int(a+1),"Rover occupation":int(b+1),"Overlap (min)":round(overlap/60,2),"Approx. length (m)":length})
    df=pd.DataFrame(rows,columns=["Use","Session","From","To","Base occupation","Rover occupation","Overlap (min)","Approx. length (m)"])
    if not df.empty:
        forests={}
        for i,row in df.sort_values(["Session","Approx. length (m)","Overlap (min)"],ascending=[True,True,False]).iterrows():
            df.at[i,"Use"]=forests.setdefault(row["Session"],Forest()).add(row["From"],row["To"])
    return df

def validate_pairs(selected):
    forests={}
    for _,r in selected.iterrows():
        if not forests.setdefault(r["Session"],Forest()).add(r["From"],r["To"]):
            raise ValueError(f"Session {r['Session']} contains a closed loop or repeated station vector ({r['From']} – {r['To']}). Untick a baseline; close loops using another observation session.")
    return [(int(r["Base occupation"])-1,int(r["Rover occupation"])-1) for _,r in selected.iterrows()]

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
