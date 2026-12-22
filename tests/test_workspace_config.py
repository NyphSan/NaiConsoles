import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from workspace_config import combine


class HostTests(unittest.TestCase):
    def test_reuse_existing_service_and_state(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "workspace"
            source = root / "plugin" / ".mcp.json"
            source.parent.mkdir(parents=True)
            state = root / "test.sqlite3"
            state.touch()
            config = dict(command="python", cwd=root.as_posix(), args=[
                "-B", "$" + "{PLUGIN_ROOT}/server.py", "--project-root", str(root),
                "--state", "test.sqlite3", "--desktop-read-only"])
            raw = json.dumps(dict(mcpServers=dict(control_console=config))).encode()
            source.write_bytes(raw)
            ui = Path(__file__).resolve().parents[1]
            merged = combine(source, root, ui)["mcpServers"]
            self.assertEqual(set(merged), {"control_console", "nai_sidebar_preview"})
            self.assertEqual(merged["control_console"]["args"][1], "plugin/server.py")
            self.assertIn("--desktop-read-only", merged["control_console"]["args"])
            self.assertIn(state.as_posix(), merged["nai_sidebar_preview"]["args"])
            self.assertNotIn("--background-port", merged["nai_sidebar_preview"]["args"])
            enabled = combine(source, root, ui, 18080)["mcpServers"]
            self.assertEqual(enabled["control_console"], merged["control_console"])
            self.assertEqual(enabled["nai_sidebar_preview"]["args"][-2:], ["--background-port", "18080"])
            with self.assertRaises(ValueError):
                combine(source, root, ui, windows_task=True)
            self.assertEqual(combine(source, root, ui, 18080, True)["mcpServers"][
                "nai_sidebar_preview"]["args"][-1], "--windows-task")
            for port in (True, 0, -1, 65536):
                with self.assertRaises(ValueError):
                    combine(source, root, ui, port)
            self.assertEqual(source.read_bytes(), raw)
            with self.assertRaises(ValueError):
                combine(source, base, ui)
            config["args"].extend(["--state", "test.sqlite3"])
            source.write_text(json.dumps(dict(mcpServers=dict(control_console=config))))
            with self.assertRaises(ValueError):
                combine(source, root, ui)
