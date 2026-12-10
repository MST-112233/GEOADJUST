import io
import os
import json
import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from html import escape as html_escape
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from streamlit_autorefresh import st_autorefresh
from streamlit_js_eval import get_geolocation, streamlit_js_eval
from network_3d import adjust_3d_network, process_rinex_network

from network_1d import adjust_1d_network
from network_3d import adjust_3d_network
from traverse_ui import render_traverse

# --- Import GDTS Datum Transformation Engine ---
import datum_transform as dt

# --- Helper Functions for Coordinate Parsing & Formatting ---
def parse_coordinate_to_deg(val):
    """
    Parses a string or numeric value to Decimal Degrees.
    Supports DD format (e.g., 1.483333 or "1.483333")
    and DMS strings (e.g., "1° 29' 0.00\"" or "1 29 0.0" or "1d 29m 0s").
    """
    if pd.isna(val):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    
    val_str = str(val).strip()
    pattern = r'^\s*([+-]?\d+)[°\s_dD-]+(\d+)[′\'\s_mM-]+(\d+(?:\.\d+)?)[″"\s_sS]*\s*$'
    match = re.match(pattern, val_str)
    if match:
        d = float(match.group(1))
        m = float(match.group(2))
        s = float(match.group(3))
        sign = -1.0 if d < 0 or val_str.startswith('-') else 1.0
        return sign * (abs(d) + m / 60.0 + s / 3600.0)
    
    try:
        return float(val_str)
    except ValueError:
        raise ValueError(f"Unable to parse coordinate: '{val}'")

def format_deg_to_dms_str(deg):
    """Formats a decimal degree float into a clean DMS string (DD° MM' SS.SS")."""
    if pd.isna(deg) or deg is None:
        return ""
    d, m, s = dt.deg_to_dms(deg)
    return f"{d}° {m}' {s:.4f}\""


def parse_1d_uploaded_file(uploaded_file, has_header: bool, four_col_format="BS/FS") -> pd.DataFrame:
    """
    Loads and standardizes 1D leveling CSV/Excel files into clean columns:
      - From, To, Diff in Height (m), Distance (m)
      - From, To, Backsight (m), Foresight (m), Diff in Height (m), Distance (m)
    Automatically detects headerless files even if 'has_header' is checked.
    """
    file_bytes = uploaded_file.getvalue()
    is_csv = uploaded_file.name.lower().endswith(".csv")

    def _read_raw(header_opt):
        buf = io.BytesIO(file_bytes)
        if is_csv:
            return pd.read_csv(buf, header=header_opt)
        return pd.read_excel(buf, header=header_opt)

    df_raw = _read_raw(0 if has_header else None)
    df_raw = df_raw.dropna(how="all")

    # Auto-detect if row 0 is actually data (e.g., column 2 or 3 is numeric)
    if has_header and len(df_raw.columns) >= 3:
        col2_str = str(df_raw.columns[2]).strip()
        try:
            float(col2_str)
            df_raw = _read_raw(None)
            df_raw = df_raw.dropna(how="all")
            has_header = False
        except ValueError:
            pass

    n_cols = len(df_raw.columns)
    if n_cols < 3:
        raise ValueError("File must have at least 3 columns (From, To, Diff Height OR From, To, Backsight, Foresight).")

    # Normalize column names
    if not has_header:
        if n_cols >= 5:
            df_raw = df_raw.iloc[:, :5].copy()
            df_raw.columns = ["From", "To", "Backsight (m)", "Foresight (m)", "Distance (m)"]
        elif n_cols == 4:
            # Distinguish between [From, To, Diff Height, Distance] and [From, To, BS, FS]
            col3_vals = pd.to_numeric(df_raw.iloc[:, 3], errors="coerce")
            if four_col_format == "dH + Distance":
                df_raw.columns = ["From", "To", "Diff in Height (m)", "Distance (m)"] if four_col_format == "dH + Distance" else ["From", "To", "Backsight (m)", "Foresight (m)"]
            else:
                df_raw.columns = ["From", "To", "Backsight (m)", "Foresight (m)"]
        else:
            df_raw.columns = ["From", "To", "Diff in Height (m)"]
    else:
        cols_lower = [str(c).strip().lower() for c in df_raw.columns]
        bs_idx = next((i for i, c in enumerate(cols_lower) if "back" in c or c in ("bs", "bs (m)", "bs(m)")), None)
        fs_idx = next((i for i, c in enumerate(cols_lower) if "fore" in c or c in ("fs", "fs (m)", "fs(m)")), None)
        dh_idx = next((i for i, c in enumerate(cols_lower) if "diff" in c or "dh" in c or "delta" in c or ("height" in c and "diff" in c)), None)
        dist_idx = next((i for i, c in enumerate(cols_lower) if "dist" in c or c in ("d", "d (m)", "d(m)", "length", "len")), None)
        from_idx = next((i for i, c in enumerate(cols_lower) if "from" in c or "stn1" in c or "start" in c), 0)
        to_idx = next((i for i, c in enumerate(cols_lower) if c == "to" or "to " in c or "stn2" in c or "end" in c), 1)

        optional_cols = {"Setups": next((i for i,c in enumerate(cols_lower) if c in ("setups", "number of setups", "setup count")), None), "StdErr (mm)": next((i for i,c in enumerate(cols_lower) if ("std" in c or "sigma" in c or "error" in c) and "(m)" not in c), None)}
        extras = {k: pd.to_numeric(df_raw.iloc[:, i], errors="coerce") for k,i in optional_cols.items() if i is not None}
        if bs_idx is not None and fs_idx is not None:
            clean_df = pd.DataFrame({
                "From": df_raw.iloc[:, from_idx].astype(str).str.strip(),
                "To": df_raw.iloc[:, to_idx].astype(str).str.strip(),
                "Backsight (m)": pd.to_numeric(df_raw.iloc[:, bs_idx], errors="coerce"),
                "Foresight (m)": pd.to_numeric(df_raw.iloc[:, fs_idx], errors="coerce"),
            })
            if dist_idx is not None:
                clean_df["Distance (m)"] = pd.to_numeric(df_raw.iloc[:, dist_idx], errors="coerce")
            else:
                clean_df["Distance (m)"] = float("nan")
            df_raw = clean_df
        elif dh_idx is not None:
            clean_df = pd.DataFrame({
                "From": df_raw.iloc[:, from_idx].astype(str).str.strip(),
                "To": df_raw.iloc[:, to_idx].astype(str).str.strip(),
                "Diff in Height (m)": pd.to_numeric(df_raw.iloc[:, dh_idx], errors="coerce"),
            })
            if dist_idx is not None:
                clean_df["Distance (m)"] = pd.to_numeric(df_raw.iloc[:, dist_idx], errors="coerce")
            else:
                clean_df["Distance (m)"] = float("nan")
            df_raw = clean_df
        else:
            # Positional fallback if custom header names were used
            if n_cols >= 5:
                df_raw = df_raw.iloc[:, :5].copy()
                df_raw.columns = ["From", "To", "Backsight (m)", "Foresight (m)", "Distance (m)"]
            elif n_cols == 4:
                df_raw.columns = ["From", "To", "Diff in Height (m)", "Distance (m)"] if four_col_format == "dH + Distance" else ["From", "To", "Backsight (m)", "Foresight (m)"]
            else:
                df_raw.columns = ["From", "To", "Diff in Height (m)"]

        for k, values in extras.items():
            df_raw[k] = values

    # Final standardization & numeric cleanup
    df_raw["From"] = df_raw["From"].astype(str).str.strip()
    df_raw["To"] = df_raw["To"].astype(str).str.strip()

    if "Backsight (m)" in df_raw.columns and "Foresight (m)" in df_raw.columns:
        df_raw["Backsight (m)"] = pd.to_numeric(df_raw["Backsight (m)"], errors="coerce")
        df_raw["Foresight (m)"] = pd.to_numeric(df_raw["Foresight (m)"], errors="coerce")
        df_raw["Diff in Height (m)"] = df_raw["Backsight (m)"] - df_raw["Foresight (m)"]
    elif "Diff in Height (m)" in df_raw.columns:
        df_raw["Diff in Height (m)"] = pd.to_numeric(df_raw["Diff in Height (m)"], errors="coerce")

    if "Distance (m)" not in df_raw.columns:
        df_raw["Distance (m)"] = float("nan")
    else:
        df_raw["Distance (m)"] = pd.to_numeric(df_raw["Distance (m)"], errors="coerce")

    invalid = df_raw["From"].str.lower().isin(["", "nan", "none"]) | df_raw["To"].str.lower().isin(["", "nan", "none"]) | ~df_raw["Diff in Height (m)"].map(math.isfinite)
    if invalid.any():
        raise ValueError(f"Invalid station or observation at data row(s): {list(df_raw.index[invalid] + 1)}")
    df_raw = df_raw.reset_index(drop=True)
    return df_raw

def lev_weight_settings(key):
    mode = st.selectbox("Weighting Method", ["auto", "equal", "distance", "setup"], format_func=lambda x: {"auto": "Auto (SD, then distance if complete, otherwise equal)", "equal": "Equal Weighting (Without Distance)", "distance": "Distance-Based Weighting", "setup": "Number of Setups-Based Weighting"}[x], key=key+"_mode")
    test = st.checkbox("Enable Chi-Square Test (5%)", value=False, key=key+"_test")
    specify = st.checkbox("Specify a priori precision for equal/setup weighting", value=False, key=key+"_spec") if mode in ("auto", "equal", "setup") else False
    sd = st.number_input("A priori SD per observation/setup (mm)", min_value=0.0001, value=2.0, key=key+"_sd") if specify else None
    st.caption("Without a priori precision, equal/setup weighting estimates precision from redundant observations; Chi-Square is not evaluated.")
    return dict(weight_mode=mode, setup_std_mm=sd, enable_chi2=test)

def lev_fmt(value, digits=3):
    return f"{float(value):.{digits}f}" if value is not None and pd.notna(value) and math.isfinite(float(value)) else "N/A"


# --- 1. Page Configuration ---
st.set_page_config(page_title="GEOADJUST", page_icon="🌐", layout="wide")

# Custom Styling
st.markdown(
    """
    <style>
    .main-title {
        text-align: center;
        font-size: 2.8rem;
        font-weight: 800;
        color: #1E88E5;
        margin-bottom: 0px;
    }
    .sub-title {
        text-align: center;
        font-size: 1.1rem;
        color: #555555;
        margin-bottom: 1.5rem;
    }
    </style>
""",
    unsafe_allow_html=True,
)

# --- GLOBAL SESSION REGISTRY FOR 2-HOUR EXPIRY ---
@st.cache_resource
def get_global_app_registry():
    return {}

APP_REGISTRY = get_global_app_registry()
TIMEZONE = ZoneInfo("Asia/Kuala_Lumpur")
INACTIVITY_TIMEOUT_HOURS = 2


# =========================================================
# FRONT LOGIN SCREEN
# =========================================================
if "app_auth" not in st.session_state:
    st.session_state["app_auth"] = {
        "logged_in": False,
        "username": "",
        "room_id": "",
        "password": ""
    }

auth = st.session_state["app_auth"]

if not auth["logged_in"]:
    st.markdown("<h1 class='main-title'>🌐 GEOADJUST</h1>", unsafe_allow_html=True)
    st.markdown("<p class='sub-title'>Geodetic Network Adjustment & Spatial Toolkit</p>", unsafe_allow_html=True)
    
    col_l1, col_l2, col_l3 = st.columns([1, 1.5, 1])
    with col_l2:
        st.markdown(
            """
            <div style="background-color: #ffffff; padding: 25px; border-radius: 12px; box-shadow: 0 4px 15px rgba(0,0,0,0.08);">
                <h3 style="color: #1E88E5; text-align: center; margin-bottom: 5px;">🔐 Portal Login</h3>
                <p style="color: #666; font-size: 0.85rem; text-align: center; margin-bottom: 20px;">Enter your credentials to access or continue your project session.</p>
            </div>
            """,
            unsafe_allow_html=True
        )
        
        with st.form("portal_login_form"):
            input_username = st.text_input("👤 Username", value="")
            input_room = st.text_input("🏠 Room ID", value="")
            input_pass = st.text_input("🔑 Password", type="password", value="")
            
            submit_portal = st.form_submit_button("🚀 Enter GEOADJUST", use_container_width=True, type="primary")
            
            if submit_portal:
                if not input_username.strip() or not input_room.strip() or not input_pass.strip():
                    st.error("Please fill in Username, Room ID, and Password.")
                else:
                    room_key = input_room.strip()
                    user_key = input_username.strip()
                    now_ts = datetime.now(TIMEZONE)
                    
                    if room_key in APP_REGISTRY:
                        room_info = APP_REGISTRY[room_key]
                        last_active = room_info.get("last_active", now_ts)
                        if (now_ts - last_active) > timedelta(hours=INACTIVITY_TIMEOUT_HOURS):
                            APP_REGISTRY.pop(room_key, None)
                            st.warning("⚠️ Previous session for this room expired due to 2 hours of inactivity. Starting fresh session.")
                        else:
                            if room_info["password"] != input_pass:
                                st.error("Incorrect password for this active room!")
                                st.stop()
                    
                    if room_key not in APP_REGISTRY:
                        APP_REGISTRY[room_key] = {
                            "password": input_pass,
                            "last_active": now_ts,
                            "data_store": {}
                        }
                    
                    auth["logged_in"] = True
                    auth["username"] = user_key
                    auth["room_id"] = room_key
                    auth["password"] = input_pass
                    
                    st.success("Login Successful!")
                    st.rerun()
    st.stop()


# =========================================================
# MAIN GEOADJUST DASHBOARD (Post-Login)
# =========================================================

APP_REGISTRY[auth["room_id"]]["last_active"] = datetime.now(TIMEZONE)

st.markdown("<h1 class='main-title'>🌐 GEOADJUST</h1>", unsafe_allow_html=True)
st.markdown("<p class='sub-title'>Geodetic Network Adjustment & Spatial Toolkit</p>", unsafe_allow_html=True)

col_greet1, col_greet2 = st.columns([4, 1])
with col_greet1:
    st.markdown(
        f"""<div class="user-banner">
            <span>👋 Welcome, <b>{auth['username']}</b>!</span>
            <span>🏠 Room ID: <b>{auth['room_id']}</b></span>
        </div>""",
        unsafe_allow_html=True
    )
with col_greet2:
    if st.button("🚪 Log Out", use_container_width=True):
        auth["logged_in"] = False
        st.rerun()


# --- GLOBAL CROSS-DEVICE MEMORY REGISTRY ---
@st.cache_resource
def get_global_room_registry():
    return {}

GLOBAL_ROOMS_REGISTRY = get_global_room_registry()

COLOR_PALETTE = ["blue", "red", "green", "orange", "violet", "gold", "black"]
COLOR_EMOJI = {
    "blue": "🔵", "red": "🔴", "green": "🟢", "orange": "🟠",
    "violet": "🟣", "gold": "🟡", "black": "⚫", "grey": "⚪",
}

TIMEZONE = ZoneInfo("Asia/Kuala_Lumpur")  # GMT+8
ONLINE_THRESHOLD_SEC = 20      
STALE_ROOM_MINUTES = 60        
MAX_TRACK_POINTS = 500         
MARKER_ICON_BASE = "https://raw.githubusercontent.com/pointhi/leaflet-color-markers/master/img/marker-icon-2x-{color}.png"
MARKER_SHADOW = "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/images/marker-shadow.png"


# =========================================================
# Real-Time Tracking Helper Functions
# =========================================================
def now_local():
    return datetime.now(TIMEZONE)


def fmt_time(dt_val):
    return dt_val.strftime("%Y-%m-%d %H:%M:%S") if dt_val else "-"


def today_str():
    return now_local().strftime("%Y-%m-%d")


def gps_quality_label(acc):
    if acc is None:
        return "🔴 No Fix"
    if acc <= 15:
        return "🟢 Strong"
    elif acc <= 50:
        return "🟡 Medium"
    return "🔴 Weak"


def is_room_stale(room_data):
    last_seen_times = [
        loc.get("last_seen") for loc in room_data.get("locations", {}).values() if loc.get("last_seen")
    ]
    if last_seen_times:
        latest = max(last_seen_times)
    else:
        time_ins = [m.get("time_in") for m in room_data.get("members", {}).values() if m.get("time_in")]
        if not time_ins:
            return True
        latest = max(time_ins)
    return (now_local() - latest) > timedelta(minutes=STALE_ROOM_MINUTES)


def purge_room(registry, room_key):
    registry.pop(room_key, None)


def log_event(room_data, room_key, user_id, event_type, extra=None):
    entry = {
        "Timestamp": fmt_time(now_local()),
        "Room_ID": room_key,
        "User_ID": user_id,
        "Event_Type": event_type,
        "Latitude": None,
        "Longitude": None,
        "Altitude_m": None,
        "Accuracy_m": None,
        "Chat_Message": "",
    }
    if extra:
        entry.update(extra)
    room_data["unified_log"].append(entry)


def build_members_table(room_data):
    rows = []
    for uid, minfo in room_data["members"].items():
        if minfo.get("time_out") is not None:
            continue
        loc = room_data["locations"].get(uid)
        online = bool(loc and loc.get("last_seen") and (now_local() - loc["last_seen"]) <= timedelta(seconds=ONLINE_THRESHOLD_SEC))
        legend = f"{COLOR_EMOJI.get(minfo.get('color'), '⚪')} {minfo.get('color', '-')}"
        rows.append(
            {
                "Legend": legend,
                "User ID": uid,
                "Status": "🟢 Online" if online else "🟡 Offline",
                "Latitude": loc["latitude"] if loc else None,
                "Longitude": loc["longitude"] if loc else None,
                "Altitude (m)": loc["altitude_m"] if loc else None,
                "GPS Signal": gps_quality_label(loc["accuracy_m"]) if loc else "🔴 No Fix",
                "Last Update": loc["updated_at"] if loc else "-",
                "Time In": minfo["time_in"].strftime("%Y-%m-%d %H:%M:%S") if minfo.get("time_in") else "-",
            }
        )
    return pd.DataFrame(rows)


def build_log_dataframe(room_data, user_filter=None):
    log = room_data.get("unified_log", [])
    df = pd.DataFrame(log)
    if df.empty:
        return df
    if user_filter:
        df = df[df["User_ID"] == user_filter]
    return df.sort_values("Timestamp", ascending=False).reset_index(drop=True)


SHEET_INVALID_CHARS = set('[]:*?/\\')


def sanitize_sheet_name(name, used_names):
    clean = "".join(c for c in name if c not in SHEET_INVALID_CHARS).strip() or "User"
    clean = clean[:31]
    base, i = clean, 2
    while clean in used_names:
        suffix = f"_{i}"
        clean = base[: 31 - len(suffix)] + suffix
        i += 1
    used_names.add(clean)
    return clean


def build_full_log_workbook(room_data):
    buffer = io.BytesIO()
    used_sheet_names = set()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df_overall = build_log_dataframe(room_data)
        overall_name = sanitize_sheet_name("Overall", used_sheet_names)
        (df_overall if not df_overall.empty else pd.DataFrame()).to_excel(
            writer, sheet_name=overall_name, index=False
        )
        for name in room_data.get("members", {}).keys():
            df_user = build_log_dataframe(room_data, user_filter=name)
            sheet_name = sanitize_sheet_name(name, used_sheet_names)
            (df_user if not df_user.empty else pd.DataFrame()).to_excel(
                writer, sheet_name=sheet_name, index=False
            )
    return buffer.getvalue()


def marker_icon_urls(color):
    return MARKER_ICON_BASE.format(color=color), MARKER_SHADOW


def generate_kml_export(room_data, selected_user="🌐 All Users (Combined)"):
    kml = ET.Element('kml', xmlns="http://www.opengis.net/kml/2.2")
    document = ET.SubElement(kml, 'Document')
    
    name = ET.SubElement(document, 'name')
    name.text = f"GEOADJUST GPS Tracks - {selected_user}"

    tracks_dict = room_data.get("tracks", {})

    target_users = list(tracks_dict.keys()) if selected_user == "🌐 All Users (Combined)" else [selected_user]

    for uid in target_users:
        user_track = tracks_dict.get(uid, [])
        if not user_track:
            continue
        
        style_id = f"style_{uid}"
        style = ET.SubElement(document, 'Style', id=style_id)
        line_style = ET.SubElement(style, 'LineStyle')
        ET.SubElement(line_style, 'color').text = "7f00ffff"
        ET.SubElement(line_style, 'width').text = "4"
        
        folder = ET.SubElement(document, 'Folder')
        ET.SubElement(folder, 'name').text = f"Track - {uid}"
        
        placemark = ET.SubElement(folder, 'Placemark')
        ET.SubElement(placemark, 'name').text = f"Path: {uid}"
        ET.SubElement(placemark, 'styleUrl').text = f"#{style_id}"
        
        line_string = ET.SubElement(placemark, 'LineString')
        ET.SubElement(line_string, 'extrude').text = "1"
        ET.SubElement(line_string, 'tessellate').text = "1"
        ET.SubElement(line_string, 'altitudeMode').text = "relativeToGround"
        
        coords_str = " ".join([f"{p['lon']},{p['lat']},{p.get('alt', 0)}" for p in user_track])
        ET.SubElement(line_string, 'coordinates').text = coords_str

    return ET.tostring(kml, encoding='utf-8', method='xml')


def build_multi_playback_map_html(room_data, selected_user="🌐 All Users (Combined)"):
    tracks_dict = room_data.get("tracks", {})
    members_dict = room_data.get("members", {})
    
    payload = {}
    max_steps = 0
    
    target_users = list(tracks_dict.keys()) if selected_user == "🌐 All Users (Combined)" else [selected_user]

    for uid in target_users:
        track = tracks_dict.get(uid, [])
        if track:
            color = members_dict.get(uid, {}).get("color", "blue")
            icon_url, _ = marker_icon_urls(color)
            payload[uid] = {
                "color": color,
                "icon_url": icon_url,
                "points": [{"lat": p["lat"], "lon": p["lon"], "time": fmt_time(p["ts"])} for p in track]
            }
            if len(track) > max_steps:
                max_steps = len(track)

    payload_json = json.dumps(payload)

    return f"""
    <div id="playback-container" style="height:380px; width:100%; position:relative;">
        <div id="playback-map" style="height:320px; width:100%;"></div>
        <div style="padding:10px; background:#f8f9fa; display:flex; align-items:center; gap:10px;">
            <button id="playBtn" onclick="togglePlay()" style="padding:5px 15px; background:#1E88E5; color:white; border:none; border-radius:4px; cursor:pointer;">▶ Play</button>
            <input type="range" id="timeSlider" min="0" max="{max(0, max_steps-1)}" value="0" oninput="seekPath(this.value)" style="flex-grow:1;">
            <span id="timeDisplay" style="font-size:12px; font-family:sans-serif; color:#333;">--:--:--</span>
        </div>
    </div>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css" />
    <script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"></script>
    <script>
        var trackData = {payload_json};
        var users = Object.keys(trackData);
        
        if (users.length > 0) {{
            var firstUser = users[0];
            var firstPt = trackData[firstUser].points[0];
            
            var pbMap = L.map('playback-map').setView([firstPt.lat, firstPt.lon], 15);
            L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png').addTo(pbMap);
            
            var markers = {{}};
            var polylines = {{}};
            var allBounds = L.latLngBounds();

            users.forEach(function(uid) {{
                var uData = trackData[uid];
                var latlngs = uData.points.map(p => [p.lat, p.lon]);
                
                var poly = L.polyline(latlngs, {{color: uData.color, weight: 3, opacity: 0.7}}).addTo(pbMap);
                polylines[uid] = poly;
                allBounds.extend(poly.getBounds());
                
                var icon = L.icon({{
                    iconUrl: uData.icon_url,
                    shadowUrl: "{MARKER_SHADOW}",
                    iconSize: [25, 41],
                    iconAnchor: [12, 41]
                }});
                
                markers[uid] = L.marker([uData.points[0].lat, uData.points[0].lon], {{icon: icon}})
                    .bindTooltip("📍 " + uid)
                    .addTo(pbMap);
            }});
            
            pbMap.fitBounds(allBounds);
            
            var currentIndex = 0;
            var maxSteps = {max_steps};
            var isPlaying = false;
            var interval = null;

            function updatePositions(index) {{
                currentIndex = index;
                var latestTime = "--:--:--";
                
                users.forEach(function(uid) {{
                    var pts = trackData[uid].points;
                    var idx = Math.min(index, pts.length - 1);
                    var p = pts[idx];
                    markers[uid].setLatLng([p.lat, p.lon]);
                    latestTime = p.time;
                }});
                
                document.getElementById('timeSlider').value = index;
                document.getElementById('timeDisplay').innerText = latestTime;
            }}

            function seekPath(val) {{
                updatePositions(parseInt(val));
            }}

            function togglePlay() {{
                var btn = document.getElementById('playBtn');
                if (isPlaying) {{
                    clearInterval(interval);
                    isPlaying = false;
                    btn.innerText = "▶ Play";
                }} else {{
                    isPlaying = true;
                    btn.innerText = "⏸ Pause";
                    interval = setInterval(function() {{
                        if (currentIndex >= maxSteps - 1) {{
                            clearInterval(interval);
                            isPlaying = false;
                            btn.innerText = "▶ Play";
                        }} else {{
                            updatePositions(currentIndex + 1);
                        }}
                    }}, 700);
                }}
            }}
            updatePositions(0);
        }}
    </script>
    """


def build_base_map_html(center, zoom, room_id):
    return f"""
    <div id="geoadjust-map-anchor" data-room="{room_id}" style="height:450px;width:100%;">
      <div id="geoadjust-leaflet-map" style="height:100%;width:100%;"></div>
    </div>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css" />
    <script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"></script>
    <script>
      var geoMap = L.map('geoadjust-leaflet-map').setView([{center[0]}, {center[1]}], {zoom});
      L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png', {{
          maxZoom: 19,
          attribution: '&copy; OpenStreetMap contributors'
      }}).addTo(geoMap);

      window.geoadjustMarkers = {{}};
      window.geoadjustPaths = {{}};

      window.updateMarkers = function(users) {{
          var seen = {{}};
          users.forEach(function(u) {{
              seen[u.id] = true;
              var latlng = [u.lat, u.lon];
              var icon = L.icon({{
                  iconUrl: u.icon_url,
                  shadowUrl: "{MARKER_SHADOW}",
                  iconSize: [25, 41],
                  iconAnchor: [12, 41],
                  popupAnchor: [1, -34],
                  shadowSize: [41, 41],
              }});
              if (window.geoadjustMarkers[u.id]) {{
                  window.geoadjustMarkers[u.id].setLatLng(latlng);
                  window.geoadjustMarkers[u.id].setIcon(icon);
                  window.geoadjustMarkers[u.id].setPopupContent(u.popup);
                  window.geoadjustMarkers[u.id].setTooltipContent(u.tooltip);
              }} else {{
                  window.geoadjustMarkers[u.id] = L.marker(latlng, {{icon: icon}})
                      .addTo(geoMap)
                      .bindPopup(u.popup)
                      .bindTooltip(u.tooltip);
              }}

              if (u.path && u.path.length > 1) {{
                  if (window.geoadjustPaths[u.id]) {{
                      window.geoadjustPaths[u.id].setLatLngs(u.path);
                      window.geoadjustPaths[u.id].setStyle({{color: u.path_color}});
                  }} else {{
                      window.geoadjustPaths[u.id] = L.polyline(u.path, {{
                          color: u.path_color, weight: 3, opacity: 0.7
                      }}).addTo(geoMap);
                  }}
              }} else if (window.geoadjustPaths[u.id]) {{
                  geoMap.removeLayer(window.geoadjustPaths[u.id]);
                  delete window.geoadjustPaths[u.id];
              }}
          }});
          Object.keys(window.geoadjustMarkers).forEach(function(id) {{
              if (!seen[id]) {{
                  geoMap.removeLayer(window.geoadjustMarkers[id]);
                  delete window.geoadjustMarkers[id];
                  if (window.geoadjustPaths[id]) {{
                      geoMap.removeLayer(window.geoadjustPaths[u.id]);
                      delete window.geoadjustPaths[id];
                  }}
              }}
          }});
      }};

      window.addEventListener('message', function(event) {{
          if (event.data && event.data.type === 'geoadjust_update' && event.data.room === "{room_id}") {{
              window.updateMarkers(event.data.users);
          }}
      }});
    </script>
    """


def build_updater_html(room_id, users_payload):
    payload_json = json.dumps(users_payload)
    return f"""
    <script>
    (function() {{
        var payload = {payload_json};
        try {{
            var frames = window.parent.document.querySelectorAll('iframe');
            for (var i = 0; i < frames.length; i++) {{
                try {{
                    var doc = frames[i].contentDocument || frames[i].contentWindow.document;
                    var anchor = doc.getElementById('geoadjust-map-anchor');
                    if (anchor && anchor.getAttribute('data-room') === "{room_id}") {{
                        frames[i].contentWindow.postMessage(
                            {{type: 'geoadjust_update', room: "{room_id}", users: payload}}, '*'
                        );
                        break;
                    }}
                }} catch (inner) {{ }}
            }}
        }} catch (e) {{ }}
    }})();
    </script>
    """


def build_wakelock_html():
    return """
    <script>
    (function() {
        async function requestWakeLock() {
            try {
                if ('wakeLock' in navigator) {
                    window.geoadjustWakeLock = await navigator.wakeLock.request('screen');
                }
            } catch (e) { }
        }
        requestWakeLock();
        document.addEventListener('visibilitychange', function() {
            if (document.visibilityState === 'visible') {
                requestWakeLock();
            }
        });
    })();
    </script>
    """


def render_single_point_downloads(df_res, filename_prefix="Single_Point_Result"):
    """Helper function to render Excel and CSV download buttons for Single Point results."""
    excel_buf = io.BytesIO()
    with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
        df_res.to_excel(writer, sheet_name="Result", index=False)
        
    st.markdown("---")
    st.subheader("📥 Download Output Result")
    d_col1, d_col2 = st.columns(2)
    with d_col1:
        st.download_button(
            label="📄 Download CSV",
            data=df_res.to_csv(index=False).encode("utf-8"),
            file_name=f"{filename_prefix}.csv",
            mime="text/csv",
            use_container_width=True
        )
    with d_col2:
        st.download_button(
            label="📊 Download Excel (.xlsx)",
            data=excel_buf.getvalue(),
            file_name=f"{filename_prefix}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True
        )


# --- 2. Main Navigation Tabs ---
tab1, tab_traverse, tab2, tab3, tab4 = st.tabs([
    "📏 1D Levelling",
    "📐 2D Traverse",
    "🛰️ 3D GNSS",
    "📍 Real-Time Tracking",
    "🧭 Datum Transformation",
])

# =========================================================
# TAB 1: 1D NETWORK ADJUSTMENT
# =========================================================
with tab1:
    st.header("📏 1D Leveling Network Adjustment")

    if "proj_meta" not in st.session_state:
        st.session_state["proj_meta"] = {
            "name": "Jalan Contoh 2025",
            "date": datetime.now().date(),
            "instrument": "Leica NA320",
            "observer": auth["username"],
            "bm_name": "BM1",
            "bm_height": 100.0000
        }

    input_method = st.radio(
        "Select Data Input Method:",
        ["📁 Upload CSV / Excel File", "✍️ Manual Key-in"],
        horizontal=True,
        key="1d_input_method"
    )

    st.markdown("---")
    df_input = None

    if input_method == "📁 Upload CSV / Excel File":
        # --- Example Data Input Guide & Sample Downloads ---
        with st.expander("📖 Example Data Input Formats & Sample Templates (.csv / .xlsx)", expanded=False):
            st.markdown("Your `.csv` or `.xlsx` file can follow either of the two formats below (`Distance (m)` is optional; blank distances remain missing; equal weighting is available):")
            ex_col1, ex_col2 = st.columns(2)

            sample_dh_df = pd.DataFrame([
                {"From": "BM1", "To": "CP01", "Diff Height (m)": -0.4525, "Distance (m)": 32.1500},
                {"From": "CP01", "To": "CP02", "Diff Height (m)": -0.9941, "Distance (m)": 52.1330},
                {"From": "CP02", "To": "BM1", "Diff Height (m)": 1.4469, "Distance (m)": 48.2000},
            ])
            sample_bsfs_df = pd.DataFrame([
                {"From": "BM1", "To": "CP01", "Backsight (m)": 1.1240, "Foresight (m)": 1.5765, "Distance (m)": 32.1500},
                {"From": "CP01", "To": "CP02", "Backsight (m)": 0.8920, "Foresight (m)": 1.8861, "Distance (m)": 52.1330},
                {"From": "CP02", "To": "BM1", "Backsight (m)": 2.1050, "Foresight (m)": 0.6581, "Distance (m)": 48.2000},
            ])

            with ex_col1:
                st.markdown("**Format 1: Elevation Difference (`From, To, Diff Height (m), Distance (m) [Optional]`)**")
                st.dataframe(sample_dh_df, use_container_width=True, hide_index=True)
                b_dh1, b_dh2 = st.columns(2)
                with b_dh1:
                    st.download_button(
                        "⬇️ Sample dH (.csv)",
                        data=sample_dh_df.to_csv(index=False).encode("utf-8"),
                        file_name="Sample_1D_DiffHeight.csv",
                        mime="text/csv",
                        use_container_width=True,
                        key="dl_sample_dh_csv"
                    )
                with b_dh2:
                    buf_dh_xlsx = io.BytesIO()
                    with pd.ExcelWriter(buf_dh_xlsx, engine="openpyxl") as writer:
                        sample_dh_df.to_excel(writer, index=False, sheet_name="Leveling_dH")
                    st.download_button(
                        "⬇️ Sample dH (.xlsx)",
                        data=buf_dh_xlsx.getvalue(),
                        file_name="Sample_1D_DiffHeight.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True,
                        key="dl_sample_dh_xlsx"
                    )

            with ex_col2:
                st.markdown("**Format 2: Backsight & Foresight (`From, To, Backsight / BS (m), Foresight / FS (m), Distance (m) [Optional]`)**")
                st.dataframe(sample_bsfs_df, use_container_width=True, hide_index=True)
                st.download_button("Sample BS/FS without distance (.csv)", sample_bsfs_df.drop(columns=["Distance (m)"]).to_csv(index=False), "Sample_1D_NoDistance.csv", "text/csv", key="dl_no_dist")
                st.download_button("Sample setup weighting (.csv)", sample_bsfs_df.drop(columns=["Distance (m)"]).assign(Setups=1).to_csv(index=False), "Sample_1D_Setups.csv", "text/csv", key="dl_setups")
                b_bs1, b_bs2 = st.columns(2)
                with b_bs1:
                    st.download_button(
                        "⬇️ Sample BS/FS (.csv)",
                        data=sample_bsfs_df.to_csv(index=False).encode("utf-8"),
                        file_name="Sample_1D_BS_FS.csv",
                        mime="text/csv",
                        use_container_width=True,
                        key="dl_sample_bsfs_csv"
                    )
                with b_bs2:
                    buf_bs_xlsx = io.BytesIO()
                    with pd.ExcelWriter(buf_bs_xlsx, engine="openpyxl") as writer:
                        sample_bsfs_df.to_excel(writer, index=False, sheet_name="Leveling_BS_FS")
                    st.download_button(
                        "⬇️ Sample BS/FS (.xlsx)",
                        data=buf_bs_xlsx.getvalue(),
                        file_name="Sample_1D_BS_FS.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True,
                        key="dl_sample_bsfs_xlsx"
                    )

        # --- Project Information (Matches Manual Key-in PDF Report Header) ---
        st.subheader("📝 Project & Benchmark Settings")
        meta = st.session_state["proj_meta"]
        col_m1, col_m2, col_m3, col_m4 = st.columns(4)
        with col_m1:
            upl_proj_name = st.text_input("Project Name", value=meta["name"], key="1d_upl_pname")
        with col_m2:
            upl_proj_date = st.date_input("Date", value=meta["date"], key="1d_upl_pdate")
        with col_m3:
            upl_proj_inst = st.text_input("Name of Instrument", value=meta["instrument"], key="1d_upl_pinst")
        with col_m4:
            upl_proj_obs = st.text_input("Observer", value=meta["observer"], key="1d_upl_pobs")

        col_cfg1, col_cfg2, col_cfg3 = st.columns(3)
        with col_cfg1:
            bm_name = st.text_input("Fixed Benchmark Station Name", value=meta.get("bm_name", "BM1"), key="1d_bm_name_upl")
            has_header = st.checkbox("File contains a header row", value=True, key="1d_header")
        with col_cfg2:
            bm_height = st.number_input("Benchmark Known RL (m)", value=float(meta.get("bm_height", 100.0000)), step=0.0001, format="%.4f", key="1d_bm_height_upl")
            instrument_std_1d = st.number_input("Instrument Std Error (m/√km)", value=0.003, step=0.001, format="%.4f", key="1d_inst_std_upl", help="StarNet default: 0.003 m/√km. Used to compute observation weights: StdErr = C × √(D_km)")
        with col_cfg3:
            custom_filename = st.text_input("Output Filename Base", value=f"1D_Report_{upl_proj_name.replace(' ', '_')}", key="1d_out_name_upl")

        upl_weights = lev_weight_settings("upl_weights")
        four_col_format = st.radio("Four-column layout (headerless or unrecognized headers)", ["BS/FS", "dH + Distance"], horizontal=True, key="lev_four_cols")
        uploaded_file = st.file_uploader("Upload Leveling File (.csv or .xlsx)", type=["csv", "xlsx"], key="1d_file_uploader")

        if uploaded_file is not None:
            try:
                df_input = parse_1d_uploaded_file(uploaded_file, has_header=has_header, four_col_format=four_col_format)

                st.subheader(f"📋 Input Data Preview ({len(df_input)} Observations)")
                preview_cfg = {
                    "Diff in Height (m)": st.column_config.NumberColumn("Diff in Height (m)", format="%.4f"),
                    "Distance (m)": st.column_config.NumberColumn("Distance (m)", format="%.4f"),
                }
                if "Backsight (m)" in df_input.columns:
                    preview_cfg["Backsight (m)"] = st.column_config.NumberColumn("Backsight (m)", format="%.4f")
                if "Foresight (m)" in df_input.columns:
                    preview_cfg["Foresight (m)"] = st.column_config.NumberColumn("Foresight (m)", format="%.4f")

                st.dataframe(
                    df_input,
                    use_container_width=True,
                    hide_index=True,
                    column_config=preview_cfg
                )

            except Exception as e:
                st.error(f"Data loading error: {e}")

    else:
        if "wizard_step" not in st.session_state:
            st.session_state["wizard_step"] = 1
        if "manual_records" not in st.session_state:
            st.session_state["manual_records"] = []

        step = st.session_state["wizard_step"]
        st.markdown(f"### 🧙‍♂️ Wizard Step {step} of 3")

        if step == 1:
            st.subheader("Step 1: Project Information & Benchmark Setup")
            meta = st.session_state["proj_meta"]
            
            p_name = st.text_input("Project Name", value=meta["name"], key="w_pname")
            p_date = st.date_input("Date", value=meta["date"], key="w_pdate")
            p_inst = st.text_input("Name of Instrument", value=meta["instrument"], key="w_pinst")
            p_obs = st.text_input("Observer", value=meta["observer"], key="w_pobs")
            p_inst_std = st.number_input("Instrument Std Error (m/√km)", value=meta.get("instrument_std", 0.003), step=0.001, format="%.4f", key="w_inst_std", help="StarNet default: 0.003 m/√km")
            
            manual_weights = lev_weight_settings("manual_weights")
            col_b1, col_b2 = st.columns(2)
            with col_b1:
                p_bm_name = st.text_input("Fixed Benchmark Station Name", value=meta["bm_name"], key="w_bm_name")
            with col_b2:
                p_bm_height = st.number_input("Benchmark Known RL (m)", value=meta["bm_height"], format="%.4f", key="w_bm_height")

            if st.button("Next ➔ Enter Observations", type="primary", use_container_width=True):
                st.session_state["proj_meta"] = {
                    "name": p_name, "date": p_date, "instrument": p_inst,
                    "observer": p_obs, "bm_name": p_bm_name, "bm_height": p_bm_height,
                    "instrument_std": p_inst_std, "weight_settings": manual_weights
                }
                st.session_state["wizard_step"] = 2
                st.rerun()

        elif step == 2:
            st.subheader("Step 2: Enter Observations")
            meta = st.session_state["proj_meta"]
            st.info(f"Project: **{meta['name']}** | Benchmark: **{meta['bm_name']} ({meta['bm_height']:.4f} m)**")

            input_mode = st.radio(
                "Select observation input mode:",
                ["🧮 Backsight (BS) & Foresight (FS)", "📐 Direct Difference in Height (dH)"],
                horizontal=True,
                key="lev_input_mode",
                help="Choose whether to enter raw staff readings (BS/FS) or the pre-computed elevation difference (dH = BS - FS)."
            )
            use_bs_fs = (input_mode == "🧮 Backsight (BS) & Foresight (FS)")

            pending_next_from = st.session_state.pop("lev_pending_next_from", None)
            if pending_next_from is not None:
                st.session_state["lev_draft_from"] = pending_next_from
                st.session_state["lev_draft_to"] = ""
                st.session_state["lev_draft_bs"] = ""
                st.session_state["lev_draft_fs"] = ""
                st.session_state["lev_draft_dh"] = ""
                st.session_state["lev_draft_dist"] = ""
                st.session_state["lev_draft_setups"] = ""
                st.session_state.pop("lev_records_editor", None)

            if "lev_draft_from" not in st.session_state:
                st.session_state["lev_draft_from"] = meta["bm_name"]
            if "lev_draft_to" not in st.session_state:
                st.session_state["lev_draft_to"] = ""
            for field in ("lev_draft_bs", "lev_draft_fs", "lev_draft_dh", "lev_draft_dist"):
                if field not in st.session_state:
                    st.session_state[field] = ""

            st.caption("After adding a record, its To Station is automatically carried forward as the next From Station.")

            with st.form("obs_form"):
                col_o1, col_o2 = st.columns(2)
                with col_o1:
                    from_stn = st.text_input("From Station (e.g. BM1)", key="lev_draft_from")
                    if use_bs_fs:
                        bs_text = st.text_input("Backsight (BS) value (m)", key="lev_draft_bs", placeholder="e.g. 1.5230")
                    else:
                        dh_text = st.text_input("Difference in Height (dH) value (m)", key="lev_draft_dh", placeholder="e.g. -0.4525")
                with col_o2:
                    to_stn = st.text_input("To Station (e.g. CP01)", key="lev_draft_to", placeholder="e.g. CP01")
                    if use_bs_fs:
                        fs_text = st.text_input("Foresight (FS) value (m)", key="lev_draft_fs", placeholder="e.g. 0.6120")
                dist_text = st.text_input("Distance (m) [Optional]", key="lev_draft_dist", placeholder="e.g. 120.50")
                setup_text = st.text_input("Number of setups (optional; required for setup weighting)", placeholder="1", key="lev_draft_setups")
                submitted = st.form_submit_button("➕ Add Observation Record", use_container_width=True)

            if submitted:
                try:
                    origin, target = from_stn.strip(), to_stn.strip()
                    if not origin or not target:
                        raise ValueError("From Station and To Station are required.")
                    if origin.casefold() == target.casefold():
                        raise ValueError("From Station and To Station must be different.")

                    distance = float(dist_text) if dist_text.strip() else None
                    setups = int(setup_text) if setup_text.strip() else None
                    if setups is not None and setups <= 0:
                        raise ValueError("Setups must be positive.")
                    if distance is not None and (not math.isfinite(distance) or distance <= 0):
                        raise ValueError("Distance must be a finite number greater than zero.")

                    if use_bs_fs:
                        bs_val = float(bs_text)
                        fs_val = float(fs_text)
                        if not all(math.isfinite(v) for v in (bs_val, fs_val)):
                            raise ValueError("BS and FS readings must be finite numbers.")
                        record = {
                            "From": origin, "To": target,
                            "Backsight (m)": bs_val, "Foresight (m)": fs_val,
                            "Diff in Height (m)": bs_val - fs_val,
                            "Distance (m)": distance,
                        }
                    else:
                        dh_val = float(dh_text)
                        if not math.isfinite(dh_val):
                            raise ValueError("Difference in Height must be a finite number.")
                        record = {
                            "From": origin, "To": target,
                            "Backsight (m)": None, "Foresight (m)": None,
                            "Diff in Height (m)": dh_val,
                            "Distance (m)": distance,
                        }

                    record["Setups"] = setups
                    st.session_state["manual_records"].append(record)
                    st.session_state["lev_pending_next_from"] = target
                    st.success(f"Added {origin} → {target}. Next From Station: {target}.")
                    st.rerun()
                except ValueError as exc:
                    st.error(f"Invalid observation: {exc}")

            if st.session_state["manual_records"]:
                st.markdown("#### 📑 Collected Observations:")
                st.caption("Double-click a cell to edit. Tick Delete to remove a row, then click Save Changes.")
                current = pd.DataFrame(st.session_state["manual_records"])
                if "Setups" not in current:
                    current["Setups"] = None
                for numeric_col in ("Distance (m)", "Setups", "Backsight (m)", "Foresight (m)", "Diff in Height (m)"):
                    current[numeric_col] = pd.to_numeric(current[numeric_col], errors="coerce")
                current.insert(0, "Delete", False)

                column_config = {
                    "Setups": st.column_config.NumberColumn("Setups", min_value=1, step=1, required=False),
                    "Delete": st.column_config.CheckboxColumn("Delete", default=False),
                    "From": st.column_config.TextColumn("From Station", required=True),
                    "To": st.column_config.TextColumn("To Station", required=True),
                    "Distance (m)": st.column_config.NumberColumn("Distance (m)", format="%.4f", min_value=0.000001, required=False),
                }
                if use_bs_fs:
                    column_config["Backsight (m)"] = st.column_config.NumberColumn("BS (m)", format="%.4f", required=True)
                    column_config["Foresight (m)"] = st.column_config.NumberColumn("FS (m)", format="%.4f", required=True)
                    column_config["Diff in Height (m)"] = st.column_config.NumberColumn("dH (m)", format="%.4f", disabled=True)
                else:
                    column_config["Backsight (m)"] = st.column_config.NumberColumn("BS (m)", format="%.4f", disabled=True)
                    column_config["Foresight (m)"] = st.column_config.NumberColumn("FS (m)", format="%.4f", disabled=True)
                    column_config["Diff in Height (m)"] = st.column_config.NumberColumn("dH (m)", format="%.4f", required=True)

                edited = st.data_editor(
                    current, hide_index=True, use_container_width=True,
                    num_rows="fixed", key="lev_records_editor",
                    column_config=column_config,
                )
                c_save, c_clear = st.columns(2)
                with c_save:
                    if st.button("💾 Save Changes / Delete Selected", use_container_width=True, type="primary"):
                        try:
                            revised = []
                            for _, row in edited.iterrows():
                                if bool(row["Delete"]):
                                    continue
                                origin, target = str(row["From"]).strip(), str(row["To"]).strip()
                                if not origin or not target or origin.casefold() == target.casefold():
                                    raise ValueError("Every retained row needs two different station names.")
                                distance = float(row["Distance (m)"]) if pd.notna(row["Distance (m)"]) else None
                                if distance is not None and (not math.isfinite(distance) or distance <= 0):
                                    raise ValueError("Every retained row needs a positive distance.")

                                if use_bs_fs:
                                    bs = float(row["Backsight (m)"])
                                    fs = float(row["Foresight (m)"])
                                    if not all(math.isfinite(v) for v in (bs, fs)):
                                        raise ValueError("BS and FS must be finite numbers.")
                                    revised.append({
                                        "From": origin, "To": target,
                                        "Backsight (m)": bs, "Foresight (m)": fs,
                                        "Diff in Height (m)": bs - fs,
                                        "Distance (m)": distance,
                                    })
                                else:
                                    dh = float(row["Diff in Height (m)"])
                                    if not math.isfinite(dh):
                                        raise ValueError("dH must be a finite number.")
                                    revised.append({
                                        "From": origin, "To": target,
                                        "Backsight (m)": None, "Foresight (m)": None,
                                        "Diff in Height (m)": dh,
                                        "Distance (m)": distance,
                                    })

                                revised[-1]["Setups"] = row["Setups"] if pd.notna(row["Setups"]) else None
                            st.session_state["manual_records"] = revised
                            st.session_state["lev_pending_next_from"] = (
                                revised[-1]["To"] if revised else meta["bm_name"]
                            )
                            st.success("Observation changes saved.")
                            st.rerun()
                        except (ValueError, TypeError) as exc:
                            st.error(f"Cannot save changes: {exc}")
                with c_clear:
                    if st.button("🗑️ Clear All Records", use_container_width=True):
                        st.session_state["manual_records"] = []
                        st.session_state["lev_pending_next_from"] = meta["bm_name"]
                        st.rerun()

            col_nav1, col_nav2 = st.columns(2)
            with col_nav1:
                if st.button("⬅️ Back to Project Info", use_container_width=True):
                    st.session_state["wizard_step"] = 1
                    st.rerun()
            with col_nav2:
                if st.button("Next ➔ Review & Compute", type="primary", use_container_width=True):
                    if not st.session_state["manual_records"]:
                        st.warning("Please add at least one observation record before proceeding.")
                    else:
                        st.session_state["wizard_step"] = 3
                        st.rerun()

        elif step == 3:
            st.subheader("Step 3: Review Collected Data & Compute Adjustment")
            meta = st.session_state["proj_meta"]
            
            st.markdown(f"**Project Name:** {meta['name']} | **Date:** {meta['date']} | **Instrument:** {meta['instrument']} | **Observer:** {meta['observer']}")
            st.markdown(f"**Benchmark:** {meta['bm_name']} ({meta['bm_height']:.4f} m)")

            df_input = pd.DataFrame(st.session_state["manual_records"])
            st.markdown("#### 📊 Final Review of Input Data")
            st.dataframe(df_input, use_container_width=True, hide_index=True)

            col_w_back, col_w_comp = st.columns(2)
            with col_w_back:
                if st.button("⬅️ Back to Add Observations", use_container_width=True):
                    st.session_state["wizard_step"] = 2
                    st.rerun()
            with col_w_comp:
                if st.button("🚀 Run 1D Adjustment", type="primary", use_container_width=True):
                    try:
                        res = adjust_1d_network(df_input, meta["bm_name"], meta["bm_height"], instrument_std=meta.get("instrument_std", 0.003), **meta.get("weight_settings", {}))
                        st.session_state["results_1d"] = res
                        st.session_state["custom_filename_1d"] = f"1D_Report_{meta['name'].replace(' ', '_')}"
                        APP_REGISTRY[auth["room_id"]]["data_store"]["results_1d"] = res
                        st.success("Adjustment Complete!")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Adjustment error: {e}")

    if input_method == "📁 Upload CSV / Excel File" and df_input is not None:
        bm_name = st.session_state.get("1d_bm_name_upl", "BM1")
        bm_height = st.session_state.get("1d_bm_height_upl", 100.0)
        instrument_std_1d = st.session_state.get("1d_inst_std_upl", 0.003)
        custom_filename = st.session_state.get("1d_out_name_upl", "1D_Adjustment_Report")

        if st.button("🚀 Run 1D Adjustment", type="primary", use_container_width=True):
            with st.spinner("Computing Least Squares Adjustment..."):
                try:
                    st.session_state["proj_meta"] = {
                        "name": st.session_state.get("1d_upl_pname", "Jalan Contoh 2025"),
                        "date": st.session_state.get("1d_upl_pdate", datetime.now().date()),
                        "instrument": st.session_state.get("1d_upl_pinst", "Leica NA320"),
                        "observer": st.session_state.get("1d_upl_pobs", auth["username"]),
                        "bm_name": bm_name,
                        "bm_height": bm_height,
                        "instrument_std": instrument_std_1d,
                    }
                    res = adjust_1d_network(df_input, bm_name, bm_height, instrument_std=instrument_std_1d, **upl_weights)
                    st.session_state["results_1d"] = res
                    st.session_state["custom_filename_1d"] = custom_filename
                    APP_REGISTRY[auth["room_id"]]["data_store"]["results_1d"] = res
                    st.success("Adjustment Complete!")
                except Exception as e:
                    st.error(f"Adjustment error: {e}")

    if "results_1d" not in st.session_state and "results_1d" in APP_REGISTRY[auth["room_id"]]["data_store"]:
        st.session_state["results_1d"] = APP_REGISTRY[auth["room_id"]]["data_store"]["results_1d"]

    if "results_1d" in st.session_state:
        res = st.session_state["results_1d"]
        meta = st.session_state.get("proj_meta", {
            "name": "Jalan Contoh 2025", "date": datetime.now().date(),
            "instrument": "Leica NA320", "observer": auth["username"]
        })

        # Ensure STAR*NET Error Factor bounds format even on cached session results
        dof_val = res.get("dof", 0)
        chi2_lo = res.get("chi2_lower", 0.0)
        chi2_hi = res.get("chi2_upper", 0.0)
        if dof_val > 0 and chi2_lo > 0 and res.get("chi2_bounds_format") != "error_factor":
            chi2_lo = math.sqrt(chi2_lo / dof_val)
            chi2_hi = math.sqrt(chi2_hi / dof_val)

        st.markdown("---")
        st.subheader("📊 Adjustment Statistical Summary (StarNet Format)")
        st.caption(f"Weighting: {res.get('weight_mode', 'legacy')} | Precision: {res.get('precision_label', 'legacy result')} | Chi-Square: {res.get('chi2_reason', '')}")
        m1, m2, m3, m4, m5, m6 = st.columns(6)
        m1.metric("Ref Variance (σ₀²)" if res.get("absolute_weights", True) else "Estimated Variance (m²)", lev_fmt(res["sigma0_sq"], 9 if not res.get("absolute_weights", True) else 6))
        m2.metric("Error Factor (σ₀)" if res.get("absolute_weights", True) else "Estimated SD (m)", lev_fmt(res["sigma0"], 6 if not res.get("absolute_weights", True) else 3))
        m3.metric("Unknowns", res.get("num_unknowns", "-"))
        m4.metric("Redundant Obs (DOF)", dof_val)
        m5.metric("Chi-Square Test (5%)", res["chi2_status"])
        m6.metric("Sum Sq of StdRes (vᵀPv)" if res.get("absolute_weights", True) else "Weighted RSS (m²)", lev_fmt(res["vTpv"], 9 if not res.get("absolute_weights", True) else 3))

        if chi2_lo > 0:
            st.info(f"Lower/Upper Bounds (Error Factor): {chi2_lo:.3f} / {chi2_hi:.3f}")

        col_tbl1, col_tbl2 = st.columns(2)
        with col_tbl1:
            st.subheader("📍 Adjusted Elevations & Error Propagation")
            st.dataframe(
                res["stations"],
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Adjusted RL (m)": st.column_config.NumberColumn("Adjusted RL (m)", format="%.4f"),
                    "Std Dev (m)": st.column_config.NumberColumn("Std Dev (m)", format="%.6f"),
                    "95% CI (m)": st.column_config.NumberColumn("95% CI (m)", format="%.6f"),
                }
            )

        with col_tbl2:
            st.subheader("📏 Adjusted Observations & Residuals")
            res_col_cfg = {
                "Diff in Height (m)": st.column_config.NumberColumn("Diff in Height (m)", format="%.4f"),
                "Distance (m)": st.column_config.NumberColumn("Distance (m)", format="%.4f"),
                "StdErr (m)": st.column_config.NumberColumn("StdErr (m)", format="%.4f"),
                "Residual (m)": st.column_config.NumberColumn("Residual (m)", format="%.4f"),
            }
            if "Backsight (m)" in res["residuals"].columns:
                res_col_cfg["Backsight (m)"] = st.column_config.NumberColumn("Backsight (m)", format="%.4f")
            if "Foresight (m)" in res["residuals"].columns:
                res_col_cfg["Foresight (m)"] = st.column_config.NumberColumn("Foresight (m)", format="%.4f")

            st.dataframe(
                res["residuals"],
                use_container_width=True,
                hide_index=True,
                column_config=res_col_cfg
            )

        st.markdown("---")
        
        from reportlab.lib.pagesizes import letter
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors

        def generate_pdf_report(res_data, project_meta):
            pdf_buffer = io.BytesIO()
            doc = SimpleDocTemplate(pdf_buffer, pagesize=letter, rightMargin=36, leftMargin=36, topMargin=36, bottomMargin=36)
            story = []
            styles = getSampleStyleSheet()

            title_style = ParagraphStyle(
                'ReportTitle', parent=styles['Heading1'], fontSize=18,
                textColor=colors.HexColor('#1E88E5'), alignment=1, spaceAfter=4
            )
            subtitle_style = ParagraphStyle(
                'ReportSubtitle', parent=styles['Normal'], fontSize=9,
                textColor=colors.HexColor('#555555'), alignment=1, spaceAfter=12
            )
            stat_label_style = ParagraphStyle(
                'StatLabel', parent=styles['Normal'], fontSize=9, leading=11
            )
            tbl_header_style = ParagraphStyle(
                'TblHeader', parent=styles['Normal'], fontSize=8.5, leading=10,
                textColor=colors.whitesmoke, alignment=1, fontName='Helvetica-Bold'
            )
            tbl_cell_style = ParagraphStyle(
                'TblCell', parent=styles['Normal'], fontSize=8.5, leading=10,
                alignment=1
            )

            story.append(Paragraph("GEOADJUST — 1D Levelling Adjustment Report", title_style))
            story.append(Paragraph("Geodetic Network Least Squares Adjustment System (StarNet-Aligned Model)", subtitle_style))
            story.append(Spacer(1, 8))

            meta_data = [
                [Paragraph("<b>Project Name:</b>", stat_label_style), Paragraph(str(project_meta.get('name', '-')), stat_label_style),
                 Paragraph("<b>Date:</b>", stat_label_style), Paragraph(str(project_meta.get('date', '-')), stat_label_style)],
                [Paragraph("<b>Instrument:</b>", stat_label_style), Paragraph(str(project_meta.get('instrument', '-')), stat_label_style),
                 Paragraph("<b>Observer:</b>", stat_label_style), Paragraph(str(project_meta.get('observer', '-')), stat_label_style)]
            ]
            t_meta = Table(meta_data, colWidths=[90, 180, 70, 200])
            t_meta.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#F8F9FA')),
                ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#DCDCDC')),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('PADDING', (0, 0), (-1, -1), 5),
                ('FONTSIZE', (0, 0), (-1, -1), 9),
            ]))
            story.append(t_meta)
            story.append(Spacer(1, 12))

            story.append(Paragraph("<b>Adjustment Statistical Summary</b>", styles['Heading2']))
            d_dof = res_data.get('dof', 0)
            c_lo = res_data.get('chi2_lower', 0.0)
            c_hi = res_data.get('chi2_upper', 0.0)
            if d_dof > 0 and c_lo > 0 and res_data.get('chi2_bounds_format') != 'error_factor':
                c_lo = math.sqrt(c_lo / d_dof)
                c_hi = math.sqrt(c_hi / d_dof)

            chi2_bounds_str = f"{c_lo:.3f} / {c_hi:.3f}" if c_lo > 0 else "N/A"
            absolute = res_data.get("absolute_weights", True)
            status = str(res_data["chi2_status"])
            status_color = "#008000" if status.startswith("Passed") else "#CC0000" if status.startswith("Failed") else "#555555"
            story.append(Paragraph("Weighting: " + html_escape(str(res_data.get("weight_mode", "legacy"))) + " | Chi-Square: " + html_escape(res_data.get("chi2_reason", "")), stat_label_style))
            stat_data = [
                [Paragraph("Number of Stations:", stat_label_style), str(res_data.get('num_stations', '-')),
                 Paragraph("Instrument Std Error:", stat_label_style), Paragraph(html_escape(res_data.get("precision_label", "Legacy result" )).replace("√", "sqrt(" ).replace("sqrt(km", "sqrt(km)"), stat_label_style)],
                [Paragraph("Number of Observations:", stat_label_style), str(res_data.get('num_obs', '-')),
                 Paragraph("Number of Unknowns:", stat_label_style), str(res_data.get('num_unknowns', '-'))],
                [Paragraph("Redundant Observations (DOF):", stat_label_style), str(d_dof),
                 Paragraph("Sum Sq of StdRes (v<super>T</super>Pv):" if absolute else "Weighted RSS (m<super>2</super>):", stat_label_style), lev_fmt(res_data["vTpv"], 9 if not absolute else 3)],
                [Paragraph("Error Factor (sigma<sub>0</sub>):" if absolute else "Estimated SD (m):", stat_label_style), lev_fmt(res_data["sigma0"], 6 if not absolute else 3),
                 Paragraph("A Posteriori Variance (sigma<sub>0</sub><super>2</super>):" if absolute else "Estimated Variance (m<super>2</super>):", stat_label_style), lev_fmt(res_data["sigma0_sq"], 9 if not absolute else 6)],
                [Paragraph("Chi-Square Test (5%):", stat_label_style), Paragraph(f'<font color="{status_color}"><b>{html_escape(status)}</b></font>', stat_label_style),
                 Paragraph("Lower/Upper Bounds:", stat_label_style), chi2_bounds_str],
            ]
            t_stat = Table(stat_data, colWidths=[145, 125, 145, 125])
            t_stat.setStyle(TableStyle([
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#DCDCDC')),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#FAFAFA')),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('PADDING', (0, 0), (-1, -1), 5),
                ('FONTSIZE', (0, 0), (-1, -1), 9),
            ]))
            story.append(t_stat)
            story.append(Paragraph("Station uncertainty: " + ("a priori covariance; normal 95% interval half-width." if absolute else "residual-estimated covariance; Student-t 95% interval half-width when redundancy exists."), stat_label_style))
            story.append(Spacer(1, 12))

            # --- Table 2: Adjusted Elevations and Error Propagation ---
            story.append(Paragraph("<b>Adjusted Elevations and Error Propagation (Meters)</b>", styles['Heading2']))
            stn_df = res_data['stations']
            stn_headers = [Paragraph(str(col), tbl_header_style) for col in stn_df.columns]
            stn_rows = []
            for _, row in stn_df.iterrows():
                stn_rows.append([
                    Paragraph(str(row["Station"]), tbl_cell_style),
                    Paragraph(f"{float(row['Adjusted RL (m)']):.4f}", tbl_cell_style),
                    Paragraph(lev_fmt(row["Std Dev (m)"], 6), tbl_cell_style),
                    Paragraph(lev_fmt(row["95% CI (m)"], 6), tbl_cell_style),
                    Paragraph(str(row["Status"]), tbl_cell_style),
                ])
            stn_table_data = [stn_headers] + stn_rows
            t_stn = Table(stn_table_data, colWidths=[70, 95, 95, 95, 185], repeatRows=1)
            t_stn.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E88E5')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
                ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('TOPPADDING', (0, 0), (-1, -1), 5),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
                ('LEFTPADDING', (0, 0), (-1, -1), 4),
                ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#DCDCDC')),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F9F9F9')])
            ]))
            story.append(t_stn)
            story.append(Spacer(1, 12))

            # --- Table 3: Adjusted Observations and Residuals ---
            story.append(Paragraph("<b>Adjusted Observations and Residuals</b>", styles['Heading2']))
            res_df = res_data['residuals']
            has_bs_fs = res_data.get('has_bs_fs', ('Backsight (m)' in res_df.columns and 'Foresight (m)' in res_df.columns))

            if has_bs_fs:
                display_cols = ["From", "To", "Backsight (m)", "Foresight (m)", "Diff in Height (m)", "Distance (m)", "StdErr (m)", "Residual (m)"]
                res_col_widths = [50, 50, 70, 70, 80, 75, 70, 75]
            else:
                display_cols = ["From", "To", "Diff in Height (m)", "Distance (m)", "StdErr (m)", "Residual (m)"]
                res_col_widths = [70, 70, 105, 100, 95, 100]

            if "Setups" in res_df.columns:
                display_cols.append("Setups")
                res_col_widths.append(50)
                res_col_widths = [w * 540 / sum(res_col_widths) for w in res_col_widths]
            res_headers = [Paragraph(col, tbl_header_style) for col in display_cols]
            res_rows = []
            for _, row in res_df.iterrows():
                formatted_row = []
                for col in display_cols:
                    if col in ("From", "To"):
                        formatted_row.append(Paragraph(str(row[col]), tbl_cell_style))
                    else:
                        if pd.isna(row[col]):
                            formatted_row.append(Paragraph("N/A", tbl_cell_style))
                            continue
                        num_val = float(row[col])
                        if abs(num_val) < 0.00005:
                            num_val = 0.0
                        formatted_row.append(Paragraph(f"{num_val:.4f}", tbl_cell_style))
                res_rows.append(formatted_row)

            res_table_data = [res_headers] + res_rows
            t_res = Table(res_table_data, colWidths=res_col_widths, repeatRows=1)
            t_res.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E88E5')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
                ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('TOPPADDING', (0, 0), (-1, -1), 5),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
                ('LEFTPADDING', (0, 0), (-1, -1), 4),
                ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#DCDCDC')),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F9F9F9')])
            ]))
            story.append(t_res)

            def add_header_footer(canvas, document):
                canvas.saveState()
                canvas.setFont('Helvetica', 8)
                canvas.setFillColor(colors.HexColor('#777777'))
                canvas.drawString(36, 20, "GEOADJUST Geodetic Network Adjustment Toolkit")
                canvas.drawRightString(576, 20, f"Page {document.page}")
                canvas.restoreState()

            doc.build(story, onFirstPage=add_header_footer, onLaterPages=add_header_footer)
            return pdf_buffer.getvalue()

        pdf_bytes = generate_pdf_report(res, meta)
        out_filename = st.session_state.get("custom_filename_1d", "1D_Adjustment_Report")

        st.download_button(
            label="📄 Download Official PDF Report with Header",
            data=pdf_bytes,
            file_name=f"{out_filename}.pdf",
            mime="application/pdf",
            use_container_width=True,
        )

with tab_traverse:
    render_traverse()
# =========================================================
# TAB 3: 3D GNSS NETWORK ADJUSTMENT
# =========================================================
with tab2:
    st.header("🛰️ 3D GNSS Vector Network Adjustment")
    st.caption("Parametric 3D Geodetic Vector Least Squares Adjustment (Supports Baseline CSV/Excel & RINEX 2.x/3.x)")

    # --- Project Metadata Header (Matches 1D Report Style) ---
    if "proj_meta_3d" not in st.session_state:
        st.session_state["proj_meta_3d"] = {
            "name": "3D GNSS Control Network",
            "date": datetime.now().date(),
            "instrument": "Dual-Frequency GNSS Receiver",
            "observer": auth["username"],
        }

    meta3d = st.session_state["proj_meta_3d"]
    st.subheader("📝 Project Information")
    c3m1, c3m2, c3m3, c3m4 = st.columns(4)
    with c3m1:
        p3_name = st.text_input("Project Name", value=meta3d["name"], key="3d_proj_name")
    with c3m2:
        p3_date = st.date_input("Date", value=meta3d["date"], key="3d_proj_date")
    with c3m3:
        p3_inst = st.text_input("Instrument / Receiver", value=meta3d["instrument"], key="3d_proj_inst")
    with c3m4:
        p3_obs = st.text_input("Observer", value=meta3d["observer"], key="3d_proj_obs")

    st.session_state["proj_meta_3d"] = {
        "name": p3_name,
        "date": p3_date,
        "instrument": p3_inst,
        "observer": p3_obs,
    }

    st.markdown("---")

    # --- Input Method Selection: Baseline CSV/Excel OR RINEX 2.x/3.x ---
    input_mode_3d = st.radio(
        "Select 3D Observation Input Method:",
        [
            "📊 Upload Baseline File (.csv / .xlsx)",
            "📡 Upload RINEX Files (Observation & Navigation 2.x / 3.x)",
        ],
        horizontal=True,
        key="3d_input_mode",
    )

    df_input_3d = None
    is_from_first_3d = False
    detected_stations_3d = []

    if input_mode_3d == "📊 Upload Baseline File (.csv / .xlsx)":
        has_header_3d = st.checkbox("File contains a header row", value=True, key="3d_header")
        uploaded_file_3d = st.file_uploader(
            "Upload Baseline Vector File (.xlsx or .csv) [To, From, dX, dY, dZ, Var_X, Cov_XY, Cov_XZ, Var_Y, Cov_YZ, Var_Z]",
            type=["xlsx", "csv"],
            key="3d_file_uploader",
        )
        if uploaded_file_3d is not None:
            try:
                if uploaded_file_3d.name.lower().endswith(".csv"):
                    df_input_3d = pd.read_csv(uploaded_file_3d, header=0 if has_header_3d else None)
                else:
                    df_input_3d = pd.read_excel(uploaded_file_3d, header=0 if has_header_3d else None)

                st.session_state["df_baselines_3d_active"] = df_input_3d
                st.session_state["3d_from_first_flag"] = False

                s_a = df_input_3d.iloc[:, 0].astype(str).str.strip().tolist()
                s_b = df_input_3d.iloc[:, 1].astype(str).str.strip().tolist()
                for s in s_a + s_b:
                    if s and s not in detected_stations_3d:
                        detected_stations_3d.append(s)
                st.session_state["detected_stations_3d"] = detected_stations_3d

                st.subheader(f"📋 Input Baseline Vector Preview ({len(df_input_3d)} Baselines)")
                st.dataframe(df_input_3d.head(15), use_container_width=True, hide_index=True)
            except Exception as e:
                st.error(f"Baseline file loading error: {e}")

    else:
        st.info("Upload two or more RINEX Observation files (`.obs`, `.o`, `.11O`, `.24o`, `.rnx`) and corresponding Broadcast Navigation file(s) (`.nav`, `.n`, `.11n`, `.24n`, `.rnx`). Both RINEX 2.x and 3.x are supported.")
        r_col1, r_col2 = st.columns(2)
        with r_col1:
            rinex_obs_files = st.file_uploader(
                "Upload RINEX Observation Files (2+ stations)",
                accept_multiple_files=True,
                key="rinex_obs_uploader",
            )
        with r_col2:
            rinex_nav_files = st.file_uploader(
                "Upload RINEX Navigation File(s)",
                accept_multiple_files=True,
                key="rinex_nav_uploader",
            )

        # Immediately list stations from the uploaded RINEX observation filenames
        if rinex_obs_files:
            for of in rinex_obs_files:
                stn_from_file = extract_station_name_from_filename(of.name)
                if stn_from_file not in detected_stations_3d:
                    detected_stations_3d.append(stn_from_file)
            st.session_state["detected_stations_3d"] = detected_stations_3d

        if rinex_obs_files and rinex_nav_files:
            if st.button("⚙️ Process RINEX & Generate Baseline Vectors", use_container_width=True, key="btn_parse_rinex"):
                with st.spinner("Parsing RINEX 2.x/3.x headers, ephemerides, and computing baseline vectors..."):
                    try:
                        df_rnx_bl, df_rnx_stn = process_rinex_network(rinex_obs_files, rinex_nav_files)
                        st.session_state["df_baselines_3d_active"] = df_rnx_bl
                        st.session_state["df_rinex_stn_summary"] = df_rnx_stn
                        st.session_state["3d_from_first_flag"] = True
                        st.session_state["detected_stations_3d"] = df_rnx_stn["Station"].tolist()
                        st.success(f"Extracted {len(df_rnx_stn)} stations and {len(df_rnx_bl)} baseline vectors from RINEX files!")
                    except Exception as e:
                        st.error(f"RINEX processing error: {e}")

        if "df_rinex_stn_summary" in st.session_state:
            st.subheader("📡 Extracted RINEX Stations Summary")
            st.dataframe(st.session_state["df_rinex_stn_summary"], use_container_width=True, hide_index=True)

        if "df_baselines_3d_active" in st.session_state and st.session_state.get("3d_from_first_flag", False):
            df_input_3d = st.session_state["df_baselines_3d_active"]
            is_from_first_3d = True
            st.subheader("📐 Computed RINEX Baseline Vectors & Variance-Covariance")
            st.dataframe(df_input_3d, use_container_width=True, hide_index=True)

    if df_input_3d is None and "df_baselines_3d_active" in st.session_state:
        df_input_3d = st.session_state["df_baselines_3d_active"]
        is_from_first_3d = st.session_state.get("3d_from_first_flag", False)

    if not detected_stations_3d and "detected_stations_3d" in st.session_state:
        detected_stations_3d = st.session_state["detected_stations_3d"]

    st.markdown("---")

    # --- Constrained (Fixed) Station Configuration in Latitude, Longitude & Height ---
    st.subheader("📌 Constrained (Fixed) Station Configuration")
    st.caption(
        "Stations listed below are detected from your uploaded observation files. "
        "Tick **Fixed?** for one or more control stations and enter their known **Latitude**, **Longitude**, and **Ellipsoidal Height (m)**."
    )

    ellipsoid_3d_name = st.selectbox(
        "Reference Ellipsoid for Geodetic → ECEF Conversion:",
        list(dt.ELLIPSOIDS.keys()),
        index=0,
        key="3d_ellipsoid_sel",
    )

    # Sync station list automatically whenever uploaded observation files change
    station_list_sig = tuple(detected_stations_3d)
    if st.session_state.get("_last_3d_station_sig") != station_list_sig:
        st.session_state["_last_3d_station_sig"] = station_list_sig
        if detected_stations_3d:
            # Pre-populate approximate Lat/Lon/H if RINEX summary exists, otherwise clean defaults
            approx_geo_map = {}
            if "df_rinex_stn_summary" in st.session_state:
                for _, r_stn in st.session_state["df_rinex_stn_summary"].iterrows():
                    lat_est, lon_est, h_est = dt.cartesian_to_geo(
                        float(r_stn["Est. X (m)"]),
                        float(r_stn["Est. Y (m)"]),
                        float(r_stn["Est. Z (m)"]),
                        ellipsoid_3d_name,
                    )
                    approx_geo_map[r_stn["Station"]] = (round(lat_est, 8), round(lon_est, 8), round(h_est, 4))

            rows_init = []
            for idx_s, s_name in enumerate(detected_stations_3d):
                lat_def, lon_def, h_def = approx_geo_map.get(s_name, (1.48333333, 103.75000000, 10.0000))
                rows_init.append({
                    "Fixed?": (idx_s == 0),  # First station checked as Fixed by default
                    "Station": s_name,
                    "Latitude (DD or DMS)": str(lat_def),
                    "Longitude (DD or DMS)": str(lon_def),
                    "Ellipsoidal Height (m)": float(h_def),
                })
            st.session_state["fixed_stations_geo_df"] = pd.DataFrame(rows_init)
        else:
            st.session_state["fixed_stations_geo_df"] = pd.DataFrame([
                {
                    "Fixed?": True,
                    "Station": "SPGR",
                    "Latitude (DD or DMS)": "1.81583333",
                    "Longitude (DD or DMS)": "103.32083333",
                    "Ellipsoidal Height (m)": 25.0000,
                }
            ])

    edited_fixed_geo = st.data_editor(
        st.session_state["fixed_stations_geo_df"],
        num_rows="dynamic",
        use_container_width=True,
        hide_index=True,
        key="fixed_stations_geo_editor",
        column_config={
            "Fixed?": st.column_config.CheckboxColumn("Fixed?", default=False),
            "Station": st.column_config.TextColumn("Station Name", required=True),
            "Latitude (DD or DMS)": st.column_config.TextColumn(
                "Latitude (DD or DMS)",
                help="Enter Decimal Degrees (e.g. 4.37215000) or DMS (e.g. 4° 22' 19.74\")",
                required=True,
            ),
            "Longitude (DD or DMS)": st.column_config.TextColumn(
                "Longitude (DD or DMS)",
                help="Enter Decimal Degrees (e.g. 113.98412000) or DMS (e.g. 113° 59' 02.83\")",
                required=True,
            ),
            "Ellipsoidal Height (m)": st.column_config.NumberColumn(
                "Ellipsoidal Height (m)",
                format="%.4f",
                required=True,
            ),
        },
    )

    custom_filename_3d = st.text_input(
        "Output Report Filename Base",
        value=f"3D_Report_{p3_name.replace(' ', '_')}",
        key="3d_out_name",
    )

    if df_input_3d is not None:
        if st.button("🚀 Run 3D Network Adjustment", type="primary", use_container_width=True, key="btn_run_3d"):
            with st.spinner("Converting Geodetic (Lat, Lon, h) to ECEF & Computing 3D Least Squares..."):
                try:
                    fixed_dict = {}
                    fixed_geo_records = {}
                    for _, row in edited_fixed_geo.iterrows():
                        if not bool(row.get("Fixed?", False)):
                            continue
                        s_name = str(row["Station"]).strip()
                        if not s_name or s_name.lower() == "nan":
                            continue

                        lat_deg = parse_coordinate_to_deg(row["Latitude (DD or DMS)"])
                        lon_deg = parse_coordinate_to_deg(row["Longitude (DD or DMS)"])
                        if lat_deg is None or lon_deg is None or pd.isna(row["Ellipsoidal Height (m)"]):
                            raise ValueError(f"Missing Latitude, Longitude, or Height for fixed station '{s_name}'.")

                        h_val = float(row["Ellipsoidal Height (m)"])
                        X_f, Y_f, Z_f = dt.geo_to_cartesian(lat_deg, lon_deg, h_val, ellipsoid_3d_name)
                        fixed_dict[s_name] = [X_f, Y_f, Z_f]
                        fixed_geo_records[s_name] = (lat_deg, lon_deg, h_val)

                    if not fixed_dict:
                        raise ValueError("Please tick 'Fixed?' for at least one control station and provide its Latitude, Longitude, and Height.")

                    st.session_state["fixed_stations_geo_df"] = edited_fixed_geo.copy()
                    res3d = adjust_3d_network(
                        df_input_3d,
                        fixed_stations=fixed_dict,
                        jns=1,
                        from_first=is_from_first_3d,
                    )

                    # Append Geodetic (Lat, Lon, Ellipsoidal Height) columns to Adjusted Coordinates table
                    lat_out_col, lon_out_col, h_out_col = [], [], []
                    for _, s_row in res3d["stations"].iterrows():
                        st_n = s_row["Station"]
                        if st_n in fixed_geo_records:
                            la, lo, hh = fixed_geo_records[st_n]
                        else:
                            la, lo, hh = dt.cartesian_to_geo(
                                float(s_row["X (m)"]),
                                float(s_row["Y (m)"]),
                                float(s_row["Z (m)"]),
                                ellipsoid_3d_name,
                            )
                        lat_out_col.append(round(la, 8))
                        lon_out_col.append(round(lo, 8))
                        h_out_col.append(round(hh, 4))

                    res3d["stations"]["Latitude (°)"] = lat_out_col
                    res3d["stations"]["Longitude (°)"] = lon_out_col
                    res3d["stations"]["Ell. Height (m)"] = h_out_col

                    st.session_state["results_3d"] = res3d
                    st.session_state["custom_filename_3d"] = custom_filename_3d
                    APP_REGISTRY[auth["room_id"]]["data_store"]["results_3d"] = res3d
                    st.success("3D Network Adjustment Complete!")
                except Exception as e:
                    st.error(f"3D Adjustment error: {e}")

    # Restore cached session result if available
    if "results_3d" not in st.session_state and "results_3d" in APP_REGISTRY[auth["room_id"]]["data_store"]:
        st.session_state["results_3d"] = APP_REGISTRY[auth["room_id"]]["data_store"]["results_3d"]

    # =========================================================
    # DISPLAY 3D RESULTS, NETWORK PLOT & 1D-STYLED PDF REPORT
    # =========================================================
    if "results_3d" in st.session_state:
        res3d = st.session_state["results_3d"]
        st.markdown("---")
        st.subheader("📊 Adjustment Statistical Summary (StarNet Format)")

        m1, m2, m3, m4, m5, m6 = st.columns(6)
        m1.metric("Ref Variance (σ₀²)", f"{res3d['sigma0_sq']:.6f}")
        m2.metric("Error Factor (σ₀)", f"{res3d['sigma0']:.4f}")
        m3.metric("Unknowns", res3d.get("num_unknowns", "-"))
        m4.metric("Redundant Obs (DOF)", res3d["dof"])
        m5.metric("Chi-Square Test (5%)", res3d.get("chi2_status", "N/A"))
        m6.metric("Sum Sq of StdRes (vᵀPv)", f"{res3d['vTpv']:.4f}")

        if res3d.get("chi2_lower", 0.0) > 0:
            st.info(f"Lower/Upper Bounds (Error Factor): {res3d['chi2_lower']:.3f} / {res3d['chi2_upper']:.3f}")

        # --- Tables ---
        col_3d_tbl1, col_3d_tbl2 = st.columns(2)
        with col_3d_tbl1:
            st.subheader("📍 Adjusted Coordinates & Error Propagation")
            st.dataframe(
                res3d["stations"],
                use_container_width=True,
                hide_index=True,
                column_config={
                    "X (m)": st.column_config.NumberColumn("X (m)", format="%.4f"),
                    "Y (m)": st.column_config.NumberColumn("Y (m)", format="%.4f"),
                    "Z (m)": st.column_config.NumberColumn("Z (m)", format="%.4f"),
                    "Latitude (°)": st.column_config.NumberColumn("Latitude (°)", format="%.8f"),
                    "Longitude (°)": st.column_config.NumberColumn("Longitude (°)", format="%.8f"),
                    "Ell. Height (m)": st.column_config.NumberColumn("Ell. Height (m)", format="%.4f"),
                    "σX (mm)": st.column_config.NumberColumn("σX (mm)", format="%.3f"),
                    "σY (mm)": st.column_config.NumberColumn("σY (mm)", format="%.3f"),
                    "σZ (mm)": st.column_config.NumberColumn("σZ (mm)", format="%.3f"),
                    "95% CI 3D (mm)": st.column_config.NumberColumn("95% CI 3D (mm)", format="%.3f"),
                },
            )

        with col_3d_tbl2:
            st.subheader("📏 Adjusted Baselines & Residuals")
            st.dataframe(
                res3d["residuals"],
                use_container_width=True,
                hide_index=True,
                column_config={
                    "dX (m)": st.column_config.NumberColumn("dX (m)", format="%.4f"),
                    "dY (m)": st.column_config.NumberColumn("dY (m)", format="%.4f"),
                    "dZ (m)": st.column_config.NumberColumn("dZ (m)", format="%.4f"),
                    "Length (m)": st.column_config.NumberColumn("Length (m)", format="%.3f"),
                    "V_dX (m)": st.column_config.NumberColumn("V_dX (m)", format="%.5f"),
                    "V_dY (m)": st.column_config.NumberColumn("V_dY (m)", format="%.5f"),
                    "V_dZ (m)": st.column_config.NumberColumn("V_dZ (m)", format="%.5f"),
                },
            )

        # --- Interactive Station & Baseline Network Plot ---
        st.markdown("---")
        st.subheader("🗺️ 3D GNSS Network Station & Baseline Plot")
        try:
            import plotly.graph_objects as go

            stn_df_plot = res3d["stations"].copy()
            res_df_plot = res3d["residuals"].copy()

            if "Latitude (°)" not in stn_df_plot.columns:
                lats, lons, hs = [], [], []
                for _, r in stn_df_plot.iterrows():
                    lat_d, lon_d, h_m = dt.cartesian_to_geo(float(r["X (m)"]), float(r["Y (m)"]), float(r["Z (m)"]), "WGS84")
                    lats.append(lat_d)
                    lons.append(lon_d)
                    hs.append(h_m)
                stn_df_plot["Latitude (°)"] = lats
                stn_df_plot["Longitude (°)"] = lons
                stn_df_plot["Ell. Height (m)"] = hs

            plot_view = st.radio(
                "Select Network Plot View:",
                ["🌐 2D Planimetric Network (Lon / Lat)", "🧊 3D Spatial Network (Lon / Lat / Height)"],
                horizontal=True,
                key="3d_plot_view_mode",
            )

            coord_lookup = {
                row["Station"]: (row["Longitude (°)"], row["Latitude (°)"], row["Ell. Height (m)"], row["Status"])
                for _, row in stn_df_plot.iterrows()
            }

            fig_3d = go.Figure()

            if "2D" in plot_view:
                for _, bl in res_df_plot.iterrows():
                    f_stn, t_stn = bl["From"], bl["To"]
                    if f_stn in coord_lookup and t_stn in coord_lookup:
                        x0, y0 = coord_lookup[f_stn][0], coord_lookup[f_stn][1]
                        x1, y1 = coord_lookup[t_stn][0], coord_lookup[t_stn][1]
                        v_mag_mm = math.sqrt(bl["V_dX (m)"] ** 2 + bl["V_dY (m)"] ** 2 + bl["V_dZ (m)"] ** 2) * 1000.0
                        fig_3d.add_trace(go.Scatter(
                            x=[x0, x1],
                            y=[y0, y1],
                            mode="lines",
                            line=dict(color="#546E7A", width=2),
                            hoverinfo="text",
                            text=f"Baseline: {f_stn} → {t_stn}<br>Length: {bl['Length (m)']:.3f} m<br>|V|: {v_mag_mm:.2f} mm",
                            showlegend=False,
                        ))

                fixed_sub = stn_df_plot[stn_df_plot["Status"] == "Fixed Constraint"]
                if not fixed_sub.empty:
                    fig_3d.add_trace(go.Scatter(
                        x=fixed_sub["Longitude (°)"],
                        y=fixed_sub["Latitude (°)"],
                        mode="markers+text",
                        name="Fixed Station",
                        text=fixed_sub["Station"],
                        textposition="top center",
                        marker=dict(symbol="triangle-up", size=15, color="#D32F2F", line=dict(width=1.5, color="black")),
                        hovertemplate="<b>%{text} (Fixed)</b><br>Lon: %{x:.6f}°<br>Lat: %{y:.6f}°<extra></extra>",
                    ))

                adj_sub = stn_df_plot[stn_df_plot["Status"] != "Fixed Constraint"]
                if not adj_sub.empty:
                    fig_3d.add_trace(go.Scatter(
                        x=adj_sub["Longitude (°)"],
                        y=adj_sub["Latitude (°)"],
                        mode="markers+text",
                        name="Adjusted Station",
                        text=adj_sub["Station"],
                        textposition="top center",
                        marker=dict(symbol="circle", size=12, color="#1E88E5", line=dict(width=1.5, color="white")),
                        hovertemplate="<b>%{text} (Adjusted)</b><br>Lon: %{x:.6f}°<br>Lat: %{y:.6f}°<extra></extra>",
                    ))

                fig_3d.update_layout(
                    title="3D GNSS Network Geometry (Planimetric View)",
                    xaxis_title="Longitude (°)",
                    yaxis_title="Latitude (°)",
                    height=500,
                    template="plotly_white",
                    legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                )
            else:
                for _, bl in res_df_plot.iterrows():
                    f_stn, t_stn = bl["From"], bl["To"]
                    if f_stn in coord_lookup and t_stn in coord_lookup:
                        x0, y0, z0 = coord_lookup[f_stn][0], coord_lookup[f_stn][1], coord_lookup[f_stn][2]
                        x1, y1, z1 = coord_lookup[t_stn][0], coord_lookup[t_stn][1], coord_lookup[t_stn][2]
                        fig_3d.add_trace(go.Scatter3d(
                            x=[x0, x1], y=[y0, y1], z=[z0, z1],
                            mode="lines",
                            line=dict(color="#546E7A", width=4),
                            showlegend=False,
                        ))

                fixed_sub = stn_df_plot[stn_df_plot["Status"] == "Fixed Constraint"]
                if not fixed_sub.empty:
                    fig_3d.add_trace(go.Scatter3d(
                        x=fixed_sub["Longitude (°)"], y=fixed_sub["Latitude (°)"], z=fixed_sub["Ell. Height (m)"],
                        mode="markers+text",
                        name="Fixed Station",
                        text=fixed_sub["Station"],
                        marker=dict(symbol="diamond", size=8, color="#D32F2F"),
                    ))

                adj_sub = stn_df_plot[stn_df_plot["Status"] != "Fixed Constraint"]
                if not adj_sub.empty:
                    fig_3d.add_trace(go.Scatter3d(
                        x=adj_sub["Longitude (°)"], y=adj_sub["Latitude (°)"], z=adj_sub["Ell. Height (m)"],
                        mode="markers+text",
                        name="Adjusted Station",
                        text=adj_sub["Station"],
                        marker=dict(symbol="circle", size=7, color="#1E88E5"),
                    ))

                fig_3d.update_layout(
                    title="3D GNSS Spatial Network Geometry",
                    scene=dict(
                        xaxis_title="Longitude (°)",
                        yaxis_title="Latitude (°)",
                        zaxis_title="Ellipsoidal Height (m)",
                    ),
                    height=550,
                    template="plotly_white",
                )

            st.plotly_chart(fig_3d, use_container_width=True)

        except Exception as plot_err:
            st.warning(f"Could not render interactive network plot: {plot_err}")

        # --- Official PDF Report (Styled identically to 1D Network Adjustment) ---
        st.markdown("---")
        from reportlab.lib.pagesizes import letter
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors

        def generate_3d_pdf_report(res_data, project_meta):
            pdf_buffer = io.BytesIO()
            doc = SimpleDocTemplate(
                pdf_buffer,
                pagesize=letter,
                rightMargin=36,
                leftMargin=36,
                topMargin=36,
                bottomMargin=36,
            )
            story = []
            styles = getSampleStyleSheet()

            title_style = ParagraphStyle(
                "ReportTitle3D",
                parent=styles["Heading1"],
                fontSize=18,
                textColor=colors.HexColor("#1E88E5"),
                alignment=1,
                spaceAfter=4,
            )
            subtitle_style = ParagraphStyle(
                "ReportSubtitle3D",
                parent=styles["Normal"],
                fontSize=9,
                textColor=colors.HexColor("#555555"),
                alignment=1,
                spaceAfter=12,
            )
            stat_label_style = ParagraphStyle(
                "StatLabel3D",
                parent=styles["Normal"],
                fontSize=9,
                leading=11,
            )
            tbl_header_style = ParagraphStyle(
                "TblHeader3D",
                parent=styles["Normal"],
                fontSize=7.5,
                leading=9.5,
                textColor=colors.whitesmoke,
                alignment=1,
                fontName="Helvetica-Bold",
            )
            tbl_cell_style = ParagraphStyle(
                "TblCell3D",
                parent=styles["Normal"],
                fontSize=7.5,
                leading=9.5,
                alignment=1,
            )

            story.append(Paragraph("GEOADJUST — 3D GNSS Network Adjustment Report", title_style))
            story.append(Paragraph("Geodetic Network Least Squares Adjustment System (StarNet-Aligned 3D Vector Model)", subtitle_style))
            story.append(Spacer(1, 8))

            meta_data = [
                [
                    Paragraph("<b>Project Name:</b>", stat_label_style),
                    Paragraph(html_escape(str(project_meta.get("name", "-"))), stat_label_style),
                    Paragraph("<b>Date:</b>", stat_label_style),
                    Paragraph(html_escape(str(project_meta.get("date", "-"))), stat_label_style),
                ],
                [
                    Paragraph("<b>Instrument:</b>", stat_label_style),
                    Paragraph(html_escape(str(project_meta.get("instrument", "-"))), stat_label_style),
                    Paragraph("<b>Observer:</b>", stat_label_style),
                    Paragraph(html_escape(str(project_meta.get("observer", "-"))), stat_label_style),
                ],
            ]
            t_meta = Table(meta_data, colWidths=[90, 180, 70, 200])
            t_meta.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8F9FA")),
                ("BOX", (0, 0), (-1, -1), 1, colors.HexColor("#DCDCDC")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("PADDING", (0, 0), (-1, -1), 5),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
            ]))
            story.append(t_meta)
            story.append(Spacer(1, 12))

            story.append(Paragraph("<b>Adjustment Statistical Summary</b>", styles["Heading2"]))
            d_dof = res_data.get("dof", 0)
            c_lo = res_data.get("chi2_lower", 0.0)
            c_hi = res_data.get("chi2_upper", 0.0)
            chi2_bounds_str = f"{c_lo:.3f} / {c_hi:.3f}" if c_lo > 0 else "N/A"
            status = str(res_data.get("chi2_status", "N/A"))
            status_color = "#008000" if status.startswith("Passed") else "#CC0000" if status.startswith("Failed") else "#555555"

            stat_data = [
                [
                    Paragraph("Number of Stations:", stat_label_style),
                    str(res_data.get("num_stations", "-")),
                    Paragraph("Number of Baselines (3D):", stat_label_style),
                    f"{res_data.get('num_obs', '-')} ({res_data.get('num_obs_eqs', '-')} eqs)",
                ],
                [
                    Paragraph("Number of Unknowns:", stat_label_style),
                    str(res_data.get("num_unknowns", "-")),
                    Paragraph("Redundant Observations (DOF):", stat_label_style),
                    str(d_dof),
                ],
                [
                    Paragraph("Error Factor (sigma<sub>0</sub>):", stat_label_style),
                    f"{res_data['sigma0']:.4f}",
                    Paragraph("A Posteriori Variance (sigma<sub>0</sub><super>2</super>):", stat_label_style),
                    f"{res_data['sigma0_sq']:.6f}",
                ],
                [
                    Paragraph("Sum Sq of StdRes (v<super>T</super>Pv):", stat_label_style),
                    f"{res_data['vTpv']:.4f}",
                    Paragraph("Chi-Square Test (5%):", stat_label_style),
                    Paragraph(f'<font color="{status_color}"><b>{html_escape(status)}</b></font>', stat_label_style),
                ],
                [
                    Paragraph("Lower/Upper Bounds:", stat_label_style),
                    chi2_bounds_str,
                    Paragraph("Datum / Ellipsoid:", stat_label_style),
                    html_escape(ellipsoid_3d_name),
                ],
            ]
            t_stat = Table(stat_data, colWidths=[145, 125, 145, 125])
            t_stat.setStyle(TableStyle([
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#DCDCDC")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FAFAFA")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("PADDING", (0, 0), (-1, -1), 5),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
            ]))
            story.append(t_stat)
            story.append(Spacer(1, 12))

            # Table 2: Adjusted Coordinates & Error Propagation (ECEF + Geodetic)
            story.append(Paragraph("<b>Adjusted Coordinates and Error Propagation</b>", styles["Heading2"]))
            stn_df = res_data["stations"]
            stn_cols = ["Station", "X (m)", "Y (m)", "Z (m)", "Lat (°)", "Lon (°)", "Ell. H (m)", "σX/Y/Z (mm)", "Status"]
            stn_headers = [Paragraph(c, tbl_header_style) for c in stn_cols]
            stn_rows = []
            for _, row in stn_df.iterrows():
                sig_str = f"{float(row['σX (mm)']):.2f}/{float(row['σY (mm)']):.2f}/{float(row['σZ (mm)']):.2f}"
                stn_rows.append([
                    Paragraph(html_escape(str(row["Station"])), tbl_cell_style),
                    Paragraph(f"{float(row['X (m)']):.4f}", tbl_cell_style),
                    Paragraph(f"{float(row['Y (m)']):.4f}", tbl_cell_style),
                    Paragraph(f"{float(row['Z (m)']):.4f}", tbl_cell_style),
                    Paragraph(f"{float(row.get('Latitude (°)', 0.0)):.6f}", tbl_cell_style),
                    Paragraph(f"{float(row.get('Longitude (°)', 0.0)):.6f}", tbl_cell_style),
                    Paragraph(f"{float(row.get('Ell. Height (m)', 0.0)):.4f}", tbl_cell_style),
                    Paragraph(sig_str, tbl_cell_style),
                    Paragraph(html_escape(str(row["Status"])), tbl_cell_style),
                ])

            t_stn = Table([stn_headers] + stn_rows, colWidths=[44, 66, 66, 66, 54, 56, 50, 74, 64], repeatRows=1)
            t_stn.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E88E5")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("RIGHTPADDING", (0, 0), (-1, -1), 2),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#DCDCDC")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9F9F9")]),
            ]))
            story.append(t_stn)
            story.append(Spacer(1, 12))

            # Table 3: Adjusted Baselines and Residuals
            story.append(Paragraph("<b>Adjusted Baselines and Residuals (Meters)</b>", styles["Heading2"]))
            res_df = res_data["residuals"]
            res_cols = ["From", "To", "dX (m)", "dY (m)", "dZ (m)", "Length (m)", "V_dX (m)", "V_dY (m)", "V_dZ (m)"]
            res_headers = [Paragraph(c, tbl_header_style) for c in res_cols]
            res_rows = []
            for _, row in res_df.iterrows():
                res_rows.append([
                    Paragraph(html_escape(str(row["From"])), tbl_cell_style),
                    Paragraph(html_escape(str(row["To"])), tbl_cell_style),
                    Paragraph(f"{float(row['dX (m)']):.4f}", tbl_cell_style),
                    Paragraph(f"{float(row['dY (m)']):.4f}", tbl_cell_style),
                    Paragraph(f"{float(row['dZ (m)']):.4f}", tbl_cell_style),
                    Paragraph(f"{float(row['Length (m)']):.3f}", tbl_cell_style),
                    Paragraph(f"{float(row['V_dX (m)']):.5f}", tbl_cell_style),
                    Paragraph(f"{float(row['V_dY (m)']):.5f}", tbl_cell_style),
                    Paragraph(f"{float(row['V_dZ (m)']):.5f}", tbl_cell_style),
                ])

            t_res = Table([res_headers] + res_rows, colWidths=[48, 48, 68, 68, 68, 62, 59, 59, 60], repeatRows=1)
            t_res.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E88E5")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#DCDCDC")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9F9F9")]),
            ]))
            story.append(t_res)

            def add_header_footer_3d(canvas, document):
                canvas.saveState()
                canvas.setFont("Helvetica", 8)
                canvas.setFillColor(colors.HexColor("#777777"))
                canvas.drawString(36, 20, "GEOADJUST Geodetic Network Adjustment Toolkit — 3D GNSS Report")
                canvas.drawRightString(576, 20, f"Page {document.page}")
                canvas.restoreState()

            doc.build(story, onFirstPage=add_header_footer_3d, onLaterPages=add_header_footer_3d)
            return pdf_buffer.getvalue()

        pdf_bytes_3d = generate_3d_pdf_report(res3d, st.session_state["proj_meta_3d"])
        out_filename_3d = st.session_state.get("custom_filename_3d", "3D_GNSS_Adjustment_Report")

        dl_3d_col1, dl_3d_col2 = st.columns(2)
        with dl_3d_col1:
            st.download_button(
                label="📄 Download Official 3D PDF Report with Header",
                data=pdf_bytes_3d,
                file_name=f"{out_filename_3d}.pdf",
                mime="application/pdf",
                use_container_width=True,
                key="dl_3d_pdf_btn",
            )
        with dl_3d_col2:
            excel_buffer_3d = io.BytesIO()
            with pd.ExcelWriter(excel_buffer_3d, engine="openpyxl") as writer:
                res3d["stations"].to_excel(writer, sheet_name="Adjusted Coordinates", index=False)
                res3d["residuals"].to_excel(writer, sheet_name="Residuals", index=False)

            st.download_button(
                label="📥 Download 3D Excel Output (.xlsx)",
                data=excel_buffer_3d.getvalue(),
                file_name=f"{out_filename_3d}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
                key="dl_3d_xlsx_btn",
            )
  
# =========================================================
# TAB 4: REAL-TIME TRACKING
# =========================================================
with tab3:
    st.header("📍 Real-Time Tracking & Room Collaboration")
    current_room = auth["room_id"]
    user_id = auth["username"]
    if "tracking_role" not in st.session_state:
        st.session_state["tracking_role"] = "Field Surveyor"
    selected_role = st.selectbox("🎯 Tracking Role", ["Field Surveyor", "🏢 Control Center (Office)"], key="tracking_role")
    if "show_leave_confirm" not in st.session_state:
        st.session_state["show_leave_confirm"] = False
    if "map_center" not in st.session_state:
        st.session_state["map_center"] = None
    if "map_zoom" not in st.session_state:
        st.session_state["map_zoom"] = 16
    if "_map_base_room" not in st.session_state:
        st.session_state["_map_base_room"] = None
    if current_room in GLOBAL_ROOMS_REGISTRY and is_room_stale(GLOBAL_ROOMS_REGISTRY[current_room]):
        purge_room(GLOBAL_ROOMS_REGISTRY, current_room)
    if current_room not in GLOBAL_ROOMS_REGISTRY:
        GLOBAL_ROOMS_REGISTRY[current_room] = {"password": auth["password"], "members": {}, "locations": {}, "unified_log": [], "tracks": {}}
    room_data = GLOBAL_ROOMS_REGISTRY[current_room]
    if room_data["password"] != auth["password"]:
        st.error("Tracking room password mismatch. Please log out and rejoin.")
        st.stop()
    if user_id not in room_data["members"]:
        color_idx = len(room_data["members"]) % len(COLOR_PALETTE)
        room_data["members"][user_id] = {"role": selected_role, "color": COLOR_PALETTE[color_idx], "time_in": now_local(), "time_out": None, "last_heartbeat": now_local()}
        log_event(room_data, current_room, user_id, "JOIN")
    else:
        member = room_data["members"][user_id]
        if member.get("time_out") is not None:
            member["time_out"] = None
            log_event(room_data, current_room, user_id, "REJOIN")
        member["role"] = selected_role
    current_room = auth["room_id"]
    user_id = auth["username"]
    is_admin = "Control Center" in st.session_state.get("tracking_role", "Field Surveyor")
    room_data = GLOBAL_ROOMS_REGISTRY.get(current_room)

    if not room_data or user_id not in room_data.get("members", {}):
        st.error("Room session expired or room closed. Please rejoin.")
        auth["logged_in"] = False
        st.rerun()

    refresh_count = st_autorefresh(interval=10000, key="tracking_autorefresh")

    loc = get_geolocation(component_key=f"geo_{refresh_count}")
    net_online = streamlit_js_eval(js_expressions="navigator.onLine", key=f"net_online_{refresh_count}")
    net_type = streamlit_js_eval(js_expressions="navigator.connection ? navigator.connection.effectiveType : 'unknown'", key=f"net_type_{refresh_count}")

    now_ts = now_local()
    current_time_str = fmt_time(now_ts)
    current_date_str = now_ts.strftime("%Y-%m-%d")

    room_data["members"][user_id]["last_heartbeat"] = now_ts

    if not st.session_state.get("_wakelock_requested"):
        components.html(build_wakelock_html(), height=0)
        st.session_state["_wakelock_requested"] = True

    current_gps_quality = "🔴 No Fix"
    if loc and "coords" in loc:
        coords = loc["coords"]
        lat = coords.get("latitude")
        lon = coords.get("longitude")
        alt = coords.get("altitude") if coords.get("altitude") is not None else 0.0
        acc = coords.get("accuracy") if coords.get("accuracy") is not None else 0.0
        current_gps_quality = gps_quality_label(acc)

        user_color = room_data["members"][user_id]["color"]

        tracks = room_data.setdefault("tracks", {})
        track = tracks.setdefault(user_id, [])
        track.append({"lat": lat, "lon": lon, "alt": alt, "ts": now_ts})
        if len(track) > MAX_TRACK_POINTS:
            del track[: len(track) - MAX_TRACK_POINTS]

        room_data["locations"][user_id] = {
            "user_id": user_id,
            "latitude": lat,
            "longitude": lon,
            "altitude_m": alt,
            "accuracy_m": acc,
            "updated_at": current_time_str,
            "last_seen": now_ts,
            "color": user_color,
        }

        log_event(
            room_data, current_room, user_id, "GPS_UPDATE",
            extra={"Latitude": lat, "Longitude": lon, "Altitude_m": round(alt, 2), "Accuracy_m": round(acc, 2)},
        )
    else:
        st.sidebar.warning("⏳ Awaiting Browser GPS Permissions / Signal...")

    head_col1, head_col2 = st.columns([3, 1])
    with head_col1:
        st.subheader(f"📍 Room: `{current_room}`")
        st.caption(f"Logged in as **{user_id}** ({'Control Center Admin' if is_admin else 'Field Surveyor'})")
    with head_col2:
        if st.button("🚪 Leave Room", use_container_width=True):
            st.session_state["show_leave_confirm"] = True
            st.rerun()

    if st.session_state["show_leave_confirm"]:
        st.warning("⚠️ **Before you leave** — please download your logs if needed.")
        dl_col, confirm_col, cancel_col = st.columns(3)
        with dl_col:
            if room_data["unified_log"]:
                st.download_button(
                    "📥 Download Log (.xlsx)",
                    data=build_full_log_workbook(room_data),
                    file_name=f"Log_{current_room}_{today_str()}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )
        with confirm_col:
            if st.button("✅ Confirm Leave", type="primary", use_container_width=True):
                room_data["members"][user_id]["time_out"] = now_local()
                room_data["locations"].pop(user_id, None)
                log_event(room_data, current_room, user_id, "LEAVE")

                if all(m.get("time_out") is not None for m in room_data["members"].values()):
                    purge_room(GLOBAL_ROOMS_REGISTRY, current_room)

                auth["logged_in"] = False
                st.session_state["show_leave_confirm"] = False
                st.rerun()
        with cancel_col:
            if st.button("❌ Cancel", use_container_width=True):
                st.session_state["show_leave_confirm"] = False
                st.rerun()
        st.stop()

    col_map, col_chat = st.columns([2, 1])

    with col_map:
        st.subheader("🗺️ Live OpenStreetMap")
        show_path = st.checkbox("🛣️ Show movement path", value=True, key="show_path")

        active_locs = {
            uid: loc for uid, loc in room_data["locations"].items()
            if room_data["members"].get(uid, {}).get("time_out") is None
        }

        if active_locs:
            if st.session_state["map_center"] is None:
                first_loc = next(iter(active_locs.values()))
                st.session_state["map_center"] = [first_loc["latitude"], first_loc["longitude"]]

            users_payload = []
            for uid, u in active_locs.items():
                online = (now_ts - u["last_seen"]) <= timedelta(seconds=ONLINE_THRESHOLD_SEC)
                icon_color = u["color"] if online else "grey"
                icon_url, _ = marker_icon_urls(icon_color)
                popup_html = f"<b>User:</b> {html_escape(str(u['user_id']))}<br><b>Lat:</b> {u['latitude']:.5f}<br><b>Lon:</b> {u['longitude']:.5f}"
                path_points = []
                if show_path:
                    track = room_data.get("tracks", {}).get(uid, [])
                    path_points = [[p["lat"], p["lon"]] for p in track]

                users_payload.append({
                    "id": uid, "lat": u["latitude"], "lon": u["longitude"],
                    "icon_url": icon_url, "popup": popup_html, "tooltip": f"📍 {u['user_id']}",
                    "path": path_points, "path_color": u["color"]
                })

            if st.session_state.get("_map_base_room") != current_room:
                st.session_state["_map_base_html"] = build_base_map_html(
                    st.session_state["map_center"], st.session_state["map_zoom"], current_room
                )
                st.session_state["_map_base_room"] = current_room

            components.html(st.session_state["_map_base_html"], height=450)
            components.html(build_updater_html(current_room, users_payload), height=0)

            st.markdown("**Active Team Members**")
            st.dataframe(build_members_table(room_data), use_container_width=True, hide_index=True)

            st.markdown("---")
            st.subheader("🎬 Path Playback & KML Export Settings")

            all_tracked_users = list(room_data.get("tracks", {}).keys())
            playback_options = ["🌐 All Users (Combined)"] + all_tracked_users

            selected_playback_target = st.selectbox(
                "🎯 Choose User Path to View / Playback / Export:",
                options=playback_options,
                index=0,
                key="pb_target_select"
            )

            components.html(build_multi_playback_map_html(room_data, selected_playback_target), height=390)

            kml_export_data = generate_kml_export(room_data, selected_playback_target)
            target_filename = selected_playback_target.replace(" ", "_").replace("🌐_", "")

            st.download_button(
                label=f"🌐 Download KML Path for '{selected_playback_target}'",
                data=kml_export_data,
                file_name=f"Path_{current_room}_{target_filename}_{today_str()}.kml",
                mime="application/vnd.google-earth.kml+xml",
                use_container_width=True,
                key="dl_flexible_kml",
            )

        else:
            st.info("No active team members sharing GPS coordinates in this room.")

    with col_chat:
        st.subheader("💬 Room Chat")
        with st.form("send_chat_form", clear_on_submit=True):
            chat_msg = st.text_input("Message:")
            btn_send = st.form_submit_button("Send", use_container_width=True)

            if btn_send and chat_msg.strip():
                log_event(room_data, current_room, user_id, "CHAT_MESSAGE", extra={"Chat_Message": chat_msg.strip()})
                st.rerun()

        chat_events = [log for log in room_data["unified_log"] if log["Event_Type"] == "CHAT_MESSAGE"]
        if chat_events:
            chat_container = st.container(height=300)
            with chat_container:
                for msg in reversed(chat_events):
                    time_only = msg["Timestamp"].split(" ")[1]
                    st.markdown(f"**{msg['User_ID']}** ({time_only}): {msg['Chat_Message']}")

    st.markdown("---")
    st.subheader("📜 Logging Data — Overall")
    df_overall = build_log_dataframe(room_data)
    if not df_overall.empty:
        st.dataframe(df_overall.head(20), use_container_width=True, hide_index=True, height=280)

    st.download_button(
        label="📥 Download Full Log (.xlsx)",
        data=build_full_log_workbook(room_data),
        file_name=f"Log_{current_room}_{today_str()}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )


# =========================================================
# TAB 5: DATUM TRANSFORMATION & MAP PROJECTION 
# =========================================================
with tab4:
    st.header("🧭 Geodetic Datum Transformation & Map Projection")

    mode = st.radio(
        "Select Operation Mode:",
        [
            "3-Dimensional Transformation",
            "Map Projection",
            "Geodetic Tools (Conversion)",
        ],
        horizontal=True,
        key="gdts_mode",
    )

    st.markdown("---")

    # -----------------------------------------------------
    # MODE 1: 3-Dimensional Datum Transformation
    # -----------------------------------------------------
    if mode == "3-Dimensional Transformation":
        st.subheader("📐 3D Datum Transformation")
        
        region = st.selectbox("Select Region / Zone:", ["Peninsular Malaysia", "Sabah and Sarawak"], key="trans_region")

        if region == "Peninsular Malaysia":
            modules = [
                "1. GDM2000 to PMSGN94", 
                "2. PMSGN94 to GDM2000",
            ]
        else:
            modules = [
                "1. GDM2000 to EMSGN97", 
                "2. EMSGN97 to GDM2000",
                "3. GDM2000 to BT68 for Sabah", 
                "4. BT68 to GDM2000 for Sabah",
                "5. EMSGN97 to BT68 for Sabah", 
                "6. BT68 to EMSGN97 for Sabah",
                "7. GDM2000 to BT68 for Sarawak", 
                "8. BT68 to GDM2000 for Sarawak",
                "9. EMSGN97 to BT68 for Sarawak", 
                "10. BT68 to EMSGN97 for Sarawak",
            ]

        selected_module = st.selectbox("Transformation Module:", modules, key="trans_module_sel")
        module_key = selected_module.split(". ", 1)[1]
        from_name, to_name = [x.strip() for x in module_key.split(" to ")]

        proc_type_3d = st.radio("Processing Type:", ["Single Point", "Batch File Processing"], horizontal=True, key="proc_type_3d")

        if proc_type_3d == "Single Point":
            coord_fmt_3d = st.radio("Coordinate Input Format:", ["Deg / Min / Sec (DMS)", "Decimal Degrees (DD)"], horizontal=True, key="coord_fmt_3d")
            
            col_in1, col_in2, col_in3 = st.columns(3)
            
            if coord_fmt_3d == "Deg / Min / Sec (DMS)":
                with col_in1:
                    st.markdown("**Latitude**")
                    d_lat = st.number_input("Deg", value=1, key="trans_d_lat")
                    m_lat = st.number_input("Min", value=29, key="trans_m_lat")
                    s_lat = st.number_input("Sec", value=0.0, format="%.4f", key="trans_s_lat")
                with col_in2:
                    st.markdown("**Longitude**")
                    d_lon = st.number_input("Deg", value=103, key="trans_d_lon")
                    m_lon = st.number_input("Min", value=45, key="trans_m_lon")
                    s_lon = st.number_input("Sec", value=0.0, format="%.4f", key="trans_s_lon")
            else:
                with col_in1:
                    lat_dd_in = st.number_input("Latitude (Decimal Degrees)", value=1.4833333, format="%.5f", key="trans_dd_lat")
                with col_in2:
                    lon_dd_in = st.number_input("Longitude (Decimal Degrees)", value=103.7500000, format="%.5f", key="trans_dd_lon")

            with col_in3:
                h_in = st.number_input("Ellipsoidal Height (m)", value=10.000, format="%.3f", key="trans_h_in")
                stn_name = st.text_input("Station Name", value="STN01", key="trans_stn_name")

            if st.button("⚡ Transform Coordinates", type="primary", use_container_width=True, key="btn_transform"):
                if coord_fmt_3d == "Deg / Min / Sec (DMS)":
                    lat_in = dt.dms_to_deg(d_lat, m_lat, s_lat)
                    lon_in = dt.dms_to_deg(d_lon, m_lon, s_lon)
                    from_lat_str = f"{d_lat}° {m_lat}' {s_lat:.5f}\""
                    from_lon_str = f"{d_lon}° {m_lon}' {s_lon:.5f}\""
                else:
                    lat_in = lat_dd_in
                    lon_in = lon_dd_in
                    from_lat_str = f"{lat_in:.8f}°"
                    from_lon_str = f"{lon_in:.8f}°"

                lat_out, lon_out, h_out = dt.bursa_wolf_transform(lat_in, lon_in, h_in, module_key)
                
                if coord_fmt_3d == "Deg / Min / Sec (DMS)":
                    out_d_lat, out_m_lat, out_s_lat = dt.deg_to_dms(lat_out)
                    out_d_lon, out_m_lon, out_s_lon = dt.deg_to_dms(lon_out)
                    to_lat_str = f"{out_d_lat}° {out_m_lat}' {out_s_lat:.5f}\""
                    to_lon_str = f"{out_d_lon}° {out_m_lon}' {out_s_lon:.5f}\""
                else:
                    to_lat_str = f"{lat_out:.5f}°"
                    to_lon_str = f"{lon_out:.5f}°"

                st.success("Transformation Successful!")
                st.markdown("### 📊 Transformed Output Results")
                
                df_res = pd.DataFrame([{
                    "Station": stn_name,
                    f"{from_name} Latitude": from_lat_str,
                    f"{from_name} Longitude": from_lon_str,
                    f"{from_name} Ell. Height (m)": f"{h_in:.3f}",
                    f"{to_name} Latitude": to_lat_str,
                    f"{to_name} Longitude": to_lon_str,
                    f"{to_name} Ell. Height (m)": f"{h_out:.3f}"
                }])
                st.dataframe(df_res, use_container_width=True, hide_index=True)
                render_single_point_downloads(df_res, filename_prefix=f"3D_Single_{from_name}_to_{to_name}")

        else:
            st.markdown("---")
            st.subheader("📁 Batch 3D Transformation")
            
            c_b1, c_b2 = st.columns(2)
            with c_b1:
                batch_in_unit = st.radio("Input Format:", ["Decimal Degrees (DD)", "DMS String"], key="b3d_in_fmt")
            with c_b2:
                batch_out_unit = st.radio("Output Format:", ["Decimal Degrees (DD)", "DMS String"], key="b3d_out_fmt")

            batch_file_3d = st.file_uploader("Upload Coordinate File (.csv or .xlsx)", type=["csv", "xlsx"], key="b3d_file")

            if batch_file_3d is not None:
                try:
                    df_b3d = pd.read_csv(batch_file_3d) if batch_file_3d.name.endswith(".csv") else pd.read_excel(batch_file_3d)
                    st.dataframe(df_b3d.head(5), use_container_width=True)

                    cols = list(df_b3d.columns)
                    c_lat, c_lon, c_h = st.columns(3)
                    with c_lat:
                        lat_col = st.selectbox("Latitude Column:", cols, index=0, key="b3d_lat_col")
                    with c_lon:
                        lon_col = st.selectbox("Longitude Column:", cols, index=min(1, len(cols) - 1), key="b3d_lon_col")
                    with c_h:
                        h_col = st.selectbox("Height Column (Optional):", ["None"] + cols, index=0, key="b3d_h_col")

                    if st.button("🚀 Run Transformation", type="primary", use_container_width=True, key="btn_b3d_run"):
                        df_out = df_b3d.copy()
                        out_lats, out_lons, out_hs = [], [], []

                        for _, row in df_b3d.iterrows():
                            lat_deg = parse_coordinate_to_deg(row[lat_col])
                            lon_deg = parse_coordinate_to_deg(row[lon_col])
                            h_val = float(row[h_col]) if h_col != "None" and pd.notna(row[h_col]) else 0.0

                            lat_out, lon_out, h_out = dt.bursa_wolf_transform(lat_deg, lon_deg, h_val, module_key)

                            if "DMS" in batch_out_unit:
                                out_lats.append(format_deg_to_dms_str(lat_out))
                                out_lons.append(format_deg_to_dms_str(lon_out))
                            else:
                                out_lats.append(round(lat_out, 5))
                                out_lons.append(round(lon_out, 5))
                            out_hs.append(round(h_out, 3))

                        df_out[f"{to_name} Latitude"] = out_lats
                        df_out[f"{to_name} Longitude"] = out_lons
                        if h_col != "None":
                            df_out[f"{to_name} Ell. Height"] = out_hs

                        st.success("Batch Transformation Complete!")
                        st.dataframe(df_out.head(10), use_container_width=True)

                        excel_buf = io.BytesIO()
                        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                            df_out.to_excel(writer, sheet_name="3D_Transformed", index=False)

                        d_col1, d_col2 = st.columns(2)
                        with d_col1:
                            st.download_button("📥 Download CSV", data=df_out.to_csv(index=False).encode("utf-8"), file_name="3D_Batch_Results.csv", mime="text/csv", use_container_width=True)
                        with d_col2:
                            st.download_button("📥 Download Excel", data=excel_buf.getvalue(), file_name="3D_Batch_Results.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True)

                except Exception as e:
                    st.error(f"Processing error: {e}")

    # -----------------------------------------------------
    # MODE 2: Map Projection
    # -----------------------------------------------------
    elif mode == "Map Projection":
        st.subheader("🗺️ Map Projection System")
        proj_region = st.selectbox("Select Region:", ["Peninsular Malaysia", "Sabah and Sarawak"], key="proj_region")

        if proj_region == "Peninsular Malaysia":
            proj_modules = [
                "1. GDM2000 to RSO Geocentric",
                "2. RSO Geocentric to GDM2000",
                "3. GDM2000 to Cassini Geocentric",
                "4. Cassini Geocentric to GDM2000",
            ]
            state_options = ["Johor", "Kedah & Perlis", "Kelantan", "N.Sembilan & Melaka", "Pahang", "Perak", "Pulau Pinang", "Selangor & Kuala Lumpur", "Terengganu"]
        else:
            proj_modules = [
                "1. GDM2000 to RSO Geocentric",
                "2. RSO Geocentric to GDM2000",
                "3. BT68 to BRSO(Old)", 
                "4. BRSO(Old) to BT68"
            ]
            state_options = ["Sabah", "Sarawak"]

        col_p1, col_p2 = st.columns(2)
        with col_p1:
            sel_p_module = st.selectbox("Transformation Module:", proj_modules, key="proj_module_sel")
        
        module_title = sel_p_module.split(". ", 1)[1]
        from_name, to_name = [x.strip() for x in module_title.split(" to ")]
        
        is_cassini = "Cassini" in module_title
        is_rso = "RSO" in module_title or "BRSO" in module_title

        with col_p2:
            if is_cassini:
                selected_state = st.selectbox("State Selection:", state_options, key="proj_state_sel")
            else:
                st.selectbox("State Selection :", ["Not Applicable"], disabled=True, key="proj_state_disabled")
                selected_state = None

        if is_rso:
            default_rso_preset = "Peninsular Malaysia Geocentric RSO" if proj_region == "Peninsular Malaysia" else "East Malaysia Geocentric RSO"
            if "BRSO" in module_title:
                default_rso_preset = "BRSO Old (East Malaysia)"

            rso_params_dict = dt.RSO_PARAMS[default_rso_preset]
            selected_rso_params = None if (default_rso_preset == "Peninsular Malaysia Geocentric RSO") else rso_params_dict
        else:
            selected_rso_params = None

        proc_type_proj = st.radio("Processing Type:", ["Single Point", "Batch File Processing"], horizontal=True, key="proc_type_proj")

        if proc_type_proj == "Single Point":
            st.markdown("---")
            st.subheader("📍 Single Point Map Projection Transformation")
            stn_name_proj = st.text_input("Station Name", value="STN_PROJ_01", key="stn_name_proj")
            
            is_forward = from_name in ["GDM2000", "BT68"]

            if is_forward:
                coord_fmt_p = st.radio("Latitude/Longitude Format:", ["DMS String", "Decimal Degrees (DD)"], horizontal=True, key="p_coord_fmt")
                col_i1, col_i2 = st.columns(2)
                
                if coord_fmt_p == "DMS String":
                    with col_i1:
                        st.markdown("**Latitude**")
                        p_d_lat = st.number_input("Deg", value=1, key="p_d_lat")
                        p_m_lat = st.number_input("Min", value=29, key="p_m_lat")
                        p_s_lat = st.number_input("Sec", value=0.0, format="%.4f", key="p_s_lat")
                    with col_i2:
                        st.markdown("**Longitude**")
                        p_d_lon = st.number_input("Deg", value=103, key="p_d_lon")
                        p_m_lon = st.number_input("Min", value=45, key="p_m_lon")
                        p_s_lon = st.number_input("Sec", value=0.0, format="%.4f", key="p_s_lon")
                else:
                    with col_i1:
                        p_dd_lat = st.number_input("Latitude (Decimal Degrees)", value=1.4833333, format="%.5f", key="p_dd_lat")
                    with col_i2:
                        p_dd_lon = st.number_input("Longitude (Decimal Degrees)", value=103.7500000, format="%.5f", key="p_dd_lon")
            else:
                col_i1, col_i2 = st.columns(2)
                with col_i1:
                    in_easting = st.number_input("Easting (m)", value=800000.000, format="%.3f", key="p_in_east")
                with col_i2:
                    in_northing = st.number_input("Northing (m)", value=300000.000, format="%.3f", key="p_in_north")

            if st.button("🚀 Calculate Map Projection", type="primary", use_container_width=True, key="btn_calc_proj"):
                if is_forward:
                    lat_val = dt.dms_to_deg(p_d_lat, p_m_lat, p_s_lat) if coord_fmt_p == "DMS String" else p_dd_lat
                    lon_val = dt.dms_to_deg(p_d_lon, p_m_lon, p_s_lon) if coord_fmt_p == "DMS String" else p_dd_lon
                    
                    if is_cassini:
                        E, N = dt.latlon_to_cassini(lat_val, lon_val, selected_state)
                    else:
                        E, N = dt.latlon_to_rso(lat_val, lon_val, custom_params=selected_rso_params)
                    
                    df_res = pd.DataFrame([{
                        "Station": stn_name_proj,
                        f"{from_name} Latitude": f"{lat_val:.5f}°",
                        f"{from_name} Longitude": f"{lon_val:.5f}°",
                        f"{to_name} Easting (m)": f"{E:.3f}",
                        f"{to_name} Northing (m)": f"{N:.3f}"
                    }])
                else:
                    if is_cassini:
                        lat_val, lon_val = dt.cassini_to_latlon(in_easting, in_northing, selected_state)
                    else:
                        lat_val, lon_val = dt.rso_to_latlon(in_easting, in_northing, custom_params=selected_rso_params)
                    
                    df_res = pd.DataFrame([{
                        "Station": stn_name_proj,
                        f"{from_name} Easting (m)": f"{in_easting:.3f}",
                        f"{from_name} Northing (m)": f"{in_northing:.3f}",
                        f"{to_name} Latitude": f"{lat_val:.5f}°",
                        f"{to_name} Longitude": f"{lon_val:.5f}°"
                    }])

                st.success("Projection Transformation Complete!")
                st.dataframe(df_res, use_container_width=True, hide_index=True)
                render_single_point_downloads(df_res, filename_prefix=f"Projection_Single_{from_name}_to_{to_name}")

        else:
            st.markdown("---")
            st.subheader("📁 Batch Map Projection Transformation")
            batch_file_proj = st.file_uploader("Upload Coordinate File (.csv or .xlsx)", type=["csv", "xlsx"], key="bproj_file")

            if batch_file_proj is not None:
                try:
                    df_bproj = pd.read_csv(batch_file_proj) if batch_file_proj.name.endswith(".csv") else pd.read_excel(batch_file_proj)
                    st.dataframe(df_bproj.head(5), use_container_width=True)

                    cols = list(df_bproj.columns)
                    c_c1, c_c2 = st.columns(2)
                    with c_c1:
                        c1_col = st.selectbox("Select Coordinate 1 Column (Lat / Easting):", cols, index=0, key="bproj_c1")
                    with c_c2:
                        c2_col = st.selectbox("Select Coordinate 2 Column (Lon / Northing):", cols, index=min(1, len(cols) - 1), key="bproj_c2")

                    if st.button("🚀 Run Batch Projection", type="primary", use_container_width=True, key="btn_bproj_run"):
                        df_out = df_bproj.copy()
                        res_c1, res_c2 = [], []

                        is_forward = from_name in ["GDM2000", "BT68"]

                        for _, row in df_bproj.iterrows():
                            val1 = parse_coordinate_to_deg(row[c1_col])
                            val2 = parse_coordinate_to_deg(row[c2_col])

                            if is_forward:
                                if is_cassini:
                                    e, n = dt.latlon_to_cassini(val1, val2, selected_state)
                                else:
                                    e, n = dt.latlon_to_rso(val1, val2, custom_params=selected_rso_params)
                                res_c1.append(e)
                                res_c2.append(n)
                            else:
                                if is_cassini:
                                    lat, lon = dt.cassini_to_latlon(val1, val2, selected_state)
                                else:
                                    lat, lon = dt.rso_to_latlon(val1, val2, custom_params=selected_rso_params)
                                res_c1.append(lat)
                                res_c2.append(lon)

                        if is_forward:
                            df_out[f"{to_name} Easting"] = res_c1
                            df_out[f"{to_name} Northing"] = res_c2
                        else:
                            df_out[f"{to_name} Latitude"] = res_c1
                            df_out[f"{to_name} Longitude"] = res_c2

                        st.success("Batch Map Projection Processed successfully!")
                        st.dataframe(df_out.head(10), use_container_width=True)

                        excel_buf = io.BytesIO()
                        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                            df_out.to_excel(writer, sheet_name="Projection_Results", index=False)

                        d_col1, d_col2 = st.columns(2)
                        with d_col1:
                            st.download_button("📥 Download CSV", data=df_out.to_csv(index=False).encode("utf-8"), file_name="Batch_Projection_Results.csv", mime="text/csv", use_container_width=True)
                        with d_col2:
                            st.download_button("📥 Download Excel", data=excel_buf.getvalue(), file_name="Batch_Projection_Results.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True)

                except Exception as e:
                    st.error(f"Processing error: {e}")

    # -----------------------------------------------------
    # MODE 3: Geodetic Tools (Conversion)
    # -----------------------------------------------------
    elif mode == "Geodetic Tools (Conversion)":
        st.subheader("🌐 Geodetic Coordinate Conversion Tools")

        tool_choice = st.radio("Tool Selection:", ["Geographical to Cartesian", "Cartesian to Geographical"], horizontal=True, key="tool_choice")

        ellipsoid_name = st.selectbox("Select Pre-Defined Ellipsoid:", list(dt.ELLIPSOIDS.keys()), key="ell_sel")
        ell_data = dt.ELLIPSOIDS[ellipsoid_name]

        c_a, c_f = st.columns(2)
        c_a.metric("Semi-Major Axis (a)", f"{ell_data['a']:.3f} m")
        c_f.metric("Flattening (1/f)", f"{ell_data['inv_f']:.6f}")

        st.markdown("---")
        proc_type_tools = st.radio("Processing Type:", ["Single Point", "Batch File Processing"], horizontal=True, key="proc_type_tools")

        if proc_type_tools == "Single Point":
            stn_name_tools = st.text_input("Station Name", value="STN_TOOL_01", key="stn_name_tools")
            
            if tool_choice == "Geographical to Cartesian":
                coord_fmt_tools = st.radio("Coordinate Input Format:", ["DMS String", "Decimal Degrees (DD)"], horizontal=True, key="tools_coord_fmt")
                
                col_g1, col_g2, col_g3 = st.columns(3)
                if coord_fmt_tools == "DMS String":
                    with col_g1:
                        st.markdown("**Latitude**")
                        g_d_lat = st.number_input("Deg", value=1, key="g_d_lat")
                        g_m_lat = st.number_input("Min", value=29, key="g_m_lat")
                        g_s_lat = st.number_input("Sec", value=0.0, format="%.4f", key="g_s_lat")
                    with col_g2:
                        st.markdown("**Longitude**")
                        g_d_lon = st.number_input("Deg", value=103, key="g_d_lon")
                        g_m_lon = st.number_input("Min", value=45, key="g_m_lon")
                        g_s_lon = st.number_input("Sec", value=0.0, format="%.4f", key="g_s_lon")
                else:
                    with col_g1:
                        g_dd_lat = st.number_input("Latitude (Decimal Degrees)", value=1.4833333, format="%.5f", key="g_dd_lat")
                    with col_g2:
                        g_dd_lon = st.number_input("Longitude (Decimal Degrees)", value=103.7500000, format="%.5f", key="g_dd_lon")

                with col_g3:
                    g_h = st.number_input("Ellipsoidal Height (m)", value=10.0, format="%.3f", key="g_h")

                if st.button("⚙️ Compute Cartesian (X, Y, Z)", type="primary", use_container_width=True, key="btn_geo_cart"):
                    lat_val = dt.dms_to_deg(g_d_lat, g_m_lat, g_s_lat) if coord_fmt_tools == "DMS String" else g_dd_lat
                    lon_val = dt.dms_to_deg(g_d_lon, g_m_lon, g_s_lon) if coord_fmt_tools == "DMS String" else g_dd_lon
                    
                    X, Y, Z = dt.geo_to_cartesian(lat_val, lon_val, g_h, ellipsoid_name)

                    st.success("Conversion Computed Successfully!")
                    
                    df_res = pd.DataFrame([{
                        "Station": stn_name_tools,
                        "Geographical Latitude": f"{lat_val:.5f}°",
                        "Geographical Longitude": f"{lon_val:.5f}°",
                        "Geographical Ell. Height (m)": f"{g_h:.3f}",
                        "Cartesian X (m)": f"{X:.4f}",
                        "Cartesian Y (m)": f"{Y:.4f}",
                        "Cartesian Z (m)": f"{Z:.4f}"
                    }])
                    st.dataframe(df_res, use_container_width=True, hide_index=True)
                    render_single_point_downloads(df_res, filename_prefix="Conversion_Geo_to_Cartesian")

            else:
                col_c1, col_c2, col_c3 = st.columns(3)
                with col_c1:
                    in_X = st.number_input("X (meters)", value=-1468840.4040, format="%.4f", key="in_x")
                with col_c2:
                    in_Y = st.number_input("Y (meters)", value=6203485.7950, format="%.4f", key="in_y")
                with col_c3:
                    in_Z = st.number_input("Z (meters)", value=200173.7140, format="%.4f", key="in_z")

                if st.button("⚙️ Compute Geographical (Lat, Lon, H)", type="primary", use_container_width=True, key="btn_cart_geo"):
                    lat_deg, lon_deg, height = dt.cartesian_to_geo(in_X, in_Y, in_Z, ellipsoid_name)

                    st.success("Conversion Computed Successfully!")
                    
                    df_res = pd.DataFrame([{
                        "Station": stn_name_tools,
                        "Cartesian X (m)": f"{in_X:.4f}",
                        "Cartesian Y (m)": f"{in_Y:.4f}",
                        "Cartesian Z (m)": f"{in_Z:.4f}",
                        "Geographical Latitude": f"{lat_deg:.5f}°",
                        "Geographical Longitude": f"{lon_deg:.5f}°",
                        "Geographical Ell. Height (m)": f"{height:.4f}"
                    }])
                    st.dataframe(df_res, use_container_width=True, hide_index=True)
                    render_single_point_downloads(df_res, filename_prefix="Conversion_Cartesian_to_Geo")

        else:
            st.markdown("---")
            st.subheader("📁 Batch Geodetic Tools Conversion")
            batch_file_tools = st.file_uploader("Upload Batch File (.csv or .xlsx)", type=["csv", "xlsx"], key="btools_file")

            if batch_file_tools is not None:
                try:
                    df_btools = pd.read_csv(batch_file_tools) if batch_file_tools.name.endswith(".csv") else pd.read_excel(batch_file_tools)
                    st.dataframe(df_btools.head(5), use_container_width=True)

                    cols = list(df_btools.columns)
                    df_out = df_btools.copy()

                    if tool_choice == "Geographical to Cartesian":
                        c_lat, c_lon, c_h = st.columns(3)
                        with c_lat:
                            lat_c = st.selectbox("Latitude Column:", cols, index=0, key="btool_lat")
                        with c_lon:
                            lon_c = st.selectbox("Longitude Column:", cols, index=min(1, len(cols)-1), key="btool_lon")
                        with c_h:
                            h_c = st.selectbox("Height Column:", cols, index=min(2, len(cols)-1), key="btool_h")

                        if st.button("🚀 Process Batch Geo -> Cartesian", type="primary", use_container_width=True, key="btn_btool_geo_run"):
                            X_list, Y_list, Z_list = [], [], []
                            for _, row in df_btools.iterrows():
                                lat_deg = parse_coordinate_to_deg(row[lat_c])
                                lon_deg = parse_coordinate_to_deg(row[lon_c])
                                h_val = float(row[h_c]) if pd.notna(row[h_c]) else 0.0
                                X, Y, Z = dt.geo_to_cartesian(lat_deg, lon_deg, h_val, ellipsoid_name)
                                X_list.append(round(X, 4))
                                Y_list.append(round(Y, 4))
                                Z_list.append(round(Z, 4))

                            df_out["Cartesian X (m)"] = X_list
                            df_out["Cartesian Y (m)"] = Y_list
                            df_out["Cartesian Z (m)"] = Z_list

                            st.success("Batch Conversion Complete!")
                            st.dataframe(df_out.head(10), use_container_width=True)

                    else:
                        c_x, c_y, c_z = st.columns(3)
                        with c_x:
                            x_c = st.selectbox("X Column:", cols, index=0, key="btool_x")
                        with c_y:
                            y_c = st.selectbox("Y Column:", cols, index=min(1, len(cols)-1), key="btool_y")
                        with c_z:
                            z_c = st.selectbox("Z Column:", cols, index=min(2, len(cols)-1), key="btool_z")

                        if st.button("🚀 Process Batch Cartesian -> Geo", type="primary", use_container_width=True, key="btn_btool_cart_run"):
                            lat_list, lon_list, h_list = [], [], []
                            for _, row in df_btools.iterrows():
                                x_val = float(row[x_c])
                                y_val = float(row[y_c])
                                z_val = float(row[z_c])
                                lat_deg, lon_deg, h_val = dt.cartesian_to_geo(x_val, y_val, z_val, ellipsoid_name)
                                lat_list.append(round(lat_deg, 8))
                                lon_list.append(round(lon_deg, 8))
                                h_list.append(round(h_val, 4))

                            df_out["Geographical Latitude"] = lat_list
                            df_out["Geographical Longitude"] = lon_list
                            df_out["Geographical Ell. Height (m)"] = h_list

                            st.success("Batch Conversion Complete!")
                            st.dataframe(df_out.head(10), use_container_width=True)

                    excel_buf = io.BytesIO()
                    with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                        df_out.to_excel(writer, sheet_name="Tools_Converted", index=False)

                    d_col1, d_col2 = st.columns(2)
                    with d_col1:
                        st.download_button("📥 Download CSV", data=df_out.to_csv(index=False).encode("utf-8"), file_name="Batch_Tools_Results.csv", mime="text/csv", use_container_width=True)
                    with d_col2:
                        st.download_button("📥 Download Excel", data=excel_buf.getvalue(), file_name="Batch_Tools_Results.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True)

                except Exception as e:
                    st.error(f"Processing error: {e}")
