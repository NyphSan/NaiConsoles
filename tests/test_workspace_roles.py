import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from workspace_roles import read_board


class WorkspaceRolesTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name).resolve() / "board"
        self.roster = self.root / "roles.json"
        self.current = self.root / "progress" / "current.json"
        self.current.parent.mkdir(parents=True)
        self.roles = [{"role": name, "thread_id": "shared", "cwd": "PRIVATE"}
                      for name in ("alpha", "beta", "idle")]
        self.state = {
            "schema_version": 1,
            "role_latest": {"shared:alpha": "a", "shared:beta": "b"},
            "reports": {key: dict(self.roles[i], reported_at="2025-01-01T00:00:00Z",
                                  coverage_note="PRIVATE") for i, key in enumerate("ab")},
            "tasks": {
                "shared:z": dict(self.roles[0], id="z", stale_in_latest_report=True),
                "shared:a": dict(self.roles[0], id="a", package_generation=2,
                                 scope_version="v2", evidence=["PRIVATE"]),
                "shared:b": dict(self.roles[1], id="b", text="PRIVATE"),
                "old:a": dict(role="alpha", thread_id="old", id="a"),
                "shared:c": dict(role="retired", thread_id="shared", id="c"),
            },
        }
        self.save()

    def save(self):
        self.roster.write_text(json.dumps(self.roles), encoding="utf-8-sig")
        self.current.write_text(json.dumps(self.state), encoding="utf-8")

    def test_projection_uses_identity_pair_and_minimal_fields(self):
        def snapshot():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in self.root.rglob("*") if p.is_file()}
        original = snapshot()
        roles, progress = read_board(self.root)
        self.assertEqual(snapshot(), original)
        self.assertNotIn("PRIVATE", json.dumps([roles, progress]))
        self.assertEqual([r["role"] for r in roles], ["alpha", "beta", "idle"])
        first, second = progress["progress_cards"]
        self.assertEqual(first["tasks"], [
            dict(id="a", package_generation=2, scope_version="v2", stale_in_latest_report=False),
            dict(id="z", stale_in_latest_report=True)])
        self.assertEqual(second["tasks"], [dict(id="b", stale_in_latest_report=False)])
        self.assertEqual(progress["historical_records"], [{}, {}])

    def test_missing_and_corrupt_files(self):
        for file in (self.roster, self.current):
            file.unlink()
            with self.assertRaises(OSError):
                read_board(self.root)
            for bad in (b"{", b"null", b'{"a":1,"a":2}', b"\xff"):
                file.write_bytes(bad)
                with self.assertRaises(ValueError):
                    read_board(self.root)
            self.save()

    def test_bad_shape_or_mismatched_identity(self):
        for target, key, bad in (
            (self.state, "schema_version", True),
            (self.state, "tasks", []),
            (self.state["role_latest"], "shared:beta", "a"),
            (self.state["reports"]["a"], "reported_at", "not-a-timestamp"),
            (self.state["tasks"]["shared:a"], "package_generation", True),
            (self.state["tasks"]["shared:z"], "stale_in_latest_report", "false"),
        ):
            original, target[key] = target[key], bad
            self.save()
            with self.assertRaises(ValueError):
                read_board(self.root)
            target[key] = original
        self.roles.append(self.roles[0])
        self.save()
        with self.assertRaises(ValueError):
            read_board(self.root)

    def test_parent_hop_or_hardlinked_file(self):
        with self.assertRaises(ValueError):
            read_board(self.root / "progress" / "..")
        alias = self.root.parent / "alias"
        os.link(self.roster, alias)
        with self.assertRaises(ValueError):
            read_board(self.root)

    def test_directory_link_at_root_or_inside(self):
        def link(source, dest):
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(source), str(dest))
            else:
                dest.symlink_to(source, target_is_directory=True)
        alias = self.root.parent / "alias"
        link(self.root, alias)
        with self.assertRaises(ValueError):
            read_board(alias)
        original = self.current.parent.rename(self.root.parent / "other")
        link(original, self.current.parent)
        with self.assertRaises(ValueError):
            read_board(self.root)

    def test_in_root_symbolic_file_link(self):
        original = self.roster.rename(self.root / "copy")
        try:
            self.roster.symlink_to(original)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            self.skipTest("This account cannot create symbolic file links")
        with self.assertRaises(ValueError):
            read_board(self.root)

    def test_symbolic_mode_and_file_reparse_attribute(self):
        lstat = Path.lstat
        for info in (SimpleNamespace(st_mode=stat.S_IFLNK, st_nlink=1),
                     SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=1,
                                     st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            def substitute(path):
                return info if path == self.roster else lstat(path)
            with patch.object(Path, "lstat", substitute), patch.object(Path, "open") as opened:
                with self.assertRaises(ValueError):
                    read_board(self.root)
                opened.assert_not_called()

    def test_substituted_handle_rejected_before_read(self):
        other = self.root.parent / "other"
        other.write_bytes(self.roster.read_bytes())
        with other.open("rb") as stream, patch.object(Path, "open", return_value=stream):
            with self.assertRaises(ValueError):
                read_board(self.root)


if __name__ == "__main__":
    unittest.main()
