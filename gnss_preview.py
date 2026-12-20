"""Optional standalone test entry point, does not replace the GEOADJUST app."""
import streamlit as st
from gnss_ui import render_gnss
st.set_page_config(page_title="GEOADJUST | GNSS",layout="wide")
render_gnss()
