import json
from pathlib import Path
import tempfile
import unittest
from depyore.cli import scan

class ScanTests(unittest.TestCase):
    def test_mixed_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"app.py").write_text("import sys, PIL, missinglib, helper")
            (root/"helper.py").touch()
            (root/"requirements.txt").write_text("Pillow>=8")
            (root/".python-version").write_text("3.8")
            (root/"package.json").write_text(json.dumps({"dependencies":{"left-pad":"1.3.0"}}))
            (root/"app.js").write_text("require('node:fs'); require('left-pad'); require('other')")
            info=scan(root,"2021-12-31")
            self.assertEqual(info["missing_import_candidates"],["missinglib"])
            self.assertEqual(info["node_import_candidates"],["other"])
            self.assertEqual(info["python"],"3.8")
