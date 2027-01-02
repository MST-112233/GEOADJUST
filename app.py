import io
import os
import json
import math
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from uuid import uuid4
from copy import deepcopy
from html import escape as html_escape
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from gnss_ui import render_gnss, discard_job
from portal_auth import authenticate_room, session_authorized
from input_fields import complete, number_example
from workspace_state import (registries, current as current_workspace, recover, checkpoint, purge_expired, new_workspace,
                             logout, clear_local, clear_controls, forget, clear_module, saved_uploader, saved_editor, saved_choice, DISCLAIMER, now)

from network_1d import adjust_1d_network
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

def format_deg_to_dms_7(deg):
    """Formats decimal degrees to DMS with °, ', \" symbols and 7 decimal places on seconds."""
    if pd.isna(deg) or deg is None:
        return ""
    sign = "-" if float(deg) < 0 else ""
    val = abs(float(deg))
    d = int(val)
    rem = (val - d) * 60.0
    m = int(rem)
    s = (rem - m) * 60.0
    if s >= 59.99999995:
        s = 0.0
        m += 1
    if m >= 60:
        m = 0
        d += 1
    return f"{sign}{d}° {m:02d}' {s:010.7f}\""

def parse_free_float(val_str):
    """Parses a free-form text input to float without limiting decimal places."""
    if val_str is None:
        return None
    s = str(val_str).strip()
    if not s:
        return None
    return float(s)


def render_sample_downloads(title, df_sample, file_base, key_prefix):
    """Renders side-by-side CSV and Excel sample file download buttons."""
    st.markdown(f"**{title}**")
    st.dataframe(df_sample, use_container_width=True, hide_index=True)
    b1, b2 = st.columns(2)
    with b1:
        st.download_button(
            f"⬇️ {file_base}.csv",
            data=df_sample.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"{file_base}.csv",
            mime="text/csv",
            use_container_width=True,
            key=f"dl_sample_{key_prefix}_csv",
        )
    with b2:
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            df_sample.to_excel(writer, index=False, sheet_name="Sample")
        st.download_button(
            f"⬇️ {file_base}.xlsx",
            data=buf.getvalue(),
            file_name=f"{file_base}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
            key=f"dl_sample_{key_prefix}_xlsx",
        )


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



CALCULATION_MODULES = ("1d", "2d", "gnss", "datum")


def clear_own_tracking():
    """Delete only the signed-in user's tracking data, preserving the room."""
    auth_state = st.session_state.get("app_auth", {})
    with REGISTRY_LOCK:
        if current_workspace() is None or not session_authorized(auth_state):
            return
        room = GLOBAL_ROOMS_REGISTRY.get(auth_state.get("room_id"))
        user = auth_state.get("username")
        if room is not None:
            room.get("tracks", {}).pop(user, None)
            room.get("locations", {}).pop(user, None)
            room["unified_log"] = [
                row for row in room.get("unified_log", [])
                if row.get("User_ID") != user
            ]
        forget("tracking_role", "show_path", "pb_target_select",
               "map_center", "map_zoom")
        for key in ("_last_gps_sample", "_gps_fresh_request", "_gps_pending_focus",
                    "_gps_request", "_map_base_room", "_map_base_html",
                    "trk_zoom_user_select", "trk_auto_focus", "show_leave_confirm",
                    "_playback_html", "_playback_target", "_playback_signature"):
            st.session_state.pop(key, None)
        # This key is already persisted by workspace_state.py. Keep GPS paused
        # so a timed fragment refresh cannot immediately recreate deleted data.
        st.session_state["tracking_outputs_hidden"] = True
        checkpoint(module="tracking")


@st.dialog("Clear tracking data")
def confirm_clear_tracking_popup():
    st.warning("Delete your GPS locations, movement history and sent room messages? "
               "Other users' records remain. GPS will pause until restarted.")
    left, right = st.columns(2)
    if left.button("Confirm clear", type="primary", key="_confirm_tracking_delete"):
        clear_own_tracking()
        st.rerun()
    if right.button("Cancel", key="_cancel_tracking_delete"):
        st.rerun()


@st.dialog("Clear all GEOADJUST data")
def confirm_clear_all_popup():
    st.warning("This permanently clears your saved inputs, uploads, adjustments, "
               "results and tracking history in every module, including your sent "
               "room messages. Other users' records and portal login are retained. "
               "Download any reports you need first. GPS will pause until restarted.")
    left, right = st.columns(2)
    if left.button("Clear all data", type="primary", key="_confirm_all_delete"):
        with REGISTRY_LOCK:
            if current_workspace() is not None and session_authorized(st.session_state["app_auth"]):
                for module in CALCULATION_MODULES:
                    clear_module(module, True)
                    st.session_state.pop("_confirm_clear_" + module, None)
                clear_own_tracking()
                checkpoint()
        st.rerun()
    if right.button("Cancel", key="_cancel_all_delete"):
        st.rerun()


@st.dialog("🚪 Confirm Log Out")
def confirm_logout_popup():
    st.warning(
        "⚠️ **Reminder before leaving:** Please make sure you have downloaded any "
        "data, logs, or PDF/CSV/Excel/KML reports you need before logging out."
    )
    c1, c2 = st.columns(2)
    with c1:
        if st.button("✅ Yes, Log Out", type="primary", use_container_width=True, key="dlg_confirm_logout"):
            logout()
            st.rerun()
    with c2:
        if st.button("❌ Cancel", use_container_width=True, key="dlg_cancel_logout"):
            st.rerun()


@st.dialog("🗑️ Clear All 1D Levelling Records")
def confirm_clear_1d_popup():
    st.warning(
        "⚠️ **Reminder:** Clearing all records will remove your entered 1D observations. "
        "Please download your PDF report first if you still need it."
    )
    c1, c2 = st.columns(2)
    with c1:
        if st.button("✅ Yes, Clear Records", type="primary", use_container_width=True, key="dlg_confirm_clear_1d"):
            st.session_state["manual_records"] = []
            st.session_state.pop("results_1d", None)
            forget("lev_records_editor")
            st.rerun()
    with c2:
        if st.button("❌ Cancel", use_container_width=True, key="dlg_cancel_clear_1d"):
            st.rerun()


@st.dialog("🧹 Clear All Transformation Records")
def confirm_clear_datum_popup():
    st.warning(
        "⚠️ **Reminder:** Clearing all records will delete your saved transformation output table. "
        "Please download your CSV/PDF report first if you still need it."
    )
    c1, c2 = st.columns(2)
    with c1:
        if st.button("✅ Yes, Clear All", type="primary", use_container_width=True, key="dlg_confirm_clear_datum"):
            st.session_state["gdts_results"] = []
            st.session_state["gdts_editor_ver"] = st.session_state.get("gdts_editor_ver", 0) + 1
            st.rerun()
    with c2:
        if st.button("❌ Cancel", use_container_width=True, key="dlg_cancel_clear_datum"):
            st.rerun()
  

def lev_weight_settings(key):
    mode = saved_choice(st.selectbox, "Weighting Method", ["auto", "equal", "distance", "setup"], format_func=lambda x: {"auto": "Auto (SD, then distance if complete, otherwise equal)", "equal": "Equal Weighting (Without Distance)", "distance": "Distance-Based Weighting", "setup": "Number of Setups-Based Weighting"}[x], key=key+"_mode")
    test = st.checkbox("Enable Chi-Square Test (5%)", value=False, key=key+"_test")
    specify = st.checkbox("Specify a priori precision for equal/setup weighting", value=False, key=key+"_spec") if mode in ("auto", "equal", "setup") else False
    sd = number_example(st.number_input, "A priori SD per observation/setup (mm)", 2.0, min_value=0.0001, key=key+"_sd") if specify else None
    st.caption("Without a priori precision, equal/setup weighting estimates precision from redundant observations; Chi-Square is not evaluated. Enter actual instrument standard error for distance-based weighting.")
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

# --- Login & two-hour workspace recovery ---
APP_REGISTRY, GLOBAL_ROOMS_REGISTRY, REGISTRY_LOCK = registries()
TIMEZONE = ZoneInfo("Asia/Kuala_Lumpur")
purge_expired()

@st.dialog("BETA VERSION — Research Disclaimer")
def beta_popup():
    st.error("**Beta & Research Disclaimer:** " + DISCLAIMER)
    if st.button("I understand and accept", type="primary", key="_accept_beta"):
        st.session_state["_beta_accepted"] = True
        st.rerun()

if st.session_state.get("app_auth", {}).get("logged_in") and (current_workspace() is None or not session_authorized(st.session_state["app_auth"])):
    clear_local()
    st.warning("This session expired, was revoked, or was opened in another browser. Please log in again.")

if not st.session_state.get("app_auth", {}).get("logged_in"):
    st.markdown("<h1 class='main-title'>🌐 GEOADJUST</h1>", unsafe_allow_html=True)
    st.markdown("<h3 style='color:#c62828;text-align:center'>BETA VERSION</h3>", unsafe_allow_html=True)
    st.markdown("<p class='sub-title'>Geodetic Network Adjustment & Spatial Toolkit</p>", unsafe_allow_html=True)
    st.error("**Beta & Research Disclaimer:** " + DISCLAIMER)
    if not st.session_state.get("_beta_accepted"):
        if not st.session_state.get("_beta_popup_shown"):
            st.session_state["_beta_popup_shown"] = True
            beta_popup()
        elif st.button("Read and acknowledge the research disclaimer", type="primary"):
            beta_popup()
    col_l1, col_l2, col_l3 = st.columns([1, 1.5, 1])
    with col_l2:
        st.subheader("🔐 Portal Login")
        st.caption("Use the same Username, Room ID and Password to recover your project within two hours. Only submitted inputs are saved.")
        with st.form("portal_login_form"):
            input_username = st.text_input("👤 Username", placeholder="e.g. Surveyor01")
            input_room = st.text_input("🏠 Room ID", placeholder="Registered room ID")
            input_pass = st.text_input("🔑 Password", type="password", placeholder="Registered room password")
            submit_portal = st.form_submit_button("🚀 Enter GEOADJUST", use_container_width=True, type="primary",
                                                  disabled=not st.session_state.get("_beta_accepted", False))
            if submit_portal:
                if not input_username.strip() or not input_room.strip() or not input_pass.strip():
                    st.error("Please fill in Username, Room ID, and Password.")
                else:
                    room_key, user_key = input_room.strip(), input_username.strip()
                    credential_revision = authenticate_room(room_key, input_pass)
                    if credential_revision is None:
                        st.error("Access denied. Room ID or password is invalid, unregistered or disabled.")
                        st.stop()
                    with REGISTRY_LOCK:
                        room = APP_REGISTRY.get(room_key)
                        if room is not None and room.get("credential_revision") != credential_revision:
                            # A password change starts a new security boundary.
                            for previous in room["users"].values():
                                discard_job(previous["state"].get("g3_sid"))
                            APP_REGISTRY.pop(room_key, None)
                            GLOBAL_ROOMS_REGISTRY.pop(room_key, None)
                            room = None
                        if room is None:
                            room = APP_REGISTRY[room_key] = {"credential_revision": credential_revision, "users": {}}
                        if user_key not in room["users"]:
                            room["users"][user_key] = new_workspace()
                        slot = room["users"][user_key]
                        from uuid import uuid4
                        slot["token"] = uuid4().hex
                        slot["last_active"] = now()
                        token = slot["token"]
                    clear_local()
                    st.session_state["app_auth"] = {"logged_in": True, "username": user_key,
                                                    "room_id": room_key, "credential_revision": credential_revision, "token": token}
                    st.rerun()
    st.stop()

auth = st.session_state["app_auth"]
recover(current_workspace())
checkpoint()
st.markdown("<h1 class='main-title'>🌐 GEOADJUST</h1>", unsafe_allow_html=True)
st.markdown("<h3 style='color:#c62828;text-align:center'>BETA VERSION</h3>", unsafe_allow_html=True)
st.markdown("<p class='sub-title'>Geodetic Network Adjustment & Spatial Toolkit</p>", unsafe_allow_html=True)
with st.expander("⚠️ Beta & Research Disclaimer"):
    st.error("**Beta & Research Disclaimer:** " + DISCLAIMER)
col_greet1, col_greet2, col_greet3 = st.columns([4, 1.5, 1])
with col_greet1:
    st.markdown(f"Welcome, **{html_escape(auth['username'])}** | Room ID: **{html_escape(auth['room_id'])}**")
    st.caption("Committed data and outputs are retained for two hours after logout or disconnection. Re-enter the same credentials to recover.")
with col_greet2:
    if st.button("🗑️ Clear All Data", key="_clear_all_modules", use_container_width=True):
        confirm_clear_all_popup()
with col_greet3:
    if st.button("🚪 Log Out", use_container_width=True):
        confirm_logout_popup()
       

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
    if event_type == "CHAT_MESSAGE":
        entry["_message_id"] = uuid4().hex
    with REGISTRY_LOCK:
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
    df = pd.DataFrame(log).drop(columns=["_message_id"], errors="ignore")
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


def js_json(value):
    """Serialize data safely for an inline HTML script."""
    return json.dumps(value, ensure_ascii=True).replace("<", chr(92)+"u003c").replace(">", chr(92)+"u003e").replace("&", chr(92)+"u0026")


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
                "tooltip": html_escape(str(uid)),
                "icon_url": icon_url,
                "points": [{"lat": p["lat"], "lon": p["lon"], "time": fmt_time(p["ts"])} for p in track]
            }
            if len(track) > max_steps:
                max_steps = len(track)

    payload_json = js_json(payload)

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
                    .bindTooltip("📍 " + uData.tooltip)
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


def build_base_map_html(center, zoom, map_id):
    # This HTML stays identical throughout the session. Updates are delivered
    # separately, so Leaflet tiles, marker layers and camera are not recreated.
    return f"""
    <div id="geoadjust-map-anchor" data-room="{html_escape(map_id, quote=True)}" style="height:450px;width:100%;">
      <div id="geoadjust-leaflet-map" style="height:100%;width:100%;"></div>
    </div>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css" />
    <script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"></script>
    <script>
      const mapID = {js_json(map_id)};
      const geoMap = L.map('geoadjust-leaflet-map').setView({js_json(center)}, {zoom});
      L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png', {{
          maxZoom: 19, attribution: '&copy; OpenStreetMap contributors'
      }}).addTo(geoMap);
      const markers = Object.create(null), paths = Object.create(null);
      const iconURLs = Object.create(null);
      let firstSelfFocus = false, lastAction = null, lastVersion = -1;
      function makeIcon(url) {{
          return L.icon({{iconUrl:url, shadowUrl:"{MARKER_SHADOW}",
              iconSize:[25,41], iconAnchor:[12,41], popupAnchor:[1,-34], shadowSize:[41,41]}});
      }}
      function updateMarkers(users) {{
          const seen = new Set();
          users.forEach(u => {{
              seen.add(u.id);
              const latlng = [u.lat,u.lon];
              if (markers[u.id]) {{
                  if (!markers[u.id].getLatLng().equals(L.latLng(latlng))) markers[u.id].setLatLng(latlng);
                  if (iconURLs[u.id] !== u.icon_url) {{
                      markers[u.id].setIcon(makeIcon(u.icon_url));
                      iconURLs[u.id] = u.icon_url;
                  }}
                  if (markers[u.id].getPopup().getContent() !== u.popup) markers[u.id].setPopupContent(u.popup);
                  if (markers[u.id].getTooltip().getContent() !== u.tooltip) markers[u.id].setTooltipContent(u.tooltip);
              }} else {{
                  markers[u.id] = L.marker(latlng, {{icon:makeIcon(u.icon_url)}})
                      .addTo(geoMap).bindPopup(u.popup).bindTooltip(u.tooltip);
                  iconURLs[u.id] = u.icon_url;
              }}
              if (u.path && u.path.length > 1) {{
                  if (paths[u.id]) paths[u.id].setLatLngs(u.path);
                  else paths[u.id] = L.polyline(u.path, {{color:u.path_color,weight:3,opacity:.7}}).addTo(geoMap);
              }} else if (paths[u.id]) {{
                  geoMap.removeLayer(paths[u.id]); delete paths[u.id];
              }}
          }});
          Object.keys(markers).forEach(id => {{
              if (!seen.has(id)) {{
                  geoMap.removeLayer(markers[id]); delete markers[id]; delete iconURLs[id];
                  if (paths[id]) {{geoMap.removeLayer(paths[id]); delete paths[id];}}
              }}
          }});
      }}
      window.applyGeoadjustUpdate = function(data) {{
          if (!data || data.room !== mapID || data.version < lastVersion) return false;
          lastVersion = data.version;
          updateMarkers(data.users);
          const action = data.action;
          const self = markers[data.self_id];
          if (action && action.id !== lastAction) {{
              lastAction = action.id;
              if (action.type === 'zoom_all') {{
                  const group = Object.values(markers);
                  if (group.length === 1) geoMap.setView(group[0].getLatLng(),18,{{animate:true}});
                  else if (group.length > 1) geoMap.fitBounds(L.latLngBounds(group.map(m=>m.getLatLng())),{{padding:[40,40],maxZoom:18}});
              }} else if (markers[action.user_id]) {{
                  const target = markers[action.user_id];
                  geoMap.setView(target.getLatLng(),18,{{animate:true}});
                  if (action.user_id === data.self_id) firstSelfFocus = true;
              }}
          }} else if (data.follow && self) {{
              if (!firstSelfFocus) {{
                  geoMap.setView(self.getLatLng(),18,{{animate:false}});
                  firstSelfFocus = true;
              }} else if (geoMap.getCenter().distanceTo(self.getLatLng()) > 0.5) {{
                  geoMap.panTo(self.getLatLng(),{{animate:true,duration:.35}});
              }}
          }}
          return true;
      }};
      // Correct map dimensions when switching from another Streamlit tab.
      const observer = new ResizeObserver(() => geoMap.invalidateSize({{pan:false,debounceMoveend:true}}));
      observer.observe(document.getElementById('geoadjust-map-anchor'));
    </script>
    """


def build_updater_html(map_id, users_payload, user_id, follow, map_action=None):
    data = js_json({"room": map_id, "users": users_payload, "self_id": user_id,
                    "follow": follow, "action": map_action, "version": time.time_ns() // 1000})
    return f"""
    <script>
    (() => {{
        const data = {data};
        let attempts = 0;
        function deliver() {{
            try {{
                for (const frame of window.parent.document.querySelectorAll('iframe')) {{
                    try {{
                        const anchor = frame.contentDocument?.getElementById('geoadjust-map-anchor');
                        if (anchor?.dataset.room === data.room &&
                            typeof frame.contentWindow.applyGeoadjustUpdate === 'function') {{
                            frame.contentWindow.applyGeoadjustUpdate(data);
                            return;
                        }}
                    }} catch (_) {{}}
                }}
            }} catch (_) {{}}
            // Leaflet may still be loading, particularly on a mobile connection.
            if (++attempts < 40) setTimeout(deliver, 250);
        }}
        deliver();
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


def build_transformation_pdf(df_res, title="GEOADJUST — Transformation Report", subtitle=""):
    """Generate a clean GDTS-style PDF report for Datum Transformation / Map Projection results."""
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors

    buf = io.BytesIO()
    page_size = landscape(letter) if len(df_res.columns) > 6 else letter
    doc = SimpleDocTemplate(
        buf, pagesize=page_size,
        rightMargin=32, leftMargin=32, topMargin=32, bottomMargin=36,
        title=title,
    )
    styles = getSampleStyleSheet()
    t_title = ParagraphStyle("T_Proj", parent=styles["Heading1"], fontSize=16, textColor=colors.HexColor("#1E88E5"), alignment=1, spaceAfter=4)
    t_sub = ParagraphStyle("S_Proj", parent=styles["Normal"], fontSize=9.5, textColor=colors.HexColor("#444444"), alignment=1, spaceAfter=12)
    cell_style = ParagraphStyle("C_Proj", parent=styles["Normal"], fontSize=8, alignment=1, leading=10)
    hdr_style = ParagraphStyle("H_Proj", parent=cell_style, textColor=colors.whitesmoke, fontName="Helvetica-Bold")

    story = [Paragraph(html_escape(str(title)), t_title)]
    if subtitle:
        story.append(Paragraph(html_escape(str(subtitle)), t_sub))
    story.append(Spacer(1, 6))

    cols = list(df_res.columns)
    data = [[Paragraph(html_escape(str(c)), hdr_style) for c in cols]]
    for row in df_res.itertuples(index=False, name=None):
        data.append([Paragraph(html_escape("" if pd.isna(v) else str(v)), cell_style) for v in row])

    col_w = [doc.width / max(len(cols), 1)] * max(len(cols), 1)
    tbl = Table(data, colWidths=col_w, repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E88E5")),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#DCDCDC")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9F9F9")]),
    ]))
    story.append(tbl)

    def _footer(canvas, document):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#777777"))
        canvas.drawString(32, 18, "GEOADJUST Geodetic Network Adjustment Toolkit")
        canvas.drawRightString(page_size[0] - 32, 18, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buf.getvalue()


def render_single_point_downloads(df_res, filename_prefix="Transformation_Result", key_prefix="single", report_subtitle=""):
    """Render CSV and PDF download buttons for Datum Transformation / Map Projection results."""
    st.markdown("---")
    st.subheader("📥 Download Output Result")
    d_col1, d_col2 = st.columns(2)
    with d_col1:
        st.download_button(
            label="📄 Download CSV",
            data=df_res.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"{filename_prefix}.csv",
            key="datum_download_csv_" + key_prefix,
            mime="text/csv",
            use_container_width=True,
        )
    with d_col2:
        pdf_bytes = build_transformation_pdf(
            df_res,
            title="GEOADJUST — Transformation Report",
            subtitle=report_subtitle or filename_prefix.replace("_", " "),
        )
        st.download_button(
            label="📑 Download PDF",
            data=pdf_bytes,
            file_name=f"{filename_prefix}.pdf",
            key="datum_download_pdf_" + key_prefix,
            mime="application/pdf",
            use_container_width=True,
        )


def save_datum(key, df, filename):
    history = datum_history(st.session_state.get("gdts_results", []))
    history.append({
        "operation": key,
        "output": df.copy(),
        "filename": filename,
        "time": datetime.now(TIMEZONE).strftime("%Y-%m-%d %H:%M:%S"),
    })
    st.session_state["gdts_results"] = history
    st.session_state["gdts_editor_ver"] = st.session_state.get("gdts_editor_ver", 0) + 1


def datum_history(saved):
    # Migrate the previous version's one-result-per-operation mapping.
    if isinstance(saved, dict):
        return [{"operation": k, "output": df, "filename": name, "time": "Previous run"}
                for k, (df, name) in saved.items()]
    return list(saved)


# Minimal first-party Streamlit component: the browser owns the GPS watch, not
# the Python rerun. No additional repository file or Python package is required.
GPS_COMPONENT_HTML = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<script>
let watch = null, timer = null, running = false, generation = null, wake = null;
let lastFix = 0, lastSent = 0, lastError = null, requestBusy = false;
const options = {enableHighAccuracy:true, maximumAge:0, timeout:15000};
function send(type, data={}) {
    window.parent.postMessage({isStreamlitMessage:true, type, ...data}, "*");
}
async function keepAwake(token) {
    try {
        if (!running || generation !== token || wake || !navigator.wakeLock) return;
        const lock = await navigator.wakeLock.request("screen");
        if (!running || generation !== token) { await lock.release(); return; }
        wake = lock;
        lock.addEventListener("release", () => { if (wake === lock) wake = null; });
    } catch (_) {}
}
function stop() {
    running = false;
    if (wake) { wake.release().catch(()=>{}); wake = null; }
    if (watch !== null && navigator.geolocation) navigator.geolocation.clearWatch(watch);
    if (timer !== null) clearInterval(timer);
    watch = timer = null;
    requestBusy = false;
}
function start(token) {
    stop();
    generation = token;
    running = true;
    keepAwake(token);
    lastFix = lastSent = 0;
    lastError = null;
    if (!navigator.geolocation) {
        send("streamlit:setComponentValue", {value:{request:token,error:"GPS is not supported by this browser."},dataType:"json"});
        return;
    }
    function success(p) {
        if (!running || generation !== token) return;
        lastFix = Date.now();
        if (lastFix-lastSent < 4000) return;
        lastSent = lastFix;
        lastError = null;
        const c = p.coords;
        send("streamlit:setComponentValue", {value:{request:token,timestamp:p.timestamp,
            coords:{latitude:c.latitude,longitude:c.longitude,altitude:c.altitude,accuracy:c.accuracy}},dataType:"json"});
    }
    function failure(e) {
        if (!running || generation !== token) return;
        const msg = e.message || "GPS signal unavailable";
        if (msg === lastError) return;
        lastError = msg;
        send("streamlit:setComponentValue", {value:{request:token,error:msg},dataType:"json"});
    }
    watch = navigator.geolocation.watchPosition(success, failure, options);
    // A stationary receiver may not generate watch events; request a new fix
    // when needed so its online status also remains accurate.
    timer = setInterval(() => {
        if (!running || generation !== token || requestBusy || Date.now()-lastFix < 8000) return;
        requestBusy = true;
        navigator.geolocation.getCurrentPosition(p => {
            if (generation === token) {requestBusy=false; success(p);}
        }, e => {
            if (generation === token) {requestBusy=false; failure(e);}
        }, options);
    }, 8000);
}
window.addEventListener("message", e => {
    if (e.source !== window.parent || e.data?.type !== "streamlit:render") return;
    const a = e.data.args || {};
    if (!a.enabled) { stop(); generation = null; }
    else if (!running || generation !== a.request) start(a.request);
});
document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && running) keepAwake(generation);
});
window.addEventListener("pagehide", stop);
send("streamlit:componentReady", {apiVersion:1});
send("streamlit:setFrameHeight", {height:0});
</script></body></html>"""


@st.cache_resource
def live_gps_component():
    from pathlib import Path
    from tempfile import mkdtemp
    path = Path(mkdtemp(prefix="geoadjust_gps_"))
    (path / "index.html").write_text(GPS_COMPONENT_HTML, encoding="utf-8")
    return components.declare_component("geoadjust_live_gps", path=str(path))


def new_gps_request():
    st.session_state["_gps_request"] = uuid4().hex
    st.session_state["_gps_pending_focus"] = True
    st.session_state["tracking_outputs_hidden"] = False


def valid_gps_sample(loc, request):
    if not isinstance(loc, dict) or loc.get("request") != request:
        return None
    coords = loc.get("coords")
    if not isinstance(coords, dict):
        return None
    try:
        lat, lon = float(coords["latitude"]), float(coords["longitude"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        timestamp = float(loc["timestamp"])
        if not math.isfinite(timestamp) or timestamp <= 0:
            return None
        alt = coords.get("altitude")
        alt = float(alt) if alt is not None and math.isfinite(float(alt)) else None
        acc = coords.get("accuracy")
        acc = float(acc) if acc is not None and math.isfinite(float(acc)) and float(acc) >= 0 else None
        return (timestamp, lat, lon, alt, acc)
    except (TypeError, ValueError, KeyError, OverflowError):
        return None


def notify_room_chat(room_data, user_id):
    # IDs survive log deletions, unlike list indexes or second-resolution time.
    with REGISTRY_LOCK:
        chat = [row for row in room_data.get("unified_log", []) if row["Event_Type"] == "CHAT_MESSAGE"]
        for row in chat:
            row.setdefault("_message_id", uuid4().hex)
        incoming = [row for row in chat if row["User_ID"] != user_id]
        ids = {row["_message_id"] for row in incoming}
        seen = st.session_state.get("_chat_seen_ids")
        fresh = [] if seen is None else [row for row in incoming if row["_message_id"] not in seen]
        st.session_state["_chat_seen_ids"] = ids
        snapshot = deepcopy(chat)
    if fresh:
        latest = fresh[-1]
        message = str(latest["Chat_Message"])
        sender = str(latest["User_ID"])
        prefix = f"{len(fresh)} new room messages. Latest from " if len(fresh) > 1 else "New room message from "
        st.toast(prefix + sender + ": " + message[:140], icon="💬")
    return snapshot


@st.fragment(run_every=10)
def render_tracking():
    if current_workspace() is None or not session_authorized(st.session_state.get("app_auth", {})):
        st.rerun()
    try:
        st.header("📍 Real-Time Tracking & Room Collaboration")
        current_room, user_id = auth["room_id"], auth["username"]
        selected_role = saved_choice(st.selectbox, "🎯 Tracking Role",
            ["Field Surveyor", "🏢 Control Center (Office)"], key="tracking_role")
        is_admin = "Control Center" in selected_role
        with REGISTRY_LOCK:
            room_data = GLOBAL_ROOMS_REGISTRY.setdefault(current_room, {
                "credential_revision": auth["credential_revision"], "members": {},
                "locations": {}, "unified_log": [], "tracks": {}})
            if room_data.get("credential_revision") != auth["credential_revision"]:
                st.error("Tracking room password mismatch. Please log out and rejoin.")
                return
            if user_id not in room_data["members"]:
                color_idx = len(room_data["members"]) % len(COLOR_PALETTE)
                room_data["members"][user_id] = {"role": selected_role,
                    "color": COLOR_PALETTE[color_idx], "time_in": now_local(),
                    "time_out": None, "last_heartbeat": now_local()}
                if not st.session_state.get("tracking_outputs_hidden", False):
                    log_event(room_data, current_room, user_id, "JOIN")
            member = room_data["members"][user_id]
            if member.get("time_out") is not None:
                member["time_out"] = None
                if not st.session_state.get("tracking_outputs_hidden", False):
                    log_event(room_data, current_room, user_id, "REJOIN")
            member["role"] = selected_role
            member["last_heartbeat"] = now_local()

        head_col1, head_col2 = st.columns([3, 1])
        with head_col1:
            st.subheader(f"📍 Room: {current_room}")
            st.caption(f"Logged in as {user_id} ({'Control Center Admin' if is_admin else 'Field Surveyor'})")
        with head_col2:
            if st.button("🚪 Leave Room", use_container_width=True, key="_tracking_leave"):
                st.session_state["show_leave_confirm"] = True

        if st.session_state.get("show_leave_confirm"):
            st.warning("Download any logs you need before leaving.")
            dl_col, confirm_col, cancel_col = st.columns(3)
            dl_col.download_button("📥 Download Log (.xlsx)", data=build_full_log_workbook(deepcopy(room_data)),
                file_name=f"Log_{current_room}_{today_str()}.xlsx", use_container_width=True,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            if confirm_col.button("✅ Confirm Leave", type="primary", use_container_width=True):
                with REGISTRY_LOCK:
                    room_data["members"][user_id]["time_out"] = now_local()
                    room_data["locations"].pop(user_id, None)
                    log_event(room_data, current_room, user_id, "LEAVE")
                    logout()
                st.rerun()
            if cancel_col.button("❌ Cancel", use_container_width=True):
                st.session_state["show_leave_confirm"] = False
                st.rerun()
            return

        # GPS actions only change the watch's request token, never the map.
        paused = st.session_state.get("tracking_outputs_hidden", False)
        controls = st.columns(3)
        if controls[0].button("🔄 Restart GPS", key="_restart_gps", use_container_width=True):
            new_gps_request()
        if controls[1].button("📍 Refresh my location", key="_refresh_gps", use_container_width=True):
            new_gps_request()
        if controls[2].button("🗑️ Clear tracking records", key="_clear_tracking", use_container_width=True):
            confirm_clear_tracking_popup()
        paused = st.session_state.get("tracking_outputs_hidden", False)
        request = st.session_state.setdefault("_gps_request", uuid4().hex)
        loc = live_gps_component()(request=request, enabled=not paused, key="_geoadjust_gps_watch", default=None)
        if not paused:
            sample = valid_gps_sample(loc, request)
        else:
            sample = None

        now_ts = now_local()
        fresh_fix = False
        if sample is not None:
            timestamp, lat, lon, alt, acc = sample
            sample_key = (request, timestamp, lat, lon)
            if st.session_state.get("_last_gps_sample") != sample_key:
                with REGISTRY_LOCK:
                    if current_workspace() is None or not session_authorized(auth):
                        st.rerun()
                    room_data["tracks"].setdefault(user_id, []).append(
                        {"lat": lat, "lon": lon, "alt": alt if alt is not None else 0.0, "ts": now_ts})
                    room_data["locations"][user_id] = {
                        "user_id":user_id,"latitude":lat,"longitude":lon,"altitude_m":alt,
                        "accuracy_m":acc,"updated_at":fmt_time(now_ts),"last_seen":now_ts,
                        "color":room_data["members"][user_id]["color"]}
                    log_event(room_data, current_room, user_id, "GPS_UPDATE", extra={
                        "Latitude":lat,"Longitude":lon,"Altitude_m":round(alt,2) if alt is not None else None,
                        "Accuracy_m":round(acc,2) if acc is not None else None})
                st.session_state["_last_gps_sample"] = sample_key
                fresh_fix = True

        with REGISTRY_LOCK:
            view = deepcopy(room_data)
        own_loc = view["locations"].get(user_id)
        if paused:
            status = "GPS paused — press Restart GPS to begin recording again."
        elif isinstance(loc, dict) and loc.get("request") == request and loc.get("error"):
            status = "GPS: " + str(loc["error"]) + " — restart GPS or check browser location permissions."
        elif own_loc is None or st.session_state.get("_gps_pending_focus"):
            status = "⏳ Waiting for a fresh GPS fix…"
        else:
            status = f"{gps_quality_label(own_loc['accuracy_m'])} | Last GPS fix: {own_loc['updated_at']}"
        st.caption(status)

        # Stable map position in the layout, even before the first GPS fix.
        col_map, col_chat = st.columns([2, 1])
        with col_map:
            st.subheader("🗺️ Live OpenStreetMap")
            active_locs = {uid: location for uid, location in view["locations"].items()
                           if view["members"].get(uid, {}).get("time_out") is None}

            c_follow, c_path = st.columns(2)
            follow = c_follow.checkbox("🎯 Auto-focus on my position", value=True, key="trk_auto_focus")
            show_path = c_path.checkbox("🛣️ Show movement path", value=True, key="show_path")
            c_all, c_sel, c_zoom = st.columns([1.2, 1.4, .8])
            def disable_follow():
                st.session_state["trk_auto_focus"] = False
                st.session_state["_gps_pending_focus"] = False
            btn_zoom_all = c_all.button("Zoom All Users", key="btn_zoom_overall", on_click=disable_follow,
                                       use_container_width=True)
            user_options = list(active_locs) or [user_id]
            if st.session_state.get("trk_zoom_user_select") not in user_options:
                st.session_state.pop("trk_zoom_user_select", None)
            selected_zoom_user = c_sel.selectbox("Select user", user_options,
                index=user_options.index(user_id) if user_id in user_options else 0,
                label_visibility="collapsed", key="trk_zoom_user_select")
            btn_zoom_user = c_zoom.button("🎯 Zoom", key="btn_zoom_user", on_click=disable_follow,
                                         use_container_width=True)
            map_id = auth["token"]
            if st.session_state.get("_map_base_room") != map_id:
                initial = own_loc or next(iter(active_locs.values()), None)
                center = [initial["latitude"],initial["longitude"]] if initial else [4.2,109.0]
                st.session_state["_map_base_html"] = build_base_map_html(center, 16 if initial else 5, map_id)
                st.session_state["_map_base_room"] = map_id

            users_payload = []
            for uid, info in active_locs.items():
                online = (now_ts - info["last_seen"]) <= timedelta(seconds=ONLINE_THRESHOLD_SEC)
                icon_url, _ = marker_icon_urls(info["color"] if online else "grey")
                popup = (f"<b>User:</b> {html_escape(str(uid))}<br>"
                         f"<b>Lat:</b> {info['latitude']:.5f}<br><b>Lon:</b> {info['longitude']:.5f}")
                track = view.get("tracks", {}).get(uid, [])
                path_points = [[p["lat"],p["lon"]] for p in track] if show_path else []
                users_payload.append({"id":uid,"lat":info["latitude"],"lon":info["longitude"],
                    "icon_url":icon_url,"popup":popup,"tooltip":"📍 "+html_escape(str(uid)),
                    "path":path_points,"path_color":info["color"]})

            action = None
            if btn_zoom_all:
                action = {"type":"zoom_all","id":uuid4().hex}
            elif btn_zoom_user and selected_zoom_user in active_locs:
                action = {"type":"zoom_user","user_id":selected_zoom_user,"id":uuid4().hex}
            elif fresh_fix and st.session_state.get("_gps_pending_focus"):
                action = {"type":"zoom_user","user_id":user_id,"id":uuid4().hex}
                st.session_state["_gps_pending_focus"] = False
            # Never replace the live map's HTML on GPS/room updates.
            components.html(st.session_state["_map_base_html"], height=450)
            components.html(build_updater_html(map_id, users_payload, user_id, follow, action), height=0)
            st.markdown("**Active Team Members**")
            st.dataframe(build_members_table(view), use_container_width=True, hide_index=True)

            with st.expander("🎬 Path Playback & KML Export"):
                playback_options = ["🌐 All Users (Combined)"] + list(view.get("tracks", {}))
                target = saved_choice(st.selectbox, "Choose user path", options=playback_options,
                                      key="pb_target_select")
                # Playback updates only when requested; the live map remains independent.
                pb_sig = (target, tuple(sorted((uid, len(points)) for uid, points in view.get("tracks", {}).items()
                                               if target == playback_options[0] or target == uid)))
                refresh_pb = st.button("Refresh playback map", key="_refresh_playback")
                cached_target = st.session_state.get("_playback_target")
                old_sig = st.session_state.get("_playback_signature")
                old_counts = dict(old_sig[1]) if old_sig else {}
                new_counts = dict(pb_sig[1])
                track_deleted = any(new_counts.get(uid, 0) < count for uid, count in old_counts.items())
                if refresh_pb or track_deleted or cached_target != target or "_playback_html" not in st.session_state:
                    st.session_state["_playback_html"] = build_multi_playback_map_html(view, target)
                    st.session_state["_playback_target"] = target
                    st.session_state["_playback_signature"] = pb_sig
                if st.session_state.get("_playback_signature") != pb_sig:
                    st.caption("New track points available. Refresh playback map to view them.")
                components.html(st.session_state["_playback_html"], height=390)
                st.download_button(f"🌐 Download KML Path for '{target}'",
                    generate_kml_export(view, target), f"Path_{current_room}_{target}_{today_str()}.kml",
                    mime="application/vnd.google-earth.kml+xml", use_container_width=True, key="dl_flexible_kml")

        with col_chat:
            st.subheader("💬 Room Chat")
            with st.form("send_chat_form", clear_on_submit=True):
                chat_msg = st.text_input("Message:", placeholder="Type a message…")
                btn_send = st.form_submit_button("Send", use_container_width=True)
            if btn_send and chat_msg.strip():
                log_event(room_data, current_room, user_id, "CHAT_MESSAGE",
                          extra={"Chat_Message":chat_msg.strip()})
            chat_events = notify_room_chat(room_data, user_id)
            with st.container(height=300):
                if not chat_events:
                    st.caption("No messages yet.")
                for msg in reversed(chat_events):
                    st.text(f"{msg['User_ID']} ({msg['Timestamp'].split(' ')[-1]}): {msg['Chat_Message']}")

        st.markdown("---")
        st.subheader("📜 Logging Data — Overall")
        with REGISTRY_LOCK:
            view = deepcopy(room_data)
        df_overall = build_log_dataframe(view)
        st.dataframe(df_overall.head(20), use_container_width=True, hide_index=True, height=280)
        st.download_button("📥 Download Full Log (.xlsx)", build_full_log_workbook(view),
            f"Log_{current_room}_{today_str()}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True)
    finally:
        checkpoint(module="tracking")

try:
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
        clear_controls("1d")

        if "proj_meta" not in st.session_state:
            st.session_state["proj_meta"] = {
                "name": "",
                "date": None,
                "instrument": "",
                "observer": "",
                "bm_name": "",
                "bm_height": None
            }

        input_method = saved_choice(st.radio, 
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
                upl_proj_name = st.text_input("Project Name", value=meta["name"], placeholder="e.g. Levelling Survey", key="1d_upl_pname")
            with col_m2:
                upl_proj_date = st.date_input("Date", value=meta["date"], key="1d_upl_pdate")
            with col_m3:
                upl_proj_inst = st.text_input("Name of Instrument", value=meta["instrument"], placeholder="e.g. Leica NA320", key="1d_upl_pinst")
            with col_m4:
                upl_proj_obs = st.text_input("Observer", value=meta["observer"], placeholder="e.g. Observer name", key="1d_upl_pobs")

            col_cfg1, col_cfg2, col_cfg3 = st.columns(3)
            with col_cfg1:
                bm_name = st.text_input("Fixed Benchmark Station Name", value=meta.get("bm_name", ""), placeholder="e.g. BM1", key="1d_bm_name_upl")
                has_header = st.checkbox("File contains a header row", value=True, key="1d_header")
            with col_cfg2:
                bm_height = number_example(st.number_input, "Benchmark Known RL (m)", 100.0000, step=0.0001, format="%.4f", key="1d_bm_height_upl")
                instrument_std_1d = number_example(st.number_input, "Instrument Std Error (m/√km)", 0.003, min_value=0.000001, step=0.001, format="%.4f", key="1d_inst_std_upl", help="StarNet default: 0.003 m/√km. Used to compute observation weights: StdErr = C × √(D_km)")
            with col_cfg3:
                custom_filename = st.text_input("Output Filename Base", value="", placeholder="e.g. 1D_Adjustment_Report", key="1d_out_name_upl")

            upl_weights = lev_weight_settings("upl_weights")
            four_col_format = saved_choice(st.radio, "Four-column layout (headerless or unrecognized headers)", ["BS/FS", "dH + Distance"], horizontal=True, key="lev_four_cols")
            uploaded_file = saved_uploader(st.file_uploader, "Upload Leveling File (.csv or .xlsx)", type=["csv", "xlsx"], key="1d_file_uploader")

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
                
                p_name = st.text_input("Project Name", value=meta["name"], placeholder="e.g. Levelling Survey", key="w_pname")
                p_date = st.date_input("Date", value=meta["date"], key="w_pdate")
                p_inst = st.text_input("Name of Instrument", value=meta["instrument"], placeholder="e.g. Leica NA320", key="w_pinst")
                p_obs = st.text_input("Observer", value=meta["observer"], placeholder="e.g. Observer name", key="w_pobs")
                p_inst_std = number_example(st.number_input, "Instrument Std Error (m/√km)", 0.003, min_value=0.000001, step=0.001, format="%.4f", key="w_inst_std", help="StarNet default: 0.003 m/√km")
                
                manual_weights = lev_weight_settings("manual_weights")
                col_b1, col_b2 = st.columns(2)
                with col_b1:
                    p_bm_name = st.text_input("Fixed Benchmark Station Name", value=meta["bm_name"], placeholder="e.g. BM1", key="w_bm_name")
                with col_b2:
                    p_bm_height = st.number_input("Benchmark Known RL (m)", value=meta.get("bm_height"), step=0.0001, placeholder="e.g. 100.0000", format="%.4f", key="w_bm_height")

                if st.button("Next ➔ Enter Observations", type="primary", use_container_width=True,
                             disabled=not complete(p_bm_name, p_bm_height) or
                             (manual_weights["weight_mode"] in ("auto","equal","setup") and st.session_state.get("manual_weights_spec", False) and manual_weights["setup_std_mm"] is None)):
                    # No placeholder is a benchmark value.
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

                input_mode = saved_choice(st.radio, 
                    "Select observation input mode:",
                    ["🧮 Backsight (BS) & Foresight (FS)", "📐 Direct Difference in Height (dH)"],
                    horizontal=True,
                    key="lev_input_mode",
                    help="Choose whether to enter raw staff readings (BS/FS) or the pre-computed elevation difference (dH = BS - FS)."
                )
                use_bs_fs = (input_mode == "🧮 Backsight (BS) & Foresight (FS)")

                pending_next_from = st.session_state.get("lev_pending_next_from")
                if pending_next_from is not None:
                    forget("lev_pending_next_from")
                    st.session_state["lev_draft_from"] = pending_next_from
                    st.session_state["lev_draft_to"] = ""
                    st.session_state["lev_draft_bs"] = ""
                    st.session_state["lev_draft_fs"] = ""
                    st.session_state["lev_draft_dh"] = ""
                    st.session_state["lev_draft_dist"] = ""
                    st.session_state["lev_draft_setups"] = ""
                    forget("lev_records_editor")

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
                        from_stn = st.text_input("From Station", key="lev_draft_from", placeholder="e.g. BM1")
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

                    edited = saved_editor(st.data_editor, 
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
                            confirm_clear_1d_popup()
                      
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
                            res = adjust_1d_network(df_input, meta["bm_name"], meta["bm_height"], instrument_std=meta.get("instrument_std"), **meta.get("weight_settings", {}))
                            st.session_state["results_1d"] = res
                            st.session_state["custom_filename_1d"] = f"1D_Report_{meta['name'].replace(' ', '_')}" if meta["name"].strip() else "1D_Adjustment_Report"
                            st.session_state["result_meta_1d"] = dict(st.session_state["proj_meta"])
                            st.success("Adjustment Complete!")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Adjustment error: {e}")

        if input_method == "📁 Upload CSV / Excel File" and df_input is not None:
            bm_name = st.session_state.get("1d_bm_name_upl", "")
            bm_height = st.session_state.get("1d_bm_height_upl")
            instrument_std_1d = st.session_state.get("1d_inst_std_upl")
            custom_filename = st.session_state.get("1d_out_name_upl") or "1D_Adjustment_Report"

            if st.button("🚀 Run 1D Adjustment", type="primary", use_container_width=True,
                         disabled=not complete(bm_name, bm_height) or
                         (upl_weights["weight_mode"] in ("auto","equal","setup") and st.session_state.get("upl_weights_spec",False) and upl_weights["setup_std_mm"] is None)):
                with st.spinner("Computing Least Squares Adjustment..."):
                    try:
                        st.session_state["proj_meta"] = {
                            "name": st.session_state.get("1d_upl_pname", ""),
                            "date": st.session_state.get("1d_upl_pdate"),
                            "instrument": st.session_state.get("1d_upl_pinst", ""),
                            "observer": st.session_state.get("1d_upl_pobs", ""),
                            "bm_name": bm_name,
                            "bm_height": bm_height,
                            "instrument_std": instrument_std_1d,
                        }
                        res = adjust_1d_network(df_input, bm_name, bm_height, instrument_std=instrument_std_1d, **upl_weights)
                        st.session_state["results_1d"] = res
                        st.session_state["custom_filename_1d"] = custom_filename
                        st.session_state["result_meta_1d"] = dict(st.session_state["proj_meta"])
                        st.success("Adjustment Complete!")
                    except Exception as e:
                        st.error(f"Adjustment error: {e}")

        if "results_1d" in st.session_state:
            res = st.session_state["results_1d"]
            meta = st.session_state.get("result_meta_1d", {
                "name": "", "date": None,
                "instrument": "", "observer": ""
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
            st.caption("Last completed adjustment. Run again after modifying observations or control settings.")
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
        render_gnss(observer=auth["username"])

    # =========================================================
    # TAB 4: REAL-TIME TRACKING
    # =========================================================
    with tab3:
        render_tracking()

    # =========================================================
    # TAB 5: DATUM TRANSFORMATION & MAP PROJECTION 
    # =========================================================
    with tab4:
        st.header("🧭 Geodetic Datum Transformation & Map Projection")
        clear_controls("datum")
        st.caption(
            "Single-point inputs accept unlimited decimal places. "
            "Outputs: Northing/Easting & Heights to 3 dp; DMS & Decimal Degrees to 7 dp with ° ' \" symbols."
        )

        mode = saved_choice(
            st.radio,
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

            region = saved_choice(st.selectbox, "Select Region / Zone:", ["Peninsular Malaysia"], key="trans_region")
            modules = ["1. GDM2000 to PMSGN94", "2. PMSGN94 to GDM2000"]

            selected_module = saved_choice(st.selectbox, "Transformation Module:", modules, key="trans_module_sel")
            module_key = selected_module.split(". ", 1)[1]
            from_name, to_name = [x.strip() for x in module_key.split(" to ")]

            proc_type_3d = saved_choice(st.radio, "Processing Type:", ["Single Point", "Batch File Processing"], horizontal=True, key="proc_type_3d")

            if proc_type_3d == "Single Point":
                coord_fmt_3d = saved_choice(st.radio, "Coordinate Input Format:", ["Deg / Min / Sec (DMS)", "Decimal Degrees (DD)"], horizontal=True, key="coord_fmt_3d")

                col_in1, col_in2, col_in3 = st.columns(3)
                if coord_fmt_3d == "Deg / Min / Sec (DMS)":
                    with col_in1:
                        st.markdown("**Latitude**")
                        d_lat_s = st.text_input("Deg", value="", placeholder="e.g. 1", key="trans_d_lat_txt")
                        m_lat_s = st.text_input("Min", value="", placeholder="e.g. 29", key="trans_m_lat_txt")
                        s_lat_s = st.text_input("Sec (unlimited decimals)", value="", placeholder="e.g. 29.60066123", key="trans_s_lat_txt")
                    with col_in2:
                        st.markdown("**Longitude**")
                        d_lon_s = st.text_input("Deg", value="", placeholder="e.g. 103", key="trans_d_lon_txt")
                        m_lon_s = st.text_input("Min", value="", placeholder="e.g. 38", key="trans_m_lon_txt")
                        s_lon_s = st.text_input("Sec (unlimited decimals)", value="", placeholder="e.g. 13.35459123", key="trans_s_lon_txt")
                else:
                    with col_in1:
                        lat_dd_s = st.text_input("Latitude (DD, unlimited decimals)", value="", placeholder="e.g. 1.5582224058", key="trans_dd_lat_txt")
                    with col_in2:
                        lon_dd_s = st.text_input("Longitude (DD, unlimited decimals)", value="", placeholder="e.g. 103.6370429419", key="trans_dd_lon_txt")

                with col_in3:
                    h_in_s = st.text_input("Ellipsoidal Height (m, unlimited decimals)", value="", placeholder="e.g. 10.123456", key="trans_h_in_txt")
                    stn_name = st.text_input("Station Name", value="", placeholder="e.g. STN01", key="trans_stn_name")

                if st.button("⚡ Calculate & Add Result", type="primary", use_container_width=True, key="btn_transform"):
                    try:
                        if not stn_name.strip():
                            raise ValueError("Station Name is required.")
                        h_in = parse_free_float(h_in_s)
                        if h_in is None:
                            raise ValueError("Ellipsoidal Height is required.")
                        if coord_fmt_3d == "Deg / Min / Sec (DMS)":
                            d_lat, m_lat, s_lat = int(parse_free_float(d_lat_s)), int(parse_free_float(m_lat_s)), parse_free_float(s_lat_s)
                            d_lon, m_lon, s_lon = int(parse_free_float(d_lon_s)), int(parse_free_float(m_lon_s)), parse_free_float(s_lon_s)
                            lat_in = dt.dms_to_deg(d_lat, m_lat, s_lat)
                            lon_in = dt.dms_to_deg(d_lon, m_lon, s_lon)
                        else:
                            lat_in = parse_free_float(lat_dd_s)
                            lon_in = parse_free_float(lon_dd_s)
                            if lat_in is None or lon_in is None:
                                raise ValueError("Latitude and Longitude are required.")

                        lat_out, lon_out, h_out = dt.bursa_wolf_transform(lat_in, lon_in, h_in, module_key)

                        df_res = pd.DataFrame([{
                            "Station": stn_name.strip(),
                            f"{from_name} Lat (DD)": f"{lat_in:.7f}°",
                            f"{from_name} Lat (DMS)": format_deg_to_dms_7(lat_in),
                            f"{from_name} Lon (DD)": f"{lon_in:.7f}°",
                            f"{from_name} Lon (DMS)": format_deg_to_dms_7(lon_in),
                            f"{from_name} Ell. Height (m)": f"{h_in:.3f}",
                            f"{to_name} Lat (DD)": f"{lat_out:.7f}°",
                            f"{to_name} Lat (DMS)": format_deg_to_dms_7(lat_out),
                            f"{to_name} Lon (DD)": f"{lon_out:.7f}°",
                            f"{to_name} Lon (DMS)": format_deg_to_dms_7(lon_out),
                            f"{to_name} Ell. Height (m)": f"{h_out:.3f}",
                        }])
                        st.success("Transformation Successful!")
                        save_datum("3d_single", df_res, f"3D_Single_{from_name}_to_{to_name}")
                    except (ValueError, TypeError) as exc:
                        st.error(f"Invalid input: {exc}")

            else:
                st.markdown("---")
                st.subheader("📁 Batch 3D Transformation")

                with st.expander("📖 Sample Upload File Formats (DMS & Decimal Degrees)", expanded=False):
                    sc1, sc2 = st.columns(2)
                    with sc1:
                        sample_3d_dms = pd.DataFrame([
                            {"Station": "STN01", "Latitude": "1 33 29.6006600", "Longitude": "103 38 13.3545900", "Height_m": 12.345},
                            {"Station": "STN02", "Latitude": "1 33 36.3982200", "Longitude": "103 38 08.8857800", "Height_m": 15.123},
                        ])
                        render_sample_downloads("Sample 1: DMS Format", sample_3d_dms, "Sample_3D_Trans_DMS", "3d_dms")
                    with sc2:
                        sample_3d_dd = pd.DataFrame([
                            {"Station": "STN01", "Latitude": 1.5582224, "Longitude": 103.6370429, "Height_m": 12.345},
                            {"Station": "STN02", "Latitude": 1.5601106, "Longitude": 103.6358016, "Height_m": 15.123},
                        ])
                        render_sample_downloads("Sample 2: Decimal Degrees (DD)", sample_3d_dd, "Sample_3D_Trans_DD", "3d_dd")

                batch_file_3d = saved_uploader(st.file_uploader, "Upload Coordinate File (.csv or .xlsx)", type=["csv", "xlsx"], key="b3d_file")

                if batch_file_3d is not None:
                    try:
                        df_b3d = pd.read_csv(batch_file_3d) if batch_file_3d.name.endswith(".csv") else pd.read_excel(batch_file_3d)
                        st.dataframe(df_b3d.head(5), use_container_width=True)

                        cols = list(df_b3d.columns)
                        c_lat, c_lon, c_h = st.columns(3)
                        with c_lat:
                            lat_col = saved_choice(st.selectbox, "Latitude Column:", cols, index=min(1, len(cols) - 1), key="b3d_lat_col")
                        with c_lon:
                            lon_col = saved_choice(st.selectbox, "Longitude Column:", cols, index=min(2, len(cols) - 1), key="b3d_lon_col")
                        with c_h:
                            h_col = saved_choice(st.selectbox, "Height Column (Optional):", ["None"] + cols, index=0, key="b3d_h_col")

                        if st.button("🚀 Run & Add Batch Transformation", type="primary", use_container_width=True, key="btn_b3d_run"):
                            df_out = df_b3d.copy()
                            out_lat_dd, out_lat_dms, out_lon_dd, out_lon_dms, out_hs = [], [], [], [], []

                            for _, row in df_b3d.iterrows():
                                lat_deg = parse_coordinate_to_deg(row[lat_col])
                                lon_deg = parse_coordinate_to_deg(row[lon_col])
                                h_val = float(row[h_col]) if h_col != "None" and pd.notna(row[h_col]) else 0.0

                                lat_out, lon_out, h_out = dt.bursa_wolf_transform(lat_deg, lon_deg, h_val, module_key)

                                out_lat_dd.append(f"{lat_out:.7f}°")
                                out_lat_dms.append(format_deg_to_dms_7(lat_out))
                                out_lon_dd.append(f"{lon_out:.7f}°")
                                out_lon_dms.append(format_deg_to_dms_7(lon_out))
                                out_hs.append(f"{h_out:.3f}")

                            df_out[f"{to_name} Lat (DD)"] = out_lat_dd
                            df_out[f"{to_name} Lat (DMS)"] = out_lat_dms
                            df_out[f"{to_name} Lon (DD)"] = out_lon_dd
                            df_out[f"{to_name} Lon (DMS)"] = out_lon_dms
                            if h_col != "None":
                                df_out[f"{to_name} Ell. Height (m)"] = out_hs

                            st.success("Batch Transformation Complete!")
                            save_datum("3d_batch", df_out, "3D_Batch_Results")

                    except Exception as e:
                        st.error(f"Processing error: {e}")

        # -----------------------------------------------------
        # MODE 2: Map Projection
        # -----------------------------------------------------
        elif mode == "Map Projection":
            st.subheader("🗺️ Map Projection System")
            proj_region = saved_choice(st.selectbox, "Select Region:", ["Peninsular Malaysia"], key="proj_region")
            proj_modules = [
                "1. GDM2000 to RSO Geocentric",
                "2. RSO Geocentric to GDM2000",
                "3. GDM2000 to Cassini Geocentric",
                "4. Cassini Geocentric to GDM2000",
            ]
            state_options = [
                "Johor", "Kedah & Perlis", "Kelantan", "N.Sembilan & Melaka",
                "Pahang", "Perak", "Pulau Pinang", "Selangor & Kuala Lumpur", "Terengganu",
            ]

            col_p1, col_p2 = st.columns(2)
            with col_p1:
                sel_p_module = saved_choice(st.selectbox, "Transformation Module:", proj_modules, key="proj_module_sel")

            module_title = sel_p_module.split(". ", 1)[1]
            from_name, to_name = [x.strip() for x in module_title.split(" to ")]

            is_cassini = "Cassini" in module_title
            with col_p2:
                if is_cassini:
                    selected_state = saved_choice(st.selectbox, "State Selection:", state_options, key="proj_state_sel")
                else:
                    saved_choice(st.selectbox, "State Selection :", ["Not Applicable"], disabled=True, key="proj_state_disabled")
                    selected_state = None

            selected_rso_params = None  # Peninsular Malaysia geocentric RSO
            is_forward = from_name in ["GDM2000", "BT68"]

            proc_type_proj = saved_choice(st.radio, "Processing Type:", ["Single Point", "Batch File Processing"], horizontal=True, key="proc_type_proj")

            if proc_type_proj == "Single Point":
                st.markdown("---")
                st.subheader("📍 Single Point Map Projection Transformation")
                stn_name_proj = st.text_input("Station Name", value="", placeholder="e.g. STN_PROJ_01", key="stn_name_proj")

                if is_forward:
                    coord_fmt_p = saved_choice(st.radio, "Latitude/Longitude Format:", ["DMS String", "Decimal Degrees (DD)"], horizontal=True, key="p_coord_fmt")
                    col_i1, col_i2 = st.columns(2)

                    if coord_fmt_p == "DMS String":
                        with col_i1:
                            st.markdown("**Latitude**")
                            p_d_lat_s = st.text_input("Deg", value="", placeholder="e.g. 1", key="p_d_lat_txt")
                            p_m_lat_s = st.text_input("Min", value="", placeholder="e.g. 33", key="p_m_lat_txt")
                            p_s_lat_s = st.text_input("Sec (unlimited decimals)", value="", placeholder="e.g. 29.6006612", key="p_s_lat_txt")
                        with col_i2:
                            st.markdown("**Longitude**")
                            p_d_lon_s = st.text_input("Deg", value="", placeholder="e.g. 103", key="p_d_lon_txt")
                            p_m_lon_s = st.text_input("Min", value="", placeholder="e.g. 38", key="p_m_lon_txt")
                            p_s_lon_s = st.text_input("Sec (unlimited decimals)", value="", placeholder="e.g. 13.3545912", key="p_s_lon_txt")
                    else:
                        with col_i1:
                            p_dd_lat_s = st.text_input("Latitude (DD, unlimited decimals)", value="", placeholder="e.g. 1.5582224", key="p_dd_lat_txt")
                        with col_i2:
                            p_dd_lon_s = st.text_input("Longitude (DD, unlimited decimals)", value="", placeholder="e.g. 103.6370429", key="p_dd_lon_txt")
                else:
                    col_i1, col_i2 = st.columns(2)
                    with col_i1:
                        in_easting_s = st.text_input("Easting (m, unlimited decimals)", value="", placeholder="e.g. 626723.142", key="p_in_east_txt")
                    with col_i2:
                        in_northing_s = st.text_input("Northing (m, unlimited decimals)", value="", placeholder="e.g. 172321.951", key="p_in_north_txt")

                if st.button("🚀 Calculate & Add Projection", type="primary", use_container_width=True, key="btn_calc_proj"):
                    try:
                        if not stn_name_proj.strip():
                            raise ValueError("Station Name is required.")
                        if is_forward:
                            if coord_fmt_p == "DMS String":
                                d_la, m_la, s_la = int(parse_free_float(p_d_lat_s)), int(parse_free_float(p_m_lat_s)), parse_free_float(p_s_lat_s)
                                d_lo, m_lo, s_lo = int(parse_free_float(p_d_lon_s)), int(parse_free_float(p_m_lon_s)), parse_free_float(p_s_lon_s)
                                lat_val = dt.dms_to_deg(d_la, m_la, s_la)
                                lon_val = dt.dms_to_deg(d_lo, m_lo, s_lo)
                                lat_in_col = f"{from_name} Latitude (DMS)"
                                lon_in_col = f"{from_name} Longitude (DMS)"
                                lat_in_disp = format_deg_to_dms_7(lat_val)
                                lon_in_disp = format_deg_to_dms_7(lon_val)
                            else:
                                lat_val = parse_free_float(p_dd_lat_s)
                                lon_val = parse_free_float(p_dd_lon_s)
                                if lat_val is None or lon_val is None:
                                    raise ValueError("Latitude and Longitude are required.")
                                lat_in_col = f"{from_name} Latitude (DD)"
                                lon_in_col = f"{from_name} Longitude (DD)"
                                lat_in_disp = f"{lat_val:.7f}°"
                                lon_in_disp = f"{lon_val:.7f}°"

                            if is_cassini:
                                E, N = dt.latlon_to_cassini(lat_val, lon_val, selected_state)
                            else:
                                E, N = dt.latlon_to_rso(lat_val, lon_val, custom_params=selected_rso_params)

                            df_res = pd.DataFrame([{
                                "Station": stn_name_proj.strip(),
                                lat_in_col: lat_in_disp,
                                lon_in_col: lon_in_disp,
                                f"{to_name} Northing (m)": f"{N:.3f}",
                                f"{to_name} Easting (m)": f"{E:.3f}",
                            }])
                        else:
                            in_easting = parse_free_float(in_easting_s)
                            in_northing = parse_free_float(in_northing_s)
                            if in_easting is None or in_northing is None:
                                raise ValueError("Easting and Northing are required.")

                            if is_cassini:
                                lat_val, lon_val = dt.cassini_to_latlon(in_easting, in_northing, selected_state)
                            else:
                                lat_val, lon_val = dt.rso_to_latlon(in_easting, in_northing, custom_params=selected_rso_params)

                            df_res = pd.DataFrame([{
                                "Station": stn_name_proj.strip(),
                                f"{from_name} Northing (m)": f"{in_northing:.3f}",
                                f"{from_name} Easting (m)": f"{in_easting:.3f}",
                                f"{to_name} Lat (DD)": f"{lat_val:.7f}°",
                                f"{to_name} Lat (DMS)": format_deg_to_dms_7(lat_val),
                                f"{to_name} Lon (DD)": f"{lon_val:.7f}°",
                                f"{to_name} Lon (DMS)": format_deg_to_dms_7(lon_val),
                            }])

                        st.success("Projection Transformation Complete!")
                        save_datum("projection_single", df_res, f"Projection_Single_{from_name}_to_{to_name}")
                    except (ValueError, TypeError) as exc:
                        st.error(f"Invalid input: {exc}")

            else:
                st.markdown("---")
                st.subheader("📁 Batch Map Projection Transformation")

                with st.expander("📖 Sample Upload File Formats (DMS & Decimal Degrees)", expanded=False):
                    sc1, sc2 = st.columns(2)
                    if is_forward:
                        with sc1:
                            sample_proj_dms = pd.DataFrame([
                                {"Station": "base", "Latitude": "1 33 36.3982200", "Longitude": "103 38 08.8857800"},
                                {"Station": "G11", "Latitude": "1 33 29.6006600", "Longitude": "103 38 13.3545900"},
                            ])
                            render_sample_downloads("Sample 1: DMS Format", sample_proj_dms, "Sample_Projection_DMS", "proj_dms")
                        with sc2:
                            sample_proj_dd = pd.DataFrame([
                                {"Station": "base", "Latitude": 1.5601106, "Longitude": 103.6358016},
                                {"Station": "G11", "Latitude": 1.5582224, "Longitude": 103.6370429},
                            ])
                            render_sample_downloads("Sample 2: Decimal Degrees (DD)", sample_proj_dd, "Sample_Projection_DD", "proj_dd")
                    else:
                        sample_proj_en = pd.DataFrame([
                            {"Station": "base", "Easting_m": 626585.132, "Northing_m": 172530.780},
                            {"Station": "G11", "Easting_m": 626723.142, "Northing_m": 172321.951},
                        ])
                        render_sample_downloads("Sample: Easting & Northing (m)", sample_proj_en, "Sample_Projection_EN", "proj_en")

                batch_file_proj = saved_uploader(st.file_uploader, "Upload Coordinate File (.csv or .xlsx)", type=["csv", "xlsx"], key="bproj_file")

                if batch_file_proj is not None:
                    try:
                        df_bproj = pd.read_csv(batch_file_proj) if batch_file_proj.name.endswith(".csv") else pd.read_excel(batch_file_proj)
                        st.dataframe(df_bproj.head(5), use_container_width=True)

                        cols = list(df_bproj.columns)
                        c_c1, c_c2 = st.columns(2)
                        with c_c1:
                            c1_col = saved_choice(st.selectbox, "Select Coordinate 1 Column (Lat / Easting):", cols, index=min(1, len(cols) - 1), key="bproj_c1")
                        with c_c2:
                            c2_col = saved_choice(st.selectbox, "Select Coordinate 2 Column (Lon / Northing):", cols, index=min(2, len(cols) - 1), key="bproj_c2")

                        if st.button("🚀 Run & Add Batch Projection", type="primary", use_container_width=True, key="btn_bproj_run"):
                            df_out = df_bproj.copy()
                            if is_forward:
                                out_n, out_e = [], []
                                for _, row in df_bproj.iterrows():
                                    lat_v = parse_coordinate_to_deg(row[c1_col])
                                    lon_v = parse_coordinate_to_deg(row[c2_col])
                                    if is_cassini:
                                        e, n = dt.latlon_to_cassini(lat_v, lon_v, selected_state)
                                    else:
                                        e, n = dt.latlon_to_rso(lat_v, lon_v, custom_params=selected_rso_params)
                                    out_n.append(f"{n:.3f}")
                                    out_e.append(f"{e:.3f}")
                                df_out[f"{to_name} Northing (m)"] = out_n
                                df_out[f"{to_name} Easting (m)"] = out_e
                            else:
                                out_lat_dd, out_lat_dms, out_lon_dd, out_lon_dms = [], [], [], []
                                for _, row in df_bproj.iterrows():
                                    e_v = float(row[c1_col])
                                    n_v = float(row[c2_col])
                                    if is_cassini:
                                        lat, lon = dt.cassini_to_latlon(e_v, n_v, selected_state)
                                    else:
                                        lat, lon = dt.rso_to_latlon(e_v, n_v, custom_params=selected_rso_params)
                                    out_lat_dd.append(f"{lat:.7f}°")
                                    out_lat_dms.append(format_deg_to_dms_7(lat))
                                    out_lon_dd.append(f"{lon:.7f}°")
                                    out_lon_dms.append(format_deg_to_dms_7(lon))
                                df_out[f"{to_name} Lat (DD)"] = out_lat_dd
                                df_out[f"{to_name} Lat (DMS)"] = out_lat_dms
                                df_out[f"{to_name} Lon (DD)"] = out_lon_dd
                                df_out[f"{to_name} Lon (DMS)"] = out_lon_dms

                            st.success("Batch Map Projection Processed successfully!")
                            save_datum("projection_batch", df_out, "Batch_Projection_Results")

                    except Exception as e:
                        st.error(f"Processing error: {e}")

        # -----------------------------------------------------
        # MODE 3: Geodetic Tools (Conversion)
        # -----------------------------------------------------
        elif mode == "Geodetic Tools (Conversion)":
            st.subheader("🌐 Geodetic Coordinate Conversion Tools")

            tool_choice = saved_choice(st.radio, "Tool Selection:", ["Geographical to Cartesian", "Cartesian to Geographical"], horizontal=True, key="tool_choice")

            ellipsoid_name = saved_choice(st.selectbox, "Select Pre-Defined Ellipsoid:", list(dt.ELLIPSOIDS.keys()), key="ell_sel")
            ell_data = dt.ELLIPSOIDS[ellipsoid_name]

            c_a, c_f = st.columns(2)
            c_a.metric("Semi-Major Axis (a)", f"{ell_data['a']:.3f} m")
            c_f.metric("Flattening (1/f)", f"{ell_data['inv_f']:.6f}")

            st.markdown("---")
            proc_type_tools = saved_choice(st.radio, "Processing Type:", ["Single Point", "Batch File Processing"], horizontal=True, key="proc_type_tools")

            if proc_type_tools == "Single Point":
                stn_name_tools = st.text_input("Station Name", value="", placeholder="e.g. STN_TOOL_01", key="stn_name_tools")

                if tool_choice == "Geographical to Cartesian":
                    coord_fmt_tools = saved_choice(st.radio, "Coordinate Input Format:", ["DMS String", "Decimal Degrees (DD)"], horizontal=True, key="tools_coord_fmt")

                    col_g1, col_g2, col_g3 = st.columns(3)
                    if coord_fmt_tools == "DMS String":
                        with col_g1:
                            st.markdown("**Latitude**")
                            g_d_lat_s = st.text_input("Deg", value="", placeholder="e.g. 1", key="g_d_lat_txt")
                            g_m_lat_s = st.text_input("Min", value="", placeholder="e.g. 29", key="g_m_lat_txt")
                            g_s_lat_s = st.text_input("Sec (unlimited decimals)", value="", placeholder="e.g. 29.6006612", key="g_s_lat_txt")
                        with col_g2:
                            st.markdown("**Longitude**")
                            g_d_lon_s = st.text_input("Deg", value="", placeholder="e.g. 103", key="g_d_lon_txt")
                            g_m_lon_s = st.text_input("Min", value="", placeholder="e.g. 38", key="g_m_lon_txt")
                            g_s_lon_s = st.text_input("Sec (unlimited decimals)", value="", placeholder="e.g. 13.3545912", key="g_s_lon_txt")
                    else:
                        with col_g1:
                            g_dd_lat_s = st.text_input("Latitude (DD, unlimited decimals)", value="", placeholder="e.g. 1.5582224", key="g_dd_lat_txt")
                        with col_g2:
                            g_dd_lon_s = st.text_input("Longitude (DD, unlimited decimals)", value="", placeholder="e.g. 103.6370429", key="g_dd_lon_txt")

                    with col_g3:
                        g_h_s = st.text_input("Ellipsoidal Height (m, unlimited decimals)", value="", placeholder="e.g. 10.123", key="g_h_txt")

                    if st.button("⚙️ Compute & Add Cartesian (X, Y, Z)", type="primary", use_container_width=True, key="btn_geo_cart"):
                        try:
                            if not stn_name_tools.strip():
                                raise ValueError("Station Name is required.")
                            g_h = parse_free_float(g_h_s)
                            if g_h is None:
                                raise ValueError("Ellipsoidal Height is required.")
                            if coord_fmt_tools == "DMS String":
                                lat_val = dt.dms_to_deg(int(parse_free_float(g_d_lat_s)), int(parse_free_float(g_m_lat_s)), parse_free_float(g_s_lat_s))
                                lon_val = dt.dms_to_deg(int(parse_free_float(g_d_lon_s)), int(parse_free_float(g_m_lon_s)), parse_free_float(g_s_lon_s))
                            else:
                                lat_val = parse_free_float(g_dd_lat_s)
                                lon_val = parse_free_float(g_dd_lon_s)
                                if lat_val is None or lon_val is None:
                                    raise ValueError("Latitude and Longitude are required.")

                            X, Y, Z = dt.geo_to_cartesian(lat_val, lon_val, g_h, ellipsoid_name)

                            df_res = pd.DataFrame([{
                                "Station": stn_name_tools.strip(),
                                "Lat (DD)": f"{lat_val:.7f}°",
                                "Lat (DMS)": format_deg_to_dms_7(lat_val),
                                "Lon (DD)": f"{lon_val:.7f}°",
                                "Lon (DMS)": format_deg_to_dms_7(lon_val),
                                "Ell. Height (m)": f"{g_h:.3f}",
                                "Cartesian X (m)": f"{X:.3f}",
                                "Cartesian Y (m)": f"{Y:.3f}",
                                "Cartesian Z (m)": f"{Z:.3f}",
                            }])
                            st.success("Conversion Computed Successfully!")
                            save_datum("geo_single", df_res, "Conversion_Geo_to_Cartesian")
                        except (ValueError, TypeError) as exc:
                            st.error(f"Invalid input: {exc}")

                else:
                    col_c1, col_c2, col_c3 = st.columns(3)
                    with col_c1:
                        in_X_s = st.text_input("X (m, unlimited decimals)", value="", placeholder="e.g. -1468840.404", key="in_x_txt")
                    with col_c2:
                        in_Y_s = st.text_input("Y (m, unlimited decimals)", value="", placeholder="e.g. 6203485.795", key="in_y_txt")
                    with col_c3:
                        in_Z_s = st.text_input("Z (m, unlimited decimals)", value="", placeholder="e.g. 200173.714", key="in_z_txt")

                    if st.button("⚙️ Compute & Add Geographical (Lat, Lon, H)", type="primary", use_container_width=True, key="btn_cart_geo"):
                        try:
                            if not stn_name_tools.strip():
                                raise ValueError("Station Name is required.")
                            in_X, in_Y, in_Z = parse_free_float(in_X_s), parse_free_float(in_Y_s), parse_free_float(in_Z_s)
                            if any(v is None for v in (in_X, in_Y, in_Z)):
                                raise ValueError("X, Y, and Z are required.")

                            lat_deg, lon_deg, height = dt.cartesian_to_geo(in_X, in_Y, in_Z, ellipsoid_name)

                            df_res = pd.DataFrame([{
                                "Station": stn_name_tools.strip(),
                                "Cartesian X (m)": f"{in_X:.3f}",
                                "Cartesian Y (m)": f"{in_Y:.3f}",
                                "Cartesian Z (m)": f"{in_Z:.3f}",
                                "Lat (DD)": f"{lat_deg:.7f}°",
                                "Lat (DMS)": format_deg_to_dms_7(lat_deg),
                                "Lon (DD)": f"{lon_deg:.7f}°",
                                "Lon (DMS)": format_deg_to_dms_7(lon_deg),
                                "Ell. Height (m)": f"{height:.3f}",
                            }])
                            st.success("Conversion Computed Successfully!")
                            save_datum("geo_single", df_res, "Conversion_Cartesian_to_Geo")
                        except (ValueError, TypeError) as exc:
                            st.error(f"Invalid input: {exc}")

            else:
                st.markdown("---")
                st.subheader("📁 Batch Geodetic Tools Conversion")

                with st.expander("📖 Sample Upload File Formats (DMS, DD & Cartesian)", expanded=False):
                    if tool_choice == "Geographical to Cartesian":
                        sc1, sc2 = st.columns(2)
                        with sc1:
                            sample_geo_dms = pd.DataFrame([
                                {"Station": "STN01", "Latitude": "1 33 29.6006600", "Longitude": "103 38 13.3545900", "Height_m": 12.345},
                                {"Station": "STN02", "Latitude": "1 33 36.3982200", "Longitude": "103 38 08.8857800", "Height_m": 15.123},
                            ])
                            render_sample_downloads("Sample 1: DMS Format", sample_geo_dms, "Sample_GeoToCart_DMS", "g2c_dms")
                        with sc2:
                            sample_geo_dd = pd.DataFrame([
                                {"Station": "STN01", "Latitude": 1.5582224, "Longitude": 103.6370429, "Height_m": 12.345},
                                {"Station": "STN02", "Latitude": 1.5601106, "Longitude": 103.6358016, "Height_m": 15.123},
                            ])
                            render_sample_downloads("Sample 2: Decimal Degrees (DD)", sample_geo_dd, "Sample_GeoToCart_DD", "g2c_dd")
                    else:
                        sample_cart = pd.DataFrame([
                            {"Station": "STN01", "X_m": -1468840.404, "Y_m": 6203485.795, "Z_m": 200173.714},
                            {"Station": "STN02", "X_m": -1468901.123, "Y_m": 6203410.456, "Z_m": 200250.789},
                        ])
                        render_sample_downloads("Sample: Cartesian X, Y, Z (m)", sample_cart, "Sample_CartToGeo_XYZ", "c2g_xyz")

                batch_file_tools = saved_uploader(st.file_uploader, "Upload Batch File (.csv or .xlsx)", type=["csv", "xlsx"], key="btools_file")

                if batch_file_tools is not None:
                    try:
                        df_btools = pd.read_csv(batch_file_tools) if batch_file_tools.name.endswith(".csv") else pd.read_excel(batch_file_tools)
                        st.dataframe(df_btools.head(5), use_container_width=True)

                        cols = list(df_btools.columns)
                        df_out = df_btools.copy()

                        if tool_choice == "Geographical to Cartesian":
                            c_lat, c_lon, c_h = st.columns(3)
                            with c_lat:
                                lat_c = saved_choice(st.selectbox, "Latitude Column:", cols, index=min(1, len(cols) - 1), key="btool_lat")
                            with c_lon:
                                lon_c = saved_choice(st.selectbox, "Longitude Column:", cols, index=min(2, len(cols) - 1), key="btool_lon")
                            with c_h:
                                h_c = saved_choice(st.selectbox, "Height Column:", cols, index=min(3, len(cols) - 1), key="btool_h")

                            if st.button("🚀 Process Batch Geo -> Cartesian", type="primary", use_container_width=True, key="btn_btool_geo_run"):
                                X_list, Y_list, Z_list = [], [], []
                                for _, row in df_btools.iterrows():
                                    lat_deg = parse_coordinate_to_deg(row[lat_c])
                                    lon_deg = parse_coordinate_to_deg(row[lon_c])
                                    h_val = float(row[h_c]) if pd.notna(row[h_c]) else 0.0
                                    X, Y, Z = dt.geo_to_cartesian(lat_deg, lon_deg, h_val, ellipsoid_name)
                                    X_list.append(f"{X:.3f}")
                                    Y_list.append(f"{Y:.3f}")
                                    Z_list.append(f"{Z:.3f}")

                                df_out["Cartesian X (m)"] = X_list
                                df_out["Cartesian Y (m)"] = Y_list
                                df_out["Cartesian Z (m)"] = Z_list

                                st.success("Batch Conversion Complete!")
                                save_datum("geo_batch", df_out, "Batch_Tools_Results")

                        else:
                            c_x, c_y, c_z = st.columns(3)
                            with c_x:
                                x_c = saved_choice(st.selectbox, "X Column:", cols, index=min(1, len(cols) - 1), key="btool_x")
                            with c_y:
                                y_c = saved_choice(st.selectbox, "Y Column:", cols, index=min(2, len(cols) - 1), key="btool_y")
                            with c_z:
                                z_c = saved_choice(st.selectbox, "Z Column:", cols, index=min(3, len(cols) - 1), key="btool_z")

                            if st.button("🚀 Process Batch Cartesian -> Geo", type="primary", use_container_width=True, key="btn_btool_cart_run"):
                                lat_dd_l, lat_dms_l, lon_dd_l, lon_dms_l, h_list = [], [], [], [], []
                                for _, row in df_btools.iterrows():
                                    x_val, y_val, z_val = float(row[x_c]), float(row[y_c]), float(row[z_c])
                                    lat_deg, lon_deg, h_val = dt.cartesian_to_geo(x_val, y_val, z_val, ellipsoid_name)
                                    lat_dd_l.append(f"{lat_deg:.7f}°")
                                    lat_dms_l.append(format_deg_to_dms_7(lat_deg))
                                    lon_dd_l.append(f"{lon_deg:.7f}°")
                                    lon_dms_l.append(format_deg_to_dms_7(lon_deg))
                                    h_list.append(f"{h_val:.3f}")

                                df_out["Lat (DD)"] = lat_dd_l
                                df_out["Lat (DMS)"] = lat_dms_l
                                df_out["Lon (DD)"] = lon_dd_l
                                df_out["Lon (DMS)"] = lon_dms_l
                                df_out["Ell. Height (m)"] = h_list

                                st.success("Batch Conversion Complete!")
                                save_datum("geo_batch", df_out, "Batch_Tools_Results")

                    except Exception as e:
                        st.error(f"Processing error: {e}")

        # -----------------------------------------------------
        # UNIFIED TRANSFORMATION OUTPUT TABLE (WITH REMOVE ROW)
        # -----------------------------------------------------
        history = datum_history(st.session_state.get("gdts_results", []))
        if history:
            st.markdown("---")
            st.subheader("Saved Transformation Output")
            st.caption(
                "Each calculation adds rows to this table. Tick any row(s) to remove them, "
                "then click **Remove selected row(s)**."
            )

            combined_rows = []
            row_map = []
            for run_idx, run in enumerate(history):
                out_df = run["output"].copy().reset_index(drop=True)
                for r_idx in range(len(out_df)):
                    combined_rows.append(out_df.iloc[r_idx].to_dict())
                    row_map.append((run_idx, r_idx))

            display_df = pd.DataFrame(combined_rows)
            view_df = display_df.copy()
            view_df.insert(0, "Remove", False)

            # Use a versioned key so we never assign to or delete a widget-backed session_state key
            editor_ver = st.session_state.get("gdts_editor_ver", 0)
            edited_df = st.data_editor(
                view_df,
                key=f"gdts_history_editor_{editor_ver}",
                hide_index=True,
                disabled=list(display_df.columns),
                use_container_width=True,
                column_config={
                    "Remove": st.column_config.CheckboxColumn("Remove", default=False)
                },
            )

            btn_col1, btn_col2 = st.columns(2)
            with btn_col1:
                if st.button("🗑️ Remove selected row(s)", key="btn_gdts_remove_rows", use_container_width=True):
                    remove_flags = edited_df["Remove"].fillna(False).to_numpy(bool)
                    if remove_flags.any():
                        to_remove = {}
                        for flag, (run_idx, r_idx) in zip(remove_flags, row_map):
                            if flag:
                                to_remove.setdefault(run_idx, set()).add(r_idx)
                        new_history = []
                        for run_idx, run in enumerate(history):
                            drop_set = to_remove.get(run_idx, set())
                            if not drop_set:
                                new_history.append(run)
                            else:
                                kept = (
                                    run["output"]
                                    .reset_index(drop=True)
                                    .drop(index=list(drop_set))
                                    .reset_index(drop=True)
                                )
                                if not kept.empty:
                                    new_run = dict(run)
                                    new_run["output"] = kept
                                    new_history.append(new_run)
                        st.session_state["gdts_results"] = new_history
                        st.session_state["gdts_editor_ver"] = editor_ver + 1
                        st.rerun()
            with btn_col2:
                if st.button("🧹 Clear all records", key="btn_gdts_clear_all", use_container_width=True):
                    confirm_clear_datum_popup()

            render_single_point_downloads(
                display_df,
                filename_prefix="All_Transformation_Results",
                key_prefix="all_hi8story",
                report_subtitle="GEOADJUST Datum Transformation & Map Projection Output",
            )
finally:
    checkpoint()
