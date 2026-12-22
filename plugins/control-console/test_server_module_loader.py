import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from server import _load_module


class ServerModuleLoaderTests(unittest.TestCase):
    def test_dynamic_module_is_registered_before_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "decorated_module.py"
            path.write_text(
                "from dataclasses import dataclass\n"
                "@dataclass\n"
                "class Config:\n"
                "    enabled: bool = True\n",
                encoding="utf-8",
            )
            module = _load_module("control_console_loader_test", path)
            self.assertIn("control_console_loader_test", sys.modules)
            self.assertTrue(module.Config().enabled)
            del sys.modules["control_console_loader_test"]


if __name__ == "__main__":
    unittest.main()
