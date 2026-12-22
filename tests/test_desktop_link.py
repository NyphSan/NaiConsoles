import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import desktop_link as link


class MarketTests(unittest.TestCase):
    def setUp(self):
        sandbox=tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root=Path(sandbox.name).resolve()
        plugin=Path("plugins")/link.PLUGIN
        for name in ("plugin.json","mcp.json","ui/icon.svg"):
            path=self.root/plugin/name
            path.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(link.setup.SOURCE/plugin/name,path)
        (self.root/"var").mkdir()
        self.market=self.root/"var"/("desktop-market-"+"a"*32)
        link.create_market(self.root,self.market,str(self.root/"runtime/python.exe"))

    def test_exact_market_only(self):
        self.assertTrue(link.retire_market(self.root,self.market))
        self.assertFalse(self.market.exists())
        self.assertTrue(link.retire_market(self.root,self.market))

    def test_keep_unknown_files(self):
        (self.market/"notes").write_bytes(b"user")
        self.assertFalse(link.retire_market(self.root,self.market))
        self.assertEqual((self.market/"notes").read_bytes(),b"user")
        self.assertTrue((self.market/"plugins"/link.PLUGIN/"mcp.json").is_file())

    def test_keep_modified_market(self):
        path=self.market/"plugins"/link.PLUGIN/"mcp.json"
        path.write_bytes(b"user")
        self.assertFalse(link.retire_market(self.root,self.market))
        self.assertEqual(path.read_bytes(),b"user")

    def test_keep_outside_market(self):
        moved=self.root/self.market.name
        self.market.rename(moved)
        self.assertFalse(link.retire_market(self.root,moved))
        self.assertTrue(moved.exists())

    def test_preview_registration_is_never_adopted(self):
        home=self.root/"temporary home"
        home.mkdir()
        config=home/"config.toml"
        other='[mcp_servers.unrelated]\ncommand="keep"\n'
        old='[plugins."nai-sidebar-preview@nai-preview-local"]\nenabled=true\n'
        service='[mcp_servers.control_console]\ncommand="legacy"\n'
        cache=home/"plugins/cache/nai-preview-local/nai-sidebar-preview/0.4.2/plugin.json"
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"legacy")
        with patch.dict(os.environ,{"CODEX_HOME":str(home)}), patch.object(link.setup,"verify"), \
                patch.object(link.shutil,"which",return_value="unused"), \
                patch.object(link.subprocess,"run",side_effect=AssertionError("unexpected CLI")):
            for source in (old,old.replace("true","false"),service,old+service):
                with self.subTest(source=source):
                    data=(other+source).encode("utf-8-sig")
                    config.write_bytes(data)
                    with self.assertRaisesRegex(link.setup.UserNotice,"已有同名"):
                        link.link(self.root,True)
                    link.link(self.root,False)
                    self.assertEqual(config.read_bytes(),data)
                    self.assertEqual(cache.read_bytes(),b"legacy")
                    self.assertEqual(list((self.root/"var").iterdir()),[self.market])

    def test_sidebar_only_refuses_existing_registrations(self):
        home = self.root/"isolated"
        home.mkdir()
        config = home/"config.toml"
        original = '[mcp_servers.control_console]\ncommand="keep"\n'
        collisions = (
            f'[plugins."{link.KEY}"]\nenabled=true\n',
            f'[plugins."{link.PLUGIN}@other"]\nenabled=false\n',
            f'[marketplaces.{link.MARKET}]\nsource_type="local"\nsource="other"\n',
            '[mcp_servers.nai_sidebar_preview]\ncommand="other"\n',
        )
        with patch.dict(os.environ,CODEX_HOME=str(home)), patch.object(link.setup,"verify"), \
                patch.object(link.shutil,"which",return_value="unused"), \
                patch.object(link.subprocess,"run",side_effect=AssertionError("unexpected CLI")):
            for collision in collisions:
                with self.subTest(collision=collision):
                    data = (original+collision).encode("utf-8-sig")
                    config.write_bytes(data)
                    with self.assertRaisesRegex(link.setup.UserNotice,"已有同名"):
                        link.link(self.root,True,sidebar_only=True)
                    link.link(self.root,False)
                    self.assertEqual(config.read_bytes(),data)
                    self.assertEqual(list((self.root/"var").iterdir()),[self.market])

    def test_sidebar_settings_are_bound_to_this_installation(self):
        folder = self.root/"plugins"/link.PLUGIN
        source = folder/"desktop.py"
        shutil.copyfile(link.setup.SOURCE/"plugins"/link.PLUGIN/"desktop.py",source)
        spec = importlib.util.spec_from_file_location("desktop",source)
        desktop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(desktop)
        (self.root/"web-board").mkdir()
        (self.root/"web-board/console_host.py").touch()
        db = self.root/"var/workflow.sqlite3"
        db.touch()
        receipt = self.root/"var/desktop-link.json"
        valid = dict(home=str(self.root),market=str(self.market),sidebar_only=True,port=18768)
        with patch.object(sys,"argv",["server.py","--sidebar-only"]), \
                patch.object(desktop,"control_settings",side_effect=AssertionError("read control_console")):
            for change in (dict(port=False),dict(port=65536),dict(port="80"),dict(port=0),
                           dict(market=str(self.root)),dict(server={}),dict(sidebar_only=False)):
                with self.subTest(change=change):
                    receipt.write_text(json.dumps(dict(valid,**change)))
                    with self.assertRaises(ValueError):
                        desktop.settings()
            receipt.write_text(json.dumps(valid))
            self.assertEqual(desktop.settings(),(self.root,18768))
            os.link(db,self.root/"external")
            with self.assertRaises(ValueError):
                desktop.settings()
            receipt.unlink()
            with self.assertRaises(OSError):
                desktop.settings()


@unittest.skipUnless(shutil.which("codex.exe"),"requires the Windows Codex CLI")
class SidebarCliTests(unittest.TestCase):
    def test_connect_repair_and_disconnect_preserve_existing_control_console(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base/"测试 安装"
            profile = base/"isolated codex"
            profile.mkdir()
            # The CLI only installs the manifest. No MCP server needs to be started.
            link.setup.package(link.setup.SOURCE,root)
            (root/"runtime").mkdir()
            (root/"runtime/python.exe").touch()
            link.setup.write(root/link.setup.MANIFEST,link.setup.describe(root))
            (root/"var").mkdir()
            (root/"var/workflow.sqlite3").touch()
            config = profile/"config.toml"
            config.write_text('[mcp_servers.control_console]\ncommand="existing.exe"\nargs=["--keep"]\n'
                              '[plugins."control-console@local"]\nenabled=true\n'
                              '[mcp_servers.other]\ncommand="other.exe"\nenabled=false\n')
            def read():
                return tomllib.loads(config.read_text(encoding="utf-8"))
            before = read()
            env = {k:v for k,v in os.environ.items() if k.upper() in
                   ("SYSTEMROOT","COMSPEC","TEMP","TMP","USERPROFILE","LOCALAPPDATA","APPDATA","PATHEXT","WINDIR")}
            env.update(CODEX_HOME=str(profile),PATH=str(Path(shutil.which("codex.exe")).parent)
                       +os.pathsep+str(Path(os.environ["SystemRoot"])/"System32"))
            def run(action,*flags,success=True):
                result = subprocess.run([sys.executable,"-B","-X","utf8",
                                         link.setup.SOURCE/"scripts/desktop_link.py",action,"--root",root,*flags],
                                        env=env,cwd=base,capture_output=True,timeout=100)
                self.assertEqual(result.returncode==0,success,result.stderr.decode("utf-8","replace"))
                self.assertEqual(read()["mcp_servers"],before["mcp_servers"])
                self.assertTrue(read()["plugins"]["control-console@local"]["enabled"])
            run("connect","--sidebar-only")
            receipt = root/"var/desktop-link.json"
            state = json.loads(receipt.read_bytes())
            self.assertEqual(set(state),{"home","market","port","sidebar_only"})
            self.assertIs(state["sidebar_only"],True)
            self.assertTrue(read()["plugins"][link.KEY]["enabled"])
            cache = profile/"plugins/cache"/link.MARKET/link.PLUGIN
            entry, = cache.glob("*/mcp.json")
            expected = entry.read_bytes()
            mcp = json.loads(expected)["mcpServers"]
            self.assertEqual(list(mcp),["nai_sidebar_preview"])
            self.assertEqual(mcp["nai_sidebar_preview"]["args"][-1],"--sidebar-only")
            run("connect",success=False)
            entry.unlink()
            run("connect","--sidebar-only")
            self.assertEqual(entry.read_bytes(),expected)
            self.assertEqual(json.loads(receipt.read_bytes()),state)
            run("disconnect")
            self.assertFalse(receipt.exists())
            self.assertFalse(Path(state["market"]).exists())
            self.assertNotIn(link.MARKET,read().get("marketplaces",{}))
            self.assertEqual(read()["plugins"],before["plugins"])
