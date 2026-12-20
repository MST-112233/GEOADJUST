"""Minimum / maximum constraint checks for a 3D GNSS baseline network.

Minimum constraint: hold ONE station fixed at its known coordinates, adjust the
network, then compare the estimated coordinates of every other (connected)
station with its known coordinates. Repeated for every station in turn.

Maximum constraint: hold SEVERAL stations fixed, adjust, and compare the
remaining (unfixed) stations with their known coordinates.

"Known" = the marker coordinates in the station table. The check is only as
meaningful as those coordinates; RINEX approximate positions are not suitable.
"""
from itertools import combinations
import numpy as np
import pandas as pd
from network_3d import adjust_3d_network, station_names
from gnss_sessions import components

MAX_CASES=240
DETAIL_COLUMNS=["Case","Fixed station(s)","Station","Known X (m)","Known Y (m)","Known Z (m)",
                "Estimated X (m)","Estimated Y (m)","Estimated Z (m)",
                "dX (m)","dY (m)","dZ (m)","3D vector (m)"]

def _label(stations): return ", ".join(stations)

def _case(active,known,fixed_names,conf,case_name,names):
    fixed={s:known[s] for s in fixed_names}
    result=adjust_3d_network(active,fixed,conf)
    est=result["stations"].set_index("Station")
    rows=[]
    for s in names:
        if s in fixed_names or s not in known: continue
        k=known[s]; e=est.loc[s,["X (m)","Y (m)","Z (m)"]].to_numpy(float)
        d=e-k
        rows.append({"Case":case_name,"Fixed station(s)":_label(fixed_names),"Station":s,
                     "Known X (m)":k[0],"Known Y (m)":k[1],"Known Z (m)":k[2],
                     "Estimated X (m)":e[0],"Estimated Y (m)":e[1],"Estimated Z (m)":e[2],
                     "dX (m)":d[0],"dY (m)":d[1],"dZ (m)":d[2],"3D vector (m)":float(np.sqrt(d@d))})
    return rows

def constraint_checks(active,known,conf=.95,minimum=True,maximum=True,sizes=None,custom_fixed=None):
    """Run the requested constraint series.

    known: {station: ECEF XYZ array}; stations without usable coordinates cannot be
    fixed or checked. Returns dict with 'overview', 'summary' and 'detail'
    DataFrames (empty when not requested).
    """
    names=station_names(active)
    comps=components(active)
    if len(comps)!=1:
        raise ValueError("Constraint checks need one connected network; found separate groups: "+" | ".join(_label(g) for g in comps))
    usable=[s for s in names if s in known]
    missing=[s for s in names if s not in known]
    plans=[]   # (series, fixed tuple)
    if minimum:
        plans+=[("Minimum",(s,)) for s in usable]
    if maximum:
        wanted=sorted({int(k) for k in (sizes or []) if 2<=int(k)<len(names)})
        for k in wanted:
            combos=list(combinations(usable,k))
            if len(combos)>MAX_CASES:
                raise ValueError(f"{len(combos)} fixed-station combinations of size {k}; choose fewer sizes (limit {MAX_CASES} per size).")
            plans+=[("Maximum",c) for c in combos]
        if custom_fixed:
            c=tuple(s for s in names if s in set(custom_fixed) and s in known)
            if 2<=len(c)<len(names) and ("Maximum",c) not in plans: plans.append(("Maximum",c))
    if not plans: raise ValueError("No constraint cases to run. Provide known coordinates for the stations.")
    detail=[];overview=[];counter={}
    for series,fixed_names in plans:
        counter[series]=counter.get(series,0)+1
        case=f"{series[:3]}-{counter[series]:03d}"
        rows=_case(active,known,fixed_names,conf,case,names)
        detail+=rows
        overview.append({"Case":case,"Constraint":series,"Fixed station(s)":_label(fixed_names),
                         "Connected stations (checking)":_label([s for s in names if s not in fixed_names])})
    detail=pd.DataFrame(detail,columns=DETAIL_COLUMNS)
    overview=pd.DataFrame(overview)
    detail.insert(1,"Constraint",detail["Case"].str[:3].map({"Min":"Minimum","Max":"Maximum"}))
    summary=[]
    for case,g in detail.groupby("Case",sort=False):
        v=g["3D vector (m)"].to_numpy(float)
        summary.append({"Case":case,"Constraint":g["Constraint"].iloc[0],"Fixed station(s)":g["Fixed station(s)"].iloc[0],
                        "Checked":len(g),"Mean 3D (m)":v.mean(),"RMS 3D (m)":float(np.sqrt((v**2).mean())),
                        "Max 3D (m)":v.max(),"Worst station":g["Station"].iloc[int(v.argmax())]})
    return {"overview":overview,"summary":pd.DataFrame(summary),"detail":detail,"skipped":missing}

def vertical_blocks(detail):
    """Known / Estimated / Difference / 3D vector layout for one fixed-station case."""
    blocks=[]
    for _,r in detail.iterrows():
        blocks.append((r["Station"],pd.DataFrame(
            [["Known",r["Known X (m)"],r["Known Y (m)"],r["Known Z (m)"]],
             ["Estimated",r["Estimated X (m)"],r["Estimated Y (m)"],r["Estimated Z (m)"]],
             ["Difference",r["dX (m)"],r["dY (m)"],r["dZ (m)"]],
             ["3D vector (m)",r["3D vector (m)"],None,None]],
            columns=["","X (m)","Y (m)","Z (m)"])))
    return blocks
