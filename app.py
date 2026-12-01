import io
import os
import json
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

from network_1d import adjust_1d_network
from network_3d import adjust_3d_network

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
    st.session_state["app_auth"] = dict(logged_in=False, username="", room_id="", password="")

