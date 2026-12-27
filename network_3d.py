"""ECEF baseline adjustment. Covariances are absolute m², not weights."""
import re
from collections import deque
import numpy as np
import pandas as pd
from scipy.stats import chi2

COLS = ["From","To","dX","dY","dZ","Var_dX","Cov_dXdY","Cov_dXdZ","Var_dY","Cov_dYdZ","Var_dZ"]
ALIASES = [
    ["from","fromstation","base"], ["to","tostation","rover"],
    ["dx","deltax"], ["dy","deltay"], ["dz","deltaz"],
    ["vardx","varx","cxx"], ["covdxdy","covxy","cxy"],
    ["covdxdz","covxz","cxz"], ["vardy","vary","cyy"],
    ["covdydz","covyz","cyz"], ["vardz","varz","czz"]
]

def covariance(row):
    a,b,c,d,e,f = [float(row[k]) for k in COLS[5:]]
    C = np.array([[a,b,c],[b,d,e],[c,e,f]])
    if not np.isfinite(C).all():
        raise ValueError("Non-finite covariance")
    np.linalg.cholesky(C)
    return C

def normalize_baselines(df, header=True, from_first=True):
    if not len(df):
        raise ValueError("No baseline rows")
    if header:
        norm = lambda x: re.sub(r"[^a-z0-9]", "", str(x).lower())
        keys = [norm(c) for c in df.columns]
        indices=[]
        for aliases in ALIASES:
            matches=[i for i,k in enumerate(keys) if k in aliases]
            if len(matches)!=1:
                raise ValueError(f"Missing or ambiguous column: {aliases[0]}")
            indices.append(matches[0])
        out=df.iloc[:,indices].copy()
    else:
        if df.shape[1]!=11:
            raise ValueError("Headerless input requires exactly 11 columns")
        out=df.iloc[:,([0,1] if from_first else [1,0])+list(range(2,11))].copy()
    out.columns=COLS
    for k in COLS[:2]:
        if out[k].isna().any(): raise ValueError(f"Missing {k} station")
        out[k]=out[k].astype(str).str.strip()
        if (out[k]=="").any(): raise ValueError(f"Empty {k} station")
    if (out["From"]==out["To"]).any(): raise ValueError("Self-baseline is invalid")
    for k in COLS[2:]: out[k]=pd.to_numeric(out[k],errors="raise")
    if not np.isfinite(out[COLS[2:]].to_numpy()).all(): raise ValueError("Non-finite baseline value")
    for i,r in out.iterrows():
        try: covariance(r)
        except (ValueError,np.linalg.LinAlgError) as e: raise ValueError(f"Baseline row {i+1}: covariance must be positive definite") from e
    return out.reset_index(drop=True)

def station_names(df):
    return sorted(set(df["From"]) | set(df["To"]))

def loop_closures(df):
    """Fundamental cycles including repeat baselines; signs follow traversal."""
    tree={s:[] for s in station_names(df)}
    rows=[]
    for i,r in df.reset_index(drop=True).iterrows():
        a,b=r["From"],r["To"]
        v=r[COLS[2:5]].to_numpy(float); C=covariance(r)
        q=deque([(a,np.zeros(3),np.zeros((3,3)),[a])]); seen={a}; path=None
        while q:
            node,w,S,names=q.popleft()
            if node==b: path=(w,S,names); break
            for nxt,d,c in tree[node]:
                if nxt not in seen:
                    seen.add(nxt); q.append((nxt,w+d,S+c,names+[nxt]))
        if path is None:
            tree[a].append((b,v,C)); tree[b].append((a,-v,C))
        else:
            w,S,names=path; delta=w-v; length=np.linalg.norm(delta)
            rows.append({"Loop":" → ".join(names+[a]),"Closing row":i+1,
                         "dX (mm)":delta[0]*1000,"dY (mm)":delta[1]*1000,"dZ (mm)":delta[2]*1000,
                         "Closure (mm)":length*1000,
                         "Chi-square (independent)":float(delta@np.linalg.solve(S+C,delta))})
    return pd.DataFrame(rows)

def adjust_3d_network(df_input, fixed_stations, conf_level=.95, include_loops=True):
    """Whitened weighted LS; all controls hard-fixed; independent baseline blocks."""
    df=normalize_baselines(df_input)
    names=station_names(df)
    if not 0<conf_level<1: raise ValueError("Invalid confidence level")
    fixed={str(s):np.asarray(v,float) for s,v in fixed_stations.items()}
    if not fixed or set(fixed)-set(names): raise ValueError("Select valid fixed stations")
    if any(v.shape!=(3,) or not np.isfinite(v).all() or not 6e6<np.linalg.norm(v)<7e6 for v in fixed.values()):
        raise ValueError("Fixed controls must be valid Earth-centred XYZ metres")
    unknown=[s for s in names if s not in fixed]
    # All stations may be held fixed for a control-only residual check.
    # Shift origin to a control for numerical stability.
    origin=next(iter(fixed.values()))
    fixed_shift={s:v-origin for s,v in fixed.items()}
    A=np.zeros((3*len(df),3*len(unknown))); L=np.empty(3*len(df))
    Aw=A.copy(); Lw=L.copy(); blocks=[]
    for i,r in df.iterrows():
        sl=slice(3*i,3*i+3); y=r[COLS[2:5]].to_numpy(float)
        for s,sign in [(r["From"],-1),(r["To"],1)]:
            if s in fixed_shift: y=y-sign*fixed_shift[s]
            else:
                j=unknown.index(s); A[sl,3*j:3*j+3]=sign*np.eye(3)
        L[sl]=y; C=covariance(r); blocks.append(C)
        ch=np.linalg.cholesky(C); Aw[sl]=np.linalg.solve(ch,A[sl]); Lw[sl]=np.linalg.solve(ch,y)
    if unknown:
        U,s,Vt=np.linalg.svd(Aw,full_matrices=False)
        tol=max(Aw.shape)*np.finfo(float).eps*s[0]
        if len(s)<A.shape[1] or np.any(s<=tol):
            raise ValueError("Network is rank deficient. Every connected component needs a fixed control.")
        X=Vt.T@((U.T@Lw)/s); Q=(Vt.T/s**2)@Vt
    else:
        X=np.empty(0); Q=np.empty((0,0))
    v=A@X-L; vw=Aw@X-Lw; T=float(vw@vw); dof=len(L)-len(X)
    alpha=1-conf_level
    lo,hi=(chi2.ppf(alpha/2,dof),chi2.ppf(1-alpha/2,dof)) if dof>0 else (np.nan,np.nan)
    stats={"Baselines":len(df),"Stations":len(names),"Fixed stations":len(fixed),
           "Unknown parameters":len(X),"Degrees of freedom":dof,"vTPv":T,
           "Variance factor":T/dof if dof else np.nan,"Chi-square lower":lo,"Chi-square upper":hi,
           "Chi-square":("Passed" if lo<=T<=hi else "Failed") if dof else "Not testable",
           "Confidence":conf_level}
    from pyproj import Transformer
    transform=Transformer.from_crs("EPSG:4978","EPSG:4979",always_xy=True)
    coords=[]
    for n in names:
        if n in fixed: xyz=fixed[n]; C=np.zeros((3,3))
        else:
            j=unknown.index(n); xyz=X[j*3:j*3+3]+origin; C=Q[j*3:j*3+3,j*3:j*3+3]
        lon,lat,h=transform.transform(*xyz)
        p,l=np.radians([lat,lon]); R=np.array([[-np.sin(l),np.cos(l),0],
          [-np.sin(p)*np.cos(l),-np.sin(p)*np.sin(l),np.cos(p)],
          [np.cos(p)*np.cos(l),np.cos(p)*np.sin(l),np.sin(p)]])
        enu=R@C@R.T; eig,vec=np.linalg.eigh(enu[:2,:2]); factor=chi2.ppf(conf_level,2)
        coords.append({"Station":n,"X (m)":xyz[0],"Y (m)":xyz[1],"Z (m)":xyz[2],
          "Latitude (deg)":lat,"Longitude (deg)":lon,"Ellipsoidal h (m)":h,
          "sX (mm)":1000*np.sqrt(max(0,C[0,0])),"sY (mm)":1000*np.sqrt(max(0,C[1,1])),
          "sZ (mm)":1000*np.sqrt(max(0,C[2,2])),"sE (mm)":1000*np.sqrt(max(0,enu[0,0])),
          "sN (mm)":1000*np.sqrt(max(0,enu[1,1])),"sU (mm)":1000*np.sqrt(max(0,enu[2,2])),
          "Ellipse major (mm)":1000*np.sqrt(max(0,eig[1]*factor)),
          "Ellipse minor (mm)":1000*np.sqrt(max(0,eig[0]*factor)),
          "Ellipse azimuth (deg)":float(np.degrees(np.arctan2(vec[0,1],vec[1,1]))%180) if n not in fixed else np.nan,
          "Status":"Fixed" if n in fixed else "Adjusted"})
    residuals=[]
    for i,r in df.iterrows():
        sl=slice(i*3,i*3+3); vr=v[sl]; Cr=blocks[i]-A[sl]@Q@A[sl].T
        sd=np.sqrt(np.maximum(0,np.diag(Cr))); z=np.divide(vr,sd,out=np.full(3,np.nan),where=sd>1e-8)
        residuals.append({"From":r["From"],"To":r["To"],"Length (m)":np.linalg.norm(r[COLS[2:5]].to_numpy(float)),
                          **{f"v{k} (mm)":1000*vr[j] for j,k in enumerate("XYZ")},
                          **{f"Adjusted d{k} (m)":r["d"+k]+vr[j] for j,k in enumerate("XYZ")},
                          **{f"Standardized v{k}":z[j] for j,k in enumerate("XYZ")}})
    qlabels=[f"{n}_{axis}" for n in unknown for axis in "XYZ"]
    return {"stations":pd.DataFrame(coords),"residuals":pd.DataFrame(residuals),
            "stats":stats,"loops":loop_closures(df) if include_loops else pd.DataFrame(),"coordinate_covariance":pd.DataFrame(Q,index=qlabels,columns=qlabels)}


def relative_precision(result,df,conf=.95):
    """Relative precision of every observed line from the adjusted covariance.

    For each baseline the covariance of the ADJUSTED vector (to minus from) is
    taken from the coordinate covariance, rotated to local E/N/U and scaled to
    the chosen confidence: horizontal = 2-D ellipse semi-major axis, vertical =
    1-D, 3D = 3-D ellipsoid semi-major axis. Ratio = length / horizontal error.
    A priori values (not scaled by the variance factor); fixed stations have
    zero covariance.
    """
    Q=result["coordinate_covariance"]; st=result["stations"].set_index("Station")
    f2,f1,f3=chi2.ppf(conf,2),chi2.ppf(conf,1),chi2.ppf(conf,3)
    def block(a,b):
        ia=[f"{a}_{k}" for k in "XYZ"]; ib=[f"{b}_{k}" for k in "XYZ"]
        if Q.empty or ia[0] not in Q.index or ib[0] not in Q.columns: return np.zeros((3,3))
        return Q.loc[ia,ib].to_numpy(float)
    rows=[]
    for _,r in df.reset_index(drop=True).iterrows():
        a,b=r["From"],r["To"]
        C=block(b,b)+block(a,a)-block(a,b)-block(b,a)
        pa=st.loc[a,["X (m)","Y (m)","Z (m)"]].to_numpy(float); pb=st.loc[b,["X (m)","Y (m)","Z (m)"]].to_numpy(float)
        length=float(np.linalg.norm(pb-pa))
        lat,lon=np.radians([st.loc[a,"Latitude (deg)"],st.loc[a,"Longitude (deg)"]])
        R=np.array([[-np.sin(lon),np.cos(lon),0],[-np.sin(lat)*np.cos(lon),-np.sin(lat)*np.sin(lon),np.cos(lat)],
                    [np.cos(lat)*np.cos(lon),np.cos(lat)*np.sin(lon),np.sin(lat)]])
        E=R@C@R.T
        h=np.sqrt(max(0,np.linalg.eigvalsh(E[:2,:2])[-1])*f2); v=np.sqrt(max(0,E[2,2])*f1); d3=np.sqrt(max(0,np.linalg.eigvalsh(E)[-1])*f3)
        rows.append({"Observation":f"{a} --- {b}","Length (m)":length,f"Horiz. error {conf:.0%} (m)":h,f"Vert. error {conf:.0%} (m)":v,
                     f"3D error {conf:.0%} (m)":d3,"Ratio (1 : N)":(f"1 : {length/h:,.0f}" if h>1e-9 else "exact")})
    return pd.DataFrame(rows)
