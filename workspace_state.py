"""Server-side recovery of committed Streamlit input and output, per room/user.

No browser passwords or survey data are embedded in URLs. A fresh browser
connection must authenticate with the same room, user and password.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import BytesIO
from hashlib import sha256
from threading import RLock
from uuid import uuid4

import streamlit as st

TIMEOUT = timedelta(hours=2)
DISCLAIMER = ('GEOADJUST is an experimental beta prototype currently under active development '
              'and is provided **strictly for research and educational purposes only**. '
              'Outputs are provided "as-is" without warranty, may contain bugs, and must '
              '**not** be used for legal, commercial, or certified surveying work. '
              'All results must be independently verified before any real-world application.')

PREFIXES = {
    "1d": ("1d_", "lev_", "w_", "upl_weights_", "manual_weights_",
           "proj_meta", "wizard_step", "manual_records", "results_1d", "custom_filename_1d"),
    "2d": ("tr2_",),
    "gnss": ("g3_",),
    "datum": ("gdts_", "trans_", "proc_type_", "coord_fmt_3d", "b3d_", "proj_region",
              "proj_module_sel", "proj_state_", "stn_name_", "p_", "bproj_", "tool_choice",
              "ell_sel", "tools_coord_fmt", "g_", "in_x", "in_y", "in_z", "btools_", "btool_"),
    "tracking": ("tracking_role", "show_path", "pb_target_select", "tracking_outputs_hidden",
                 "map_center", "map_zoom")
}
RESULT_KEYS = {"1d": {"results_1d", "custom_filename_1d", "result_meta_1d"},
               "2d": {"tr2_result", "tr2_result_report"},
               "gnss": {"g3_adjusted", "g3_adjustment_context"},
               "datum": {"gdts_results"}, "tracking": set()}

def module_for(key):
    # Button/download widget state is transient and cannot be assigned back
    # through Streamlit's public session_state API.
    if key in {"tr2_run", "tr2_template", "tr2_pdf", "tr2_saved_pdf",
               "g3_run", "g3_adjust", "g3_direct_run", "g3_template", "g3_geo_template",
               "g3_results_zip", "g3_saved_adjustment_zip"}:
        return None
    if isinstance(key, str) and key.startswith(("g3_report_zip", "g3_direct_download", "g3_saved_download")):
        return None
    for module, keys in RESULT_KEYS.items():
        if key in keys:
            return module
    for module, prefixes in PREFIXES.items():
        if isinstance(key, str) and key.startswith(prefixes):
            return module
    return None

@st.cache_resource
def registries():
    return {}, {}, RLock()

def now():
    return datetime.now(timezone.utc)

def new_workspace(moment=None):
    return {"state": {}, "uploads": {}, "editors": {}, "last_active": moment or now(),
            "token": uuid4().hex}

def expired(workspace, moment=None):
    return (moment or now()) - workspace["last_active"] >= TIMEOUT

def current():
    auth = st.session_state.get("app_auth", {})
    if not auth.get("logged_in"):
        return None
    rooms, _, _ = registries()
    room = rooms.get(auth.get("room_id"), {})
    slot = room.get("users", {}).get(auth.get("username"))
    if slot and slot["token"] == auth.get("token") and not expired(slot):
        return slot
    return None

def recover(slot):
    for key, value in slot["state"].items():
        if key not in st.session_state:
            st.session_state[key] = deepcopy(value)

def checkpoint(touch=True, module=None):
    rooms, tracking, lock = registries()
    with lock:
        slot = current()
        if slot is None:
            return
        # Merge rather than replace: Streamlit removes widget keys when a branch
        # is not displayed. Preserve those values until explicitly cleared.
        for key, value in list(st.session_state.items()):
            owner = module_for(key)
            if owner and key not in slot["editors"] and (module is None or owner == module):
                slot["state"][key] = deepcopy(value)
        if touch:
            slot["last_active"] = now()

def forget(*keys):
    slot = current()
    for key in keys:
        st.session_state.pop(key, None)
        if slot:
            slot["state"].pop(key, None)
            slot["editors"].pop(key, None)
        st.session_state.pop("_editor_base_"+key, None)

def clear_local():
    # Prevent any old widgets, downloads, or jobs leaking into another login.
    for key in list(st.session_state.keys()):
        del st.session_state[key]

def purge_expired():
    from gnss_ui import discard_job
    rooms, tracking, lock = registries()
    with lock:
        moment = now()
        for room_id, room in list(rooms.items()):
            for username, slot in list(room["users"].items()):
                if expired(slot, moment):
                    discard_job(slot["state"].get("g3_sid"))
                    room["users"].pop(username)
                    remove_tracking_records(tracking.get(room_id), username, remove_member=True)
            if not room["users"]:
                rooms.pop(room_id)
                tracking.pop(room_id, None)

def remove_tracking_records(room, username, remove_member=False):
    if room is None:
        return
    room.get("tracks", {}).pop(username, None)
    room.get("locations", {}).pop(username, None)
    room["unified_log"] = [row for row in room.get("unified_log", [])
                           if row.get("User_ID") != username]
    if remove_member:
        room.get("members", {}).pop(username, None)

def logout():
    checkpoint()
    slot = current()
    if slot:
        # Start the two-hour recovery window at explicit logout. Invalidate
        # this connection so a delayed rerun cannot restore deleted data.
        slot["token"] = uuid4().hex
    auth = st.session_state.get("app_auth", {})
    _, tracking, _ = registries()
    room = tracking.get(auth.get("room_id"), {})
    member = room.get("members", {}).get(auth.get("username"))
    if member:
        member["time_out"] = now()
        room.get("locations", {}).pop(auth["username"], None)
    clear_local()

class RecoveredFile(BytesIO):
    def __init__(self, name, data, mime):
        super().__init__(data)
        self.name, self.type, self.size = name, mime, len(data)

def saved_uploader(widget, *args, key, **kwargs):
    """Keep a byte copy of committed uploads; never assign to uploader state."""
    slot = current()
    if slot is None:
        return widget(*args, key=key, **kwargs)
    uploads = slot["uploads"]
    multiple = kwargs.get("accept_multiple_files", False)
    # A fresh widget (including after clear) cannot be prefilled by Streamlit.
    # The saved byte copy remains the active input until replaced or removed.
    nonce_key = "_file_nonce_" + key
    nonce = st.session_state.setdefault(nonce_key, uuid4().hex)
    widget_key = "_file_widget_" + key + "_" + nonce
    def changed():
        selected = st.session_state.get(widget_key)
        if selected:
            files = selected if multiple else [selected]
            uploads[key] = [(f.name, f.getvalue(), getattr(f, "type", "")) for f in files]
        else:
            uploads.pop(key, None)
    raw = widget(*args, key=widget_key, on_change=changed, **kwargs)
    if raw:
        files = raw if multiple else [raw]
        uploads[key] = [(f.name, f.getvalue(), getattr(f, "type", "")) for f in files]
    elif key in uploads:
        st.caption("Restored upload: " + ", ".join(item[0] for item in uploads[key]))
        if st.button("Remove restored upload", key="_remove_" + key):
            uploads.pop(key, None)
            st.session_state.pop(nonce_key, None)
            st.rerun()
    recovered = [RecoveredFile(*item) for item in uploads.get(key, [])]
    return recovered if multiple else (recovered[0] if recovered else None)

def saved_editor(widget, data, *args, key, **kwargs):
    """Restore the actual edited table, not Streamlit's read-only editor delta."""
    slot = current()
    if slot is None:
        return widget(data, *args, key=key, **kwargs)
    # All GEOADJUST editors are pandas DataFrames. Include row/column contents,
    # order and types so an edit never applies to a different input table.
    source = sha256((data.to_json(orient="split", double_precision=15, default_handler=str) +
                     repr(data.dtypes.tolist())).encode()).hexdigest()
    cache = slot["editors"]
    marker = "_editor_base_" + key
    base_state = st.session_state.get(marker)
    if (base_state is None or base_state[0] != source or
            "_editor_widget_"+key+"_"+base_state[2] not in st.session_state):
        old = cache.get(key)
        base = old[1].copy() if old and old[0] == source else data.copy()
        base_state = (source, base, uuid4().hex)
        st.session_state[marker] = base_state
    _, base, nonce = base_state
    edited = widget(base, *args, key="_editor_widget_"+key+"_"+nonce, **kwargs)
    cache[key] = (source, edited.copy())
    return edited

def saved_choice(widget, *args, key=None, **kwargs):
    """Drop no-longer-valid choices after dependent options change."""
    if key is not None:
        options = kwargs.get("options", args[1] if len(args) > 1 else None)
        if options is not None and key in st.session_state:
            value = st.session_state[key]
            if isinstance(value, list):
                if any(item not in options for item in value):
                    forget(key)
            elif value is not None and value not in options:
                forget(key)
    return widget(*args, key=key, **kwargs)


def clear_module(module, records):
    if module == "tracking":
        return  # tracking records are not manually cleared in this release
    slot = current()
    if slot is None:
        return
    if records:
        if module == "gnss":
            from gnss_ui import discard_job
            discard_job(st.session_state.get("g3_sid") or slot["state"].get("g3_sid"))
        for key in set(slot["state"]) | set(slot["editors"]) | set(st.session_state.keys()):
            if module_for(key) == module:
                forget(key)
        for key in list(slot["uploads"]):
            if module_for(key) == module:
                slot["uploads"].pop(key)
                st.session_state.pop("_file_nonce_" + key, None)
        # Also rotate any uploader whose upload was already removed.
        for key in list(st.session_state.keys()):
            if key.startswith("_file_nonce_") and module_for(key[len("_file_nonce_"):]) == module:
                st.session_state.pop(key, None)
        if module == "tracking":
            auth = st.session_state["app_auth"]
            _, tracking, _ = registries()
            remove_tracking_records(tracking.get(auth["room_id"]), auth["username"])
            st.session_state["tracking_outputs_hidden"] = True
            for transient in ("_last_gps_sample", "_map_base_room", "_map_base_html", "show_leave_confirm"):
                st.session_state.pop(transient, None)
    else:
        forget(*RESULT_KEYS[module])
        if module == "tracking":
            forget("pb_target_select")
            st.session_state["tracking_outputs_hidden"] = True

def clear_controls(module):
    if module == "tracking":
        return
    col1, col2 = st.columns(2)
    with col1:
        if st.button("🗑️ Clear records / input data", key="_clear_records_"+module,
                     use_container_width=True):
            st.session_state["_confirm_clear_"+module] = True
    with col2:
        label = "Clear output" if module in ("tracking", "datum") else "Clear adjustment"
        if st.button("🧹 "+label, key="_clear_output_"+module, use_container_width=True):
            clear_module(module, False)
            checkpoint()
            st.rerun()
    if st.session_state.get("_confirm_clear_"+module):
        message = ("Clear your own GPS history, chat and tracking settings? Team members' records are retained."
                   if module == "tracking" else "Clear all saved input data and results for this module? This cannot be undone.")
        st.warning(message)
        a,b = st.columns(2)
        if a.button("Confirm clear records", key="_yes_clear_"+module, type="primary"):
            clear_module(module, True)
            st.session_state.pop("_confirm_clear_"+module, None)
            checkpoint()
            st.rerun()
        if b.button("Cancel", key="_no_clear_"+module):
            st.session_state.pop("_confirm_clear_"+module, None)
            st.rerun()
