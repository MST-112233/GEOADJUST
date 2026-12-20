"""Receiver antenna selection and mark-to-ARP height reduction, in metres."""
from pathlib import Path
from dataclasses import dataclass
import io, os, re, math, gzip
import pandas as pd
import numpy as np

GEOMETRY_COLUMNS = ["Antenna", "Radius", "Phase Center", "Bottom height"]
# Geometry transcribed from the user's receiver screenshots, not IGS calibration.
GEOMETRY = {
    "AX3702(HG)": (.13,.0509,0), "AX3702": (.13,.054,0),
    "OSCAR": (.13,.094,0), "AX4E02": (.13,.059,0),
    "LUKA": (.13,.082,0), "TS20": (.13,.0648,0),
    "K1": (.13,.082,0), "TS30": (.13,.0811,0),
}
HEADER_METHOD="RINEX header (ARP)"
PHASE_METHOD="Antenna Phase Center"
MOUNT_METHOD="Bottom of antenna mount"
SPECIAL_METHODS=["Bottom of V10","Lever of V10 extension","Bottom of notch"]
METHODS=[HEADER_METHOD,PHASE_METHOD,"Bottom of V10","Lever of V10 extension",MOUNT_METHOD,"Bottom of notch"]
# Optional model-specific corrections, defined in metres. Offset = ARP minus
# measuring point; radius=0 means vertical, nonzero means slant.
OPTIONAL_COLUMNS=[x+" "+suffix for x in SPECIAL_METHODS for suffix in ("offset","radius")]

def key(value):
    return " ".join(str(value or "").strip().upper().split())

@dataclass(frozen=True)
class Model:
    name: str
    serial: str
    lines: tuple
    pco: dict
    source: str

def parse_atx(raw, source="ANTEX"):
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f: raw=f.read(120*1024*1024+1)
    if len(raw)>120*1024*1024: raise ValueError("ANTEX exceeds 120 MiB")
    lines=raw.decode("ascii",errors="strict").splitlines()
    lab=lambda l:l[60:].strip()
    if not any(lab(l)=="ANTEX VERSION / SYST" for l in lines[:15]): raise ValueError("Invalid ANTEX header")
    if not any(lab(l)=="PCV TYPE / REFANT" and l[:1]=="A" for l in lines[:40]):
        raise ValueError("Only absolute ANTEX calibration is accepted")
    models=[]; block=None
    for line in lines:
        label=lab(line)
        if label=="START OF ANTENNA": block=[line]
        elif block is not None:
            block.append(line)
            if label=="END OF ANTENNA":
                t=next((l for l in block if lab(l)=="TYPE / SERIAL NO"),None)
                if t and not t[40:50].strip() and not re.fullmatch(r"[A-Z]\d{2,3}",t[20:40].strip()):
                    pco={}; freq=None; valid_noazi=set()
                    for l in block:
                        if lab(l)=="START OF FREQUENCY": freq=l[:60].strip()
                        elif lab(l)=="NORTH / EAST / UP" and freq:
                            v=tuple(float(x)/1000 for x in l[:60].split()[:3])
                            if len(v)!=3 or not np.isfinite(v).all(): raise ValueError("Invalid ANTEX PCO")
                            pco[freq]=v
                        elif l.lstrip().startswith("NOAZI") and freq: valid_noazi.add(freq)
                        elif lab(l)=="END OF FREQUENCY": freq=None
                    pco={f:v for f,v in pco.items() if f in valid_noazi}
                    if pco: models.append(Model(t[:20].strip(),t[20:40].strip(),tuple(block),pco,source))
                block=None
    if not models: raise ValueError("No usable receiver antenna calibrations in ANTEX")
    return models

def select_model(models, name, serial=""):
    k=key(name)
    if not k: return None
    candidates=[m for m in models if key(m.name)==k]
    # RINEX may omit a radome code; do not guess a non-NONE radome.
    if not candidates: candidates=[m for m in models if key(m.name)==k+" NONE"]
    specific=[m for m in candidates if m.serial and key(m.serial)==key(serial)]
    generic=[m for m in candidates if not m.serial]
    return (specific or generic or [None])[0]

def load_catalog():
    """Server-side absolute ANTEX, no user upload needed if installed."""
    root=Path(__file__).resolve().parent
    configured=os.getenv("GEOADJUST_ANTEX")
    paths=[Path(configured)] if configured else [root/"antenna"/"igs20.atx",root/"antenna"/"igs20.atx.gz",root/"antenna"/"igs14.atx",root/"igs20.atx",Path("/usr/share/rtklib/igs20.atx")]
    for path in paths:
        if path.is_file(): return parse_atx(path.read_bytes(),path.name),path.name
    if configured: raise ValueError("GEOADJUST_ANTEX is configured but the file is missing")
    return [],"No local ANTEX catalog installed"

def read_geometry(raw,name):
    """Read the selected geometry row and optional verified measurement-point offsets."""
    d=pd.read_csv(io.BytesIO(raw),dtype={"Antenna":str})
    if not set(GEOMETRY_COLUMNS)<=set(d.columns): raise ValueError("CSV columns: "+", ".join(GEOMETRY_COLUMNS))
    if d.empty: raise ValueError("Empty antenna CSV")
    if not key(name):
        # If the RINEX has no antenna name, a single named row can identify it.
        if len(d)!=1 or pd.isna(d.iloc[0]["Antenna"]) or not key(d.iloc[0]["Antenna"]):
            raise ValueError("Enter the antenna type or upload a single named CSV row")
        name=str(d.iloc[0]["Antenna"])
    rows=d[d["Antenna"].map(key)==key(name)]
    if rows.empty: raise ValueError("CSV antenna name does not match the selected antenna type")
    if len(rows)!=1: raise ValueError("CSV must contain exactly one matching antenna")
    row=rows.iloc[0]
    v=tuple(float(row[k]) for k in GEOMETRY_COLUMNS[1:])
    if not np.isfinite(v).all() or v[0]<0 or v[0]>2 or any(abs(x)>2 for x in v[1:]):
        raise ValueError("Invalid geometry (metres): radius 0–2 m, signed offsets within ±2 m")
    special={}
    for method in SPECIAL_METHODS:
        offset=row.get(method+" offset",np.nan)
        radius=row.get(method+" radius",np.nan)
        if pd.isna(offset) and pd.isna(radius): continue
        if pd.isna(offset) or pd.isna(radius):
            raise ValueError(f"{method}: supply both verified offset and radius (0 for vertical)")
        offset,radius=float(offset),float(radius)
        if not np.isfinite([offset,radius]).all() or abs(offset)>5 or not 0<=radius<=2:
            raise ValueError(f"{method}: invalid geometry (metres)")
        special[method]=(offset,radius)
    return str(row["Antenna"]),v,special

def parse_geometry(raw,name):
    return read_geometry(raw,name)[1]

def geometry_for(name):
    k=key(name)
    return GEOMETRY.get(k) or (GEOMETRY.get(k[:-5]) if k.endswith(" NONE") else None)

def identify_uploaded_atx(models,name,serial=""):
    model=select_model(models,name,serial)
    if not model and not key(name):
        eligible=[m for m in models if not m.serial or key(m.serial)==key(serial)]
        if len(eligible)==1: model=eligible[0]
    if not model: raise ValueError("ATX must match the antenna type/radome and serial. If missing, edit the antenna type or upload a single matching calibration.")
    return model

def reduce_height(method, measured, header, model=None, geometry=None, uncalibrated=False, special=None):
    """Return (solver Up, mark-to-ARP, calibration mode), all in metres.

    RINEX H is already mark-to-ARP. Bottom of the mount is the ARP only when
    the manufacturer's mounting surface is the ARP. CSV Bottom height is a
    signed ARP-minus-mount offset. ANTEX does not describe V10 or notch geometry.
    """
    special=special or {}
    h=float(header if method==HEADER_METHOD else measured)
    if not math.isfinite(h) or h<0 or h>100: raise ValueError("Enter a valid antenna height (0–100 m)")
    pco=(model.pco.get("G01",(None,None,None))[2] if model else (geometry[1] if geometry else None))
    if method==HEADER_METHOD: arp=h
    elif method==MOUNT_METHOD: arp=h+(geometry[2] if geometry is not None else 0.)
    elif method==PHASE_METHOD:
        if pco is None: raise ValueError("Phase-center method requires GPS G01 PCO or nominal antenna geometry")
        arp=h-pco
    elif method in SPECIAL_METHODS:
        if method not in special:
            raise ValueError(f"{method}: upload manufacturer-verified method offset and radius in the geometry CSV")
        offset,radius=special[method]
        if h<radius: raise ValueError("Slant height must be at least the measuring-point radius")
        arp=math.sqrt(h*h-radius*radius)+offset
    else: raise ValueError("Unknown measurement method")
    if arp<0 or arp>100: raise ValueError("Invalid reduced ARP height")
    if model: return arp,arp,"Absolute ANTEX"
    if geometry is not None: return arp+geometry[1],arp,"Nominal scalar PCO only (no PCV)"
    if uncalibrated: return arp,arp,"Uncalibrated (ARP only)"
    raise ValueError("Unknown antenna: upload a matching ATX or antenna geometry CSV")

def pair_antex(models):
    """Create per-occupation unique solver names to prevent collisions between ATX files."""
    header="     1.4            M                                       ANTEX VERSION / SYST\n"+"A                                                           PCV TYPE / REFANT\n"+"                                                            END OF HEADER\n"
    aliases={}; blocks=[]
    for i,model in models.items():
        if model is None: continue
        alias=f"GEO{i+1:04d}".ljust(16)+"NONE"
        aliases[i]=alias
        lines=[alias+" "*40+"TYPE / SERIAL NO" if l[60:].strip()=="TYPE / SERIAL NO" else l for l in model.lines]
        blocks.append("\n".join(lines)+"\n")
    return (header+"".join(blocks)).encode("ascii"),aliases

def download_catalog():
    """Fixed official URL; deployment may block outbound access. No user data is sent."""
    import urllib.request
    url="https://files.igs.org/pub/station/general/igs20.atx.gz"
    with urllib.request.urlopen(url,timeout=12) as response:
        raw=response.read(30*1024*1024+1)
    if len(raw)>30*1024*1024: raise ValueError("Official ANTEX download exceeds size limit")
    return parse_atx(raw,"IGS20 (official online catalogue)"),"IGS20 (official online catalogue)"
