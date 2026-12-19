import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import backup_local as backup
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"web-board"))
import progress_store as store


@unittest.skipUnless(os.name=="nt","Windows user-bound backup")
class BackupTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.var=self.root/"原始 数据"
        self.stage=self.root/"恢复"
        for d in ("board/progress/reports","config","evidence",".claims"):
            (self.var/d).mkdir(parents=True)
        self.report=self.var/"board/progress/reports"/(hashlib.sha256(b"R").hexdigest()+".json")
        board=self.var/"board"
        progress=board/"progress"
        paths=patch.multiple(store,VAR_ROOT=board,CONFIG_PATH=board/"roles.json",
            PROGRESS_ROOT=progress,REPORTS_ROOT=progress/"reports",
            STATE_PATH=progress/"current.json",LOCK_PATH=progress/".store.lock")
        paths.start()
        self.addCleanup(paths.stop)
        identity=dict(role="design",thread_id="local")
        store.CONFIG_PATH.write_text(json.dumps([identity]))
        self.payload=dict(identity,schema_version=1,report_id="R",reported_at="2026-12-17T00:00:00Z",
                          tasks=[dict(id="A",progress="checked")])
        store.submit_report(self.payload)
        (self.var/"config/board-bindings.json").write_text('{}')
        (self.var/".claims/secret").write_text("private")
        (self.var/"evidence/test.bin").write_bytes(b"private evidence"*80000)
        db=sqlite3.connect(self.var/backup.DB)
        self.addCleanup(db.close)
        self.source_db=db
        db.executescript("""pragma journal_mode=WAL;
            create table tasks(id);create table workflow_events(id);
            insert into tasks values('1');insert into workflow_events values('event');""")

    def test_round_trip(self):
        bundle=backup.create(self.var)
        for f in bundle.iterdir():
            self.assertNotIn(b"private evidence",f.read_bytes())
        info=backup.verify(bundle,self.stage)
        self.assertEqual((info['tasks'],info['workflow_events'],info['reports']),(1,1,1))
        self.assertEqual(backup.inventory(self.stage),backup.inventory(self.var))
        self.assertFalse((self.stage/".claims").exists())
        with self.assertRaises(FileExistsError):
            backup.verify(bundle,self.var)

    def test_hardlinked_source_is_not_exported(self):
        secret=self.var/".claims/secret"
        for name in ("evidence/attachment.bin","config/board-bindings.json","board/roles.json",backup.DB,backup.DB+"-wal",backup.DB+"-shm"):
            with self.subTest(name=name):
                link=self.root/"alias"
                source=self.var/name
                if name.startswith("evidence/"):
                    link,source=source,secret
                os.link(source,link)
                try:
                    with self.assertRaisesRegex(ValueError,"硬链接"):
                        backup.create(self.var)
                    self.assertFalse(list((self.var/"backups").glob("*")))
                    self.assertEqual(secret.read_text(),"private")
                finally:
                    if name==backup.DB+"-shm":
                        self.source_db.close()
                    link.unlink()
        self.assertEqual(backup.verify(backup.create(self.var))["tasks"],1)

    def test_corruption(self):
        bundle=backup.create(self.var)
        (bundle/"0").write_bytes(b"broken")
        with self.assertRaises((OSError,ValueError)):
            backup.verify(bundle,self.stage)
        self.assertFalse(self.stage.exists())

    def test_missing_manifest(self):
        with self.assertRaisesRegex(ValueError,"备份清单"):
            backup.verify(self.root)

    def test_missing_evidence_part_before_restore(self):
        bundle=backup.create(self.var)
        preview=backup.verify(bundle)
        manifest=json.loads(backup.protect((bundle/"manifest").read_bytes(),True))
        index=list(manifest["files"]).index("evidence/test.bin")
        (bundle/str(index)).unlink()
        before=backup.inventory(self.var)
        with patch.object(backup,"decode") as decode, patch.object(backup,"create") as create:
            with self.assertRaisesRegex(ValueError,f"交付证据或任务包分卷 {index}"):
                backup.recover(self.var,bundle,self.stage,preview["manifest_hash"])
            decode.assert_not_called()
            create.assert_not_called()
        self.assertFalse(self.stage.exists())
        self.assertEqual(before,backup.inventory(self.var))

    def test_missing_report(self):
        self.report.unlink()
        with self.assertRaisesRegex(ValueError,"Missing indexed report"):
            backup.create(self.var)

    def test_projection_mismatch(self):
        original=store.STATE_PATH.read_bytes()
        for change in [
            lambda s:s["tasks"]["local:A"]["acceptance"].update(state="已验收"),
            lambda s:s["tasks"]["local:A"].update(stale_in_latest_report=True),
            lambda s:s["reports"]["R"].update(role="different"),
            lambda s:s["tasks"].clear(),
        ]:
            state=json.loads(original)
            change(state)
            store.STATE_PATH.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError,"岗位"):
                backup.create(self.var)

    def test_review_and_retired_task(self):
        store.submit_report(dict(self.payload,report_id="review",source_class="board_review",
                                 tasks=[dict(id="A",reviewed_report_id="R")]))
        self.assertEqual(backup.verify(backup.create(self.var))["reports"],2)
        store.submit_report(dict(self.payload,report_id="second",reported_at="2026-12-17T02:00:00Z",
                                 tasks=[dict(id="B")]))
        self.assertEqual(backup.verify(backup.create(self.var),self.stage)["reports"],3)

    def test_legacy_bundle_has_valid_checksums_but_wrong_acceptance(self):
        state=json.loads(store.STATE_PATH.read_bytes())
        state["tasks"]["local:A"]["acceptance"]["evidence"]=["different"]
        store.STATE_PATH.write_text(json.dumps(state))
        # Emulate the previous writer. Encryption, checksums and extraction stay real.
        with patch.object(backup,"check_report_projection"):
            bundle=backup.create(self.var)
        with self.assertRaisesRegex(ValueError,"岗位任务与报告原件不一致"):
            backup.verify(bundle,self.stage)
        self.assertFalse(self.stage.exists())

    def test_changing_data(self):
        original=backup.encode
        def change(src,dst):
            original(src,dst)
            self.report.write_text("{}")
        with patch.object(backup,"encode",change),self.assertRaisesRegex(ValueError,"Source changed"):
            backup.create(self.var)

    def test_bad_paths(self):
        for name in ('../x','evidence/../y','evidence/a:b','C:/secrets','config/secret.json','evidence/.claims/x'):
            self.assertFalse(backup.allowed(name))

    def test_snapshot_memory_failure(self):
        original=backup.create(self.var)
        fingerprint=backup.verify(original)["manifest_hash"]
        with patch.object(backup,"isolate_snapshot",side_effect=MemoryError):
            with self.assertRaises(MemoryError):
                backup.recover(self.var,original,self.stage,fingerprint)
        self.assertFalse(self.stage.exists())
        self.assertEqual(list((self.var/"backups").iterdir()),[original])
        self.assertFalse(list(self.var.glob(".nai-backup-*")))
        self.assertEqual(backup.verify(original)["manifest_hash"],fingerprint)
        self.assertEqual(backup.verify(backup.create(self.var))["tasks"],1)

    def test_protected_recovery(self):
        old=backup.create(self.var)
        preview=backup.verify(old)
        with sqlite3.connect(self.var/backup.DB) as db:
            db.execute("insert into tasks values ('new')")
        db.close()
        result=backup.recover(self.var,old,self.stage,preview["manifest_hash"])
        self.assertEqual(backup.inspect_db(self.stage/backup.DB)["tasks"],1)
        self.assertEqual(backup.verify(Path(result["safety_backup"]))["tasks"],2)
        self.assertEqual(backup.verify(backup.create(self.var))["tasks"],2)

    def test_fails_closed_and_extracts_damaged_source(self):
        old=backup.create(self.var)
        fingerprint=backup.verify(old)["manifest_hash"]
        self.report.write_text('{}')
        with self.assertRaisesRegex(ValueError,"identity mismatch"):
            backup.recover(self.var,old,self.stage,fingerprint)
        self.assertFalse(self.stage.exists())
        self.assertEqual(self.report.read_text(),"{}")
        result=backup.recover(self.var,old,self.stage,fingerprint,extract_only=True)
        self.assertIsNone(result["safety_backup"])
        self.assertEqual(result["reports"],1)

    def test_preview_replaced_during_safety_backup(self):
        old=backup.create(self.var)
        fingerprint=backup.verify(old)["manifest_hash"]
        replacement=backup.create(self.var)
        def swap(var):
            (old/"manifest").write_bytes((replacement/"manifest").read_bytes())
            return replacement
        with patch.object(backup,"create",swap),self.assertRaisesRegex(ValueError,"重新预览"):
            backup.recover(self.var,old,self.stage,fingerprint)
        self.assertFalse(self.stage.exists())

    def test_role_index_reference(self):
        (self.var/"board/progress/current.json").write_text('{"reports":{"R":{}},"role_latest":{"role":"unknown"}}')
        with self.assertRaisesRegex(ValueError,"Unknown report"):
            backup.create(self.var)
    def test_preview_workspace(self):
        bundle=backup.create(self.var)
        locations=[]
        decode=backup.decode
        def observe(source,target):
            locations.append(target)
            decode(source,target)
        with patch.object(backup,"decode",side_effect=observe):
            info=backup.verify(bundle)
        self.assertEqual(info["config_files"],1)
        self.assertTrue(locations)
        self.assertFalse(any(f.is_relative_to(bundle.parent) or f.exists() for f in locations))

    def test_confirmation_and_destination(self):
        bundle=backup.create(self.var)
        external=self.root/"external"
        bundle.rename(external)
        fingerprint=backup.verify(external)["manifest_hash"]
        with patch.object(backup,"create") as create:
            for key in (None,"",fingerprint[:12],"0"*64):
                with self.assertRaises(ValueError):
                    backup.recover(self.var,external,self.stage,key)
            for dest in (external/"nested",self.var/"nested",self.root/"missing"/"child"):
                with self.assertRaises(ValueError):
                    backup.recover(self.var,external,dest,fingerprint)
            create.assert_not_called()
        self.assertFalse(self.stage.exists())
