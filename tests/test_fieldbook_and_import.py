import unittest
import importlib.util
import pandas as pd
import numpy as np
from network_2d import solve_fieldbook, format_ddd_mmss, angle
from traverse_ui import make_pdf
from network_3d import COLS, adjust_3d_network
from gnss_reports import adjustment_artifacts
from gnss_sessions import to_xyz

class FieldbookTests(unittest.TestCase):
    def test_decimal_bearing(self):
        raw = pd.DataFrame([["A","B",90.25,100],["B","C",0.125,100],["C","D",270.25,100],["D","A",180.125,100]],
                           columns=["FROM","TO","Bearing","Distance"])
        r=solve_fieldbook(raw,(1000,1000),None,"A","A","bearing","Decimal degrees")
        self.assertLess(r["misclosure"],1e-8)
        self.assertTrue(make_pdf(r,{"name":"DD test"}).startswith(b"%PDF"))
    def test_closed_angles(self):
        raw=pd.DataFrame([["A","D","B",90,100],["B","A","C",90,100],["C","B","D",90,100],["D","C","A",90,100]],
                         columns=["AT","FROM","TO","Angle","Distance"])
        r=solve_fieldbook(raw,(1000,1000),None,"A","A","angle","Decimal degrees",90,True)
        self.assertAlmostEqual(r["angular_error"],0)
        self.assertLess(r["misclosure"],1e-8)
        self.assertTrue(make_pdf(r,{"name":"closed"}).startswith(b"%PDF"))
    def test_link_angles(self):
        raw=pd.DataFrame([["A","BS","B",90,100],["B","A","E",90,100],["E","B","FS",180.03,None]],
                         columns=["AT","FROM","TO","Angle","Distance"])
        r=solve_fieldbook(raw,(1000,1000),(1100,1100),"A","E","angle","Decimal degrees",0,True,0)
        self.assertAlmostEqual(r["angular_error"],.03,places=8)
        self.assertAlmostEqual(r["angular_correction"],-.01,places=8)
        self.assertLess(r["remaining"],1e-8)
        self.assertTrue(make_pdf(r,{"name":"link"}).startswith(b"%PDF"))
        with self.assertRaises(ValueError):
            solve_fieldbook(raw,(1000,1000),(1100,1100),"A","WRONG","angle","Decimal degrees",0,True,0)
    def test_dms_roundtrip(self):
        for v in [0,90.258333333,120.999999,359.9999]:
            self.assertAlmostEqual(angle(format_ddd_mmss(v)),v,places=5)

class GNSSImportTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("pyproj"), "pyproj unavailable in this environment")
    def test_direct_report(self):
        xyz=to_xyz(1.5,103.7,20)
        df=pd.DataFrame([["A","B",100.,200.,10.,.0001,0.,0.,.0001,0.,.0001],
                         ["A","B",100.01,200.,10.,.0001,0.,0.,.0001,0.,.0001]],columns=COLS)
        r=adjust_3d_network(df,{"A":xyz},include_loops=False)
        self.assertTrue(r["loops"].empty)
        controls=pd.DataFrame({"Station":["A","B"],"Fixed":[True,False],"Latitude":[1.5,np.nan],"Longitude":[103.7,np.nan],"Height":[20,np.nan]})
        art=adjustment_artifacts({"Project":"Test"},r,df,controls,"Known controls",None,include_loops=False)
        self.assertIn("pdf",art["files"],art["errors"])
        self.assertIn("csv",art["files"],art["errors"])
        self.assertTrue(art["files"]["pdf"].startswith(b"%PDF"))
        self.assertNotIn(b"Loop closures",art["files"]["csv"])
if __name__=="__main__":unittest.main()
