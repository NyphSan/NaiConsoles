import shutil
import sys
import tempfile
import unittest
from pathlib import Path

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
        import os
        from unittest.mock import patch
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
