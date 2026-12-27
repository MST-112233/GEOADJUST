"""Offline regression checks for session-state logic (no server required)."""
import importlib.util
import sys
import types
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
class FakeState(dict):
    pass

class FakeStreamlit(types.ModuleType):
    def __init__(self):
        super().__init__("streamlit")
        self.session_state = FakeState()
    def cache_resource(self, func):
        value = func()
        return lambda: value
    def caption(self, *a, **k):
        pass
    def button(self, *a, **k):
        return False

fake = FakeStreamlit()
spec = importlib.util.spec_from_file_location("workspace_state_test", ROOT / "workspace_state.py")
m = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"streamlit": fake}):
    spec.loader.exec_module(m)

class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.rooms, self.tracking, _ = m.registries()
        self.rooms.clear()
        self.tracking.clear()
        fake.session_state.clear()
        self.user = m.new_workspace()
        self.other = m.new_workspace()
        self.rooms["r"] = {"password":"p", "users":{"alice":self.user,"bob":self.other}}
        self.auth = {"logged_in":True,"room_id":"r","username":"alice","token":self.user["token"]}
        fake.session_state["app_auth"] = self.auth.copy()

    def test_recovery_and_isolation(self):
        fake.session_state.update(manual_records=[{"From":"BM","To":"P1"}], results_1d={"height":1},
            tr2_result=(1, {"x": 2}), g3_adjusted=(1,2,3,4),
            gdts_results={"test":(pd.DataFrame({"X":[1]}),"name")})
        m.checkpoint()
        fake.session_state.clear()
        fake.session_state["app_auth"] = self.auth.copy()
        m.recover(m.current())
        self.assertEqual(fake.session_state["manual_records"][0]["To"], "P1")
        self.assertIn("gdts_results", fake.session_state)
        fake.session_state["manual_records"][0]["To"] = "changed"
        self.assertEqual(self.user["state"]["manual_records"][0]["To"], "P1")
        self.assertEqual(self.other["state"], {})

    def test_clear_adjustment_only_all_calculation_modules(self):
        pairs = [("1d","manual_records","results_1d"),("2d","tr2_pname","tr2_result"),
                 ("gnss","g3_processed","g3_adjusted"),("datum","trans_region","gdts_results")]
        for module, inp, out in pairs:
            fake.session_state[inp] = "input"
            fake.session_state[out] = "result"
            m.checkpoint()
            m.clear_module(module, False)
            m.checkpoint()
            m.recover(self.user)
            self.assertIn(inp, fake.session_state)
            self.assertNotIn(out, fake.session_state)
            self.assertNotIn(out, self.user["state"])

    def test_clear_records_no_resurrection(self):
        fake.session_state.update(lev_draft_to="A", manual_records=[1], results_1d=[2], tr2_result=[3])
        self.user["uploads"]["1d_file_uploader"] = [("a.csv",b"a,b","text/csv")]
        self.user["editors"]["lev_records_editor"] = ("sig", pd.DataFrame({"A":[1]}))
        m.checkpoint()
        m.clear_module("1d", True)
        m.recover(self.user)
        self.assertNotIn("manual_records", fake.session_state)
        self.assertNotIn("results_1d",fake.session_state)
        self.assertIn("tr2_result",fake.session_state)
        self.assertFalse(self.user["uploads"])
        self.assertFalse(self.user["editors"])

    def test_transient_buttons_not_saved(self):
        fake.session_state.update(g3_run=True, g3_adjust=True, tr2_run=True, g3_report_zip=True, g3_run_min=True)
        m.checkpoint()
        self.assertEqual(self.user["state"], {"g3_run_min":True})

    def test_upload_after_refresh(self):
        f = m.RecoveredFile("sample.csv", b"From,To\nA,B", "text/csv")
        m.saved_uploader(lambda *a, **k: f, "File", key="g3_baseline")
        fake.session_state.clear()
        fake.session_state["app_auth"] = self.auth.copy()
        restored = m.saved_uploader(lambda *a, **k: None, "File", key="g3_baseline")
        self.assertEqual(restored.name, "sample.csv")
        self.assertEqual(restored.read(), b"From,To\nA,B")

    def test_editor_after_refresh(self):
        base = pd.DataFrame({"Station":["A"], "Height":[10.]})
        def edit(data, **kwargs):
            result = data.copy()
            result.loc[0,"Height"] = 99.
            fake.session_state[kwargs["key"]] = {}
            return result
        m.saved_editor(edit,base,key="g3_controls")
        fake.session_state.clear()
        fake.session_state["app_auth"] = self.auth.copy()
        restored = m.saved_editor(lambda data, **kw:data, base, key="g3_controls")
        self.assertEqual(restored.loc[0,"Height"],99.)
        changed = base.copy()
        changed.loc[0,"Height"] = 11.
        returned = m.saved_editor(lambda data, **kw:data, changed, key="g3_controls")
        self.assertEqual(returned.loc[0,"Height"],11.)

    def test_logout_recovery_and_expiration(self):
        fake.session_state["manual_records"] = [1]
        m.logout()
        self.assertFalse(fake.session_state)
        self.assertEqual(self.user["state"]["manual_records"], [1])
        fake.session_state["app_auth"] = self.auth.copy()
        self.assertIsNone(m.current()) # previous browser token cannot write
        fake.session_state["app_auth"]["token"] = self.user["token"]
        self.assertIs(m.current(), self.user)
        self.user["last_active"] = m.now() - timedelta(hours=2,seconds=1)
        self.assertIsNone(m.current())
        with patch.dict(sys.modules, {"gnss_ui":types.SimpleNamespace(discard_job=lambda sid:None)}):
            m.purge_expired()
        self.assertNotIn("alice",self.rooms["r"]["users"])
        self.assertIn("bob",self.rooms["r"]["users"])

    def test_tracking_manual_clear_disabled(self):
        self.tracking["r"]={"tracks":{"alice":[1],"bob":[2]},"locations":{"alice":1,"bob":2},
          "unified_log":[{"User_ID":"alice"},{"User_ID":"bob"}],"members":{"alice":{},"bob":{}}}
        m.clear_module("tracking",False)
        self.assertEqual(self.tracking["r"]["tracks"]["alice"],[1])
        m.clear_module("tracking",True)
        self.assertEqual(self.tracking["r"]["tracks"]["alice"],[1])
        self.assertEqual(self.tracking["r"]["tracks"]["bob"],[2])
        self.assertEqual(self.tracking["r"]["unified_log"],[{"User_ID":"alice"},{"User_ID":"bob"}])

if __name__ == "__main__":
    unittest.main()
