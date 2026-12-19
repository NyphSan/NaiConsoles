import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from task_project import assign
import console_host


class Projects(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name).resolve()
        self.var=root/"var"
        (self.var/"config").mkdir(parents=True)
        self.db=sqlite3.connect(self.var/"workflow.sqlite3")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE tasks(task_id,scope_version,package_generation,status,worker,updated_at,acceptor);
            INSERT INTO tasks VALUES ('A','v1',1,'running','one',2,'win:test'),('B','v1',1,'submitted','two',1,'win:test');
        """)
        owner=patch("new_task.owner",return_value="win:test")
        owner.start()
        self.addCleanup(owner.stop)
        base=patch.object(console_host,"HOME",root)
        base.start()
        self.addCleanup(base.stop)
        assign(self.var,'A','v1',1,'城市样区')

    def test_combo(self):
        d=console_host.snapshot(project="城市样区",worker="one",q="A",status="running")
        self.assertEqual(d["projects"],{"城市样区":1,"未关联":1})
        self.assertEqual(d["matched"],1)
        self.assertEqual(console_host.snapshot(project="未关联")["tasks"][0]["task_id"],"B")
        self.assertEqual(console_host.snapshot(project="城市样区",worker="two")["matched"],0)

    def test_revision(self):
        self.db.execute("UPDATE tasks SET package_generation=2")
        self.db.commit()
        self.assertEqual(console_host.snapshot()["projects"],{"未关联":2})
        with self.assertRaises(ValueError):
            assign(self.var,'A','v1',1,'old')

    def test_change(self):
        with self.assertRaises(ValueError):
            assign(self.var,'A','v1',1,'other')
        assign(self.var,'A','v1',1,'other','城市样区')
        assign(self.var,'A','v1',1,None,'other')
        self.assertEqual(console_host.snapshot()["projects"],{"未关联":2})

    def test_registry_missing_vs_denied(self):
        path=self.var/"config/task-projects.json"
        original=Path.lstat
        def denied(item):
            if item==path:
                raise PermissionError("registry")
            return original(item)
        with patch.object(Path,"lstat",denied):
            data=console_host.snapshot(project="未关联")
            self.assertTrue(data["project_issue"])
            self.assertEqual(data["matched"],0)
        path.write_text('{"version":true,"bindings":[]}')
        self.assertTrue(console_host.snapshot(project="未关联")["project_issue"])
        path.unlink()
        data=console_host.snapshot(project="未关联")
        self.assertFalse(data["project_issue"])
        self.assertEqual(data["matched"],2)

    def test_bad_config(self):
        (self.var/"config/task-projects.json").write_text("{")
        d=console_host.snapshot()
        self.assertTrue(d["project_issue"])
        self.assertEqual(d["matched"],2)
        self.assertEqual(d["projects"],{})
        for project in ("未关联","城市样区"):
            scoped=console_host.snapshot(project=project)
            self.assertTrue(scoped["project_issue"])
            self.assertEqual(scoped["matched"],0)
            self.assertEqual(scoped["tasks"],[])
            self.assertEqual(scoped["focus"],[])
            self.assertEqual(scoped["distribution"],{})
            self.assertFalse(scoped["has_more"])

    def test_different_owner_cannot_reassign(self):
        target=self.var/"config/task-projects.json"
        before=target.read_bytes()
        with patch("new_task.owner",return_value="win:different"):
            with self.assertRaises(PermissionError):
                assign(self.var,"A","v1",1,"other","城市样区")
        self.assertEqual(target.read_bytes(),before)
