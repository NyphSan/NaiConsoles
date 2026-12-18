"""The desktop MCP must fail closed without creating state at startup."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

BASE=Path(__file__).resolve().parents[1]


class DesktopQueryEntry(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()/"安装 目录"
        (self.root/"var").mkdir(parents=True)
        for folder in ("plugins/control-console","web-board"):
            shutil.copytree(BASE/folder,self.root/folder,ignore=shutil.ignore_patterns("__pycache__","tests","examples"))
        self.state=self.root/"var/workflow.sqlite3"

    def launch(self,state,root=None):
        call={"id":1,"jsonrpc":"2.0","method":"tools/list"}
        return subprocess.run([sys.executable,"-B","-X","utf8",str(self.root/"plugins/control-console/server.py"),
                               "--desktop-read-only","--state",str(state),"--project-root",str(root or self.root)],
                              input=json.dumps(call).encode()+b"\n",capture_output=True,cwd=self.root,timeout=10)

    def test_missing_database(self):
        result=self.launch(self.state)
        self.assertEqual(result.returncode,2)
        self.assertIn(b"startup_configuration_invalid",result.stderr)
        self.assertFalse(self.state.exists())

    def test_wrong_database_and_root(self):
        self.state.touch()
        other=self.root/"var/other.sqlite3"
        other.write_bytes(b"unchanged")
        self.assertEqual(self.launch(other).returncode,2)
        self.assertEqual(self.launch(self.state,self.root.parent).returncode,2)
        self.assertEqual(other.read_bytes(),b"unchanged")
        self.assertEqual(self.state.stat().st_size,0)

    def test_explicit_query_mode_without_manifest(self):
        self.state.touch()
        result=self.launch(self.state)
        self.assertEqual(result.returncode,0,result.stderr)
        tools=json.loads(result.stdout)["result"]["tools"]
        self.assertEqual({t["name"] for t in tools},{"workflow_status","workflow_list"})
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))
        self.assertEqual(self.state.stat().st_size,0)
