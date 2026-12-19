import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import windows_setup as setup


class MigrationRenameTests(unittest.TestCase):
    def test_probe_lock_and_destination_race(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp)
            src,dst=base/"app",base/"新工作库"
            src.mkdir()
            busy=PermissionError("busy")
            busy.winerror=5
            rename=Path.rename
            attempts=[]
            def transient(path,target):
                attempts.append(path)
                if len(attempts)==1:
                    raise busy
                return rename(path,target)
            with patch.object(Path,"rename",transient),patch.object(setup.time,"sleep") as delay:
                setup.move_program_file(src,dst,migrating=True)
                delay.assert_called_once()
            self.assertTrue(dst.is_dir())
            src.mkdir()
            (dst/"keep").write_bytes(b"existing")
            with patch.object(Path,"rename",side_effect=busy),patch.object(setup.time,"sleep") as delay:
                with self.assertRaises(PermissionError):
                    setup.move_program_file(src,dst,migrating=True)
                delay.assert_not_called()
            self.assertEqual((dst/"keep").read_bytes(),b"existing")


class InstallTests(unittest.TestCase):
    def setUp(self):
        sandbox=tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        base=Path(sandbox.name).resolve()
        self.source=base/"发行包"
        self.root=base/"安装 中文"
        setup.package(setup.SOURCE,self.source)
        self.assertFalse((self.source/"var").exists())
        self.assertEqual(len(list(self.source.rglob("*.sqlite3"))),0)
        self.run_action()
        self.db=self.root/"var/workflow.sqlite3"
        conn=sqlite3.connect(self.db)
        try:
            conn.execute("create table user_check(value text)")
            conn.execute("insert into user_check values('preserve')")
            conn.commit()
        finally:
            conn.close()
        self.digest=setup.sha(self.db)
        self.original=setup.verify(self.root)
        self.extra=self.root/"scripts/personal.txt"
        self.extra.write_text("keep")
        self.roles=self.root/"var/board/roles.json"
        self.roles.write_text('[{"role":"unchanged"}]')

    def run_action(self,action="install"):
        return setup.deploy(self.source,self.root,action)

    def confirmed_install(self,root,accept):
        with patch.object(setup,"SOURCE",self.source),patch.object(
                sys,"argv",["windows_setup.py","install","--confirm","--root",str(root)]),patch(
                "tkinter.messagebox.askyesno",return_value=accept) as ask:
            setup.main()
        return ask.call_args.args[1]

    def test_initial_install_confirmation(self):
        root=self.root.parent/"初装确认"
        message=self.confirmed_install(root,True)
        self.assertIn("本机桌面版：无受管版本（新目录）",message)
        self.assertRegex(message,r"目标桌面版：[^\n]+（构建 [0-9a-f]{12}）")
        self.assertNotIn("升级提示",message)
        self.assertEqual(setup.verify(root),setup.verify(self.source))
        self.assertTrue((root/"var/workflow.sqlite3").is_file())

    def test_legacy_upgrade_confirmation_and_cancel(self):
        import shutil
        legacy=self.source.parent/"旧版确认"
        shutil.copytree(self.source,legacy)
        for name in setup.RETIRED:
            (legacy/name).write_bytes(b"legacy")
        setup.write(legacy/setup.MANIFEST,setup.describe(legacy,setup.LEGACY_FILES))
        setup.deploy(legacy,self.root,"install")
        old=setup.verify(self.root)
        old_label,_=setup.release_identity(self.root)
        target_label,target_verified=setup.release_identity(self.source)
        self.assertEqual(old["version"],target_verified["version"])
        self.assertNotEqual(old_label,target_label)
        old_db=setup.sha(self.db)

        cancelled=self.confirmed_install(self.root,False)
        self.assertIn("升级提示",cancelled)
        self.assertIn("web-board/board_runner.py",cancelled)
        self.assertIn("web-board/board_task_recovery.py",cancelled)
        self.assertIn("计划任务",cancelled)
        self.assertEqual(setup.verify(self.root),old)
        self.assertTrue((self.root/"web-board/board_runner.py").is_file())
        self.assertEqual(setup.sha(self.db),old_db)

        accepted=self.confirmed_install(self.root,True)
        self.assertIn("本机桌面版：",accepted)
        self.assertIn("目标桌面版：",accepted)
        self.assertIn("构建",accepted)
        self.assertEqual(setup.verify(self.root),setup.verify(self.source))
        for name in setup.RETIRED:
            self.assertFalse((self.root/name).exists(),name)
        self.assertEqual(setup.sha(self.db),old_db)

    def test_legacy_transition(self):
        import shutil
        legacy=self.source.parent/"legacy"
        shutil.copytree(self.source,legacy)
        for name in setup.RETIRED:
            self.assertFalse((self.source/name).exists())
            (legacy/name).write_bytes(b"legacy")
        setup.write(legacy/setup.MANIFEST,setup.describe(legacy,setup.LEGACY_FILES))
        setup.deploy(legacy,self.root,"install")
        self.run_action()
        for name in setup.RETIRED:
            self.assertFalse((self.root/name).exists())
        private=self.root/"web-board/board_runner.py"
        private.write_bytes(b"personal")
        with self.assertRaises(ValueError):
            self.run_action("rollback")
        self.assertEqual(private.read_bytes(),b"personal")
        self.assertEqual(setup.verify(self.root),self.original)
        private.unlink()
        self.run_action("rollback")
        self.assertEqual(setup.verify(self.root),setup.verify(legacy))
        self.assertEqual(setup.sha(self.db),self.digest)
        with self.assertRaises(ValueError):
            setup.managed_files({"files":dict(self.original["files"],extra="x")})

    def test_quick_start_matches_package(self):
        plain=(self.source/"使用说明.txt").read_text(encoding="utf-8-sig")
        self.assertIn(self.original["version"],plain.splitlines()[0])
        self.assertIn("需要 Python",plain)
        bundled=setup.user_guide("1.2.3",True)
        self.assertIn("1.2.3",bundled.splitlines()[0])
        self.assertIn("无需另装 Python",bundled)
        self.assertNotIn("需要 Python",bundled)
        for name in ("Migrate.cmd","Connect.cmd","Disconnect.cmd"):
            self.assertNotIn(name,plain)
            self.assertIn(name,bundled)
        for path in self.source.glob("*.cmd"):
            self.assertIn(path.name,plain)

    def test_manual_matches_native_controls(self):
        manual=(self.source/"docs/desktop.md").read_text(encoding="utf8")
        native=(self.source/"scripts/manage_console.py").read_text(encoding="utf8")
        for label in ("创建备份","校验与预览","备份后隔离恢复","仅解包到新目录","调整项目"):
            self.assertIn("「"+label+"」",manual)
            self.assertIn('"'+label+'"',native)
        self.assertNotIn("tests/",manual)
        self.assertFalse((self.source/"docs/desktop-development.md").exists())

    def modify_package(self):
        with (self.source/"docs/desktop.md").open("a",encoding="utf-8") as out:
            out.write("synthetic update")
        setup.write(self.source/setup.MANIFEST,setup.describe(self.source))

    def assert_preserved(self):
        self.assertEqual(self.digest,setup.sha(self.db))
        self.assertEqual(self.roles.read_text(),'[{"role":"unchanged"}]')
        self.assertEqual(self.extra.read_text(),"keep")

    def test_concurrent_maintenance(self):
        self.modify_package()
        self.run_action()
        current=setup.verify(self.root)
        pointer=self.root/".nai-history/previous.json"
        before=pointer.read_bytes()
        script="""import sys
from pathlib import Path
from windows_setup import maintenance_lock
with maintenance_lock(Path(sys.argv[1])):
    print('ready',flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable,"-B","-c",script,str(self.root)],
                              cwd=Path(setup.__file__).parent,stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(),"ready")
                for action in ("install","rollback","uninstall"):
                    with self.assertRaisesRegex(RuntimeError,"独占安装目录"):
                        self.run_action(action)
                self.assertEqual(current,setup.verify(self.root))
                self.assertEqual(before,pointer.read_bytes())
                self.assert_preserved()
            finally:
                child.kill()
                child.wait(timeout=10)
        self.run_action("rollback")
        self.assertEqual(self.original,setup.verify(self.root))
        self.assert_preserved()

    def interrupt_switch(self,action,point):
        script="""import os,sys
from pathlib import Path
import windows_setup as s
source,root=map(Path,sys.argv[1:3])
move=s.move_program_file
def interrupt(src,dst,**kwargs):
    move(src,dst,**kwargs)
    if (sys.argv[4]=='out' and src==root/s.FILES[0]) or dst==root/sys.argv[4]:
        os._exit(71)
s.move_program_file=interrupt
s.deploy(source,root,sys.argv[3])
"""
        proc=subprocess.run([sys.executable,"-B","-c",script,str(self.source),str(self.root),action,point],
                            cwd=Path(setup.__file__).parent,timeout=45)
        self.assertEqual(proc.returncode,71)
        self.assertTrue((self.root/".nai-history/pending.json").exists())

    def test_interrupted_folder_picker(self):
        default=self.root.parent/"default"
        self.modify_package()
        self.interrupt_switch("install",setup.FILES[1])
        self.assertFalse((self.root/setup.MANIFEST).exists())
        with patch("tkinter.messagebox.askyesnocancel",return_value=False), patch(
                "tkinter.filedialog.askdirectory",return_value=str(self.root)) as pick:
            selected=setup.choose_installation(default,"install")
            self.assertEqual(selected,self.root)
            self.assertIn("已恢复",setup.deploy(self.source,selected,"install"))
            self.assertEqual(setup.verify(selected),self.original)
            self.assert_preserved()
            for invalid in (self.source,self.root.parent):
                pick.return_value=str(invalid)
                with self.assertRaises(ValueError):
                    setup.choose_installation(default,"install")

    def test_interrupted_reinstall(self):
        self.run_action("uninstall")
        marker=self.root/"var/desktop-release.json"
        before=marker.read_bytes()
        self.interrupt_switch("install",setup.FILES[1])
        self.assertIn("请重新安装",self.run_action())
        self.assertEqual(marker.read_bytes(),before)
        self.assert_preserved()
        self.interrupt_switch("install","var/desktop-release.json")
        self.assertIn("安装已完成",self.run_action("uninstall"))
        self.assertEqual(self.original,setup.verify(self.root))
        self.assert_preserved()

    def test_interrupted_switch(self):
        self.modify_package()
        marker=self.root/"var/desktop-release.json"
        before=marker.read_bytes()
        for action,point in (("uninstall","out"),("install",setup.FILES[2]),("install","var/desktop-release.json")):
            self.interrupt_switch(action,point)
            self.assertIn("已恢复",self.run_action("uninstall"))
            self.assertEqual(self.original,setup.verify(self.root))
            self.assertEqual(before,marker.read_bytes())
            self.assert_preserved()
        self.interrupt_switch("install",".nai-history/previous.json")
        self.assertIn("已提交",self.run_action("rollback"))
        current=setup.verify(self.source)
        self.assertEqual(current,setup.verify(self.root))
        self.interrupt_switch("rollback","var/desktop-release.json")
        self.assertIn("已恢复",self.run_action())
        self.assertEqual(current,setup.verify(self.root))
        self.run_action("rollback")
        self.assertEqual(self.original,setup.verify(self.root))
        self.assert_preserved()

    def test_interrupted_local_change(self):
        self.modify_package()
        self.interrupt_switch("install",setup.FILES[2])
        changed=self.root/setup.FILES[0]
        changed.write_bytes(b"personal edits")
        with self.assertRaisesRegex(ValueError,"本地改动"):
            self.run_action()
        self.assertEqual(changed.read_bytes(),b"personal edits")
        self.assert_preserved()

    def test_runtime_directory_denied(self):
        for base in (self.root,self.source):
            (base/"runtime").mkdir()
            (base/"runtime/python.exe").write_bytes(b"stub")
            setup.write(base/setup.MANIFEST,setup.describe(base))
        self.modify_package()
        old=setup.verify(self.root)
        rename=Path.rename
        attempts=[]
        def blocked(src,dst):
            if dst==self.root/"runtime" and src.parent.name.startswith("tmp"):
                attempts.append(src)
                if len(attempts)<=7:
                    error=PermissionError("busy")
                    error.winerror=5
                    raise error
            return rename(src,dst)
        with patch.object(Path,"rename",blocked),patch.object(setup,"check_program"),patch.object(setup.time,"sleep"):
            with self.assertRaises(PermissionError):
                self.run_action()
            self.assertEqual(len(attempts),6)
            self.assertEqual(setup.verify(self.root),old)
            self.assert_preserved()
            self.run_action()
            self.assertEqual(len(attempts),8)
            self.assertEqual(setup.verify(self.root),setup.verify(self.source))
            self.assert_preserved()

    def test_cycle(self):
        self.assertIn("相同版本",self.run_action())
        self.modify_package()
        self.run_action()
        self.assertNotEqual(self.original,setup.verify(self.root))
        self.run_action("rollback")
        self.assertEqual(self.original,setup.verify(self.root))
        self.run_action("uninstall")
        self.assertFalse((self.root/"NaiConsoles.cmd").exists())
        self.assert_preserved()
        self.run_action()
        self.assert_preserved()

    def test_failed_update(self):
        self.modify_package()
        with patch.object(setup,"check_program",side_effect=[None,RuntimeError("test")]):
            with self.assertRaises(RuntimeError):
                self.run_action()
        self.assertEqual(self.original,setup.verify(self.root))
        self.assert_preserved()

    @unittest.skipUnless(sys.platform=="win32","Windows sharing semantics")
    def test_rollback_releases_transient_lock(self):
        import threading
        self.modify_package()
        self.run_action()
        target=self.root/"web-board/app.js"
        rename=Path.rename
        failures=[]
        with target.open("rb") as reader:
            def move(path,dest):
                try:
                    return rename(path,dest)
                except OSError as exc:
                    if path==target and not failures:
                        failures.append(exc.winerror)
                        release=threading.Timer(0.12,reader.close)
                        release.start()
                        self.addCleanup(release.join)
                    raise
            with patch.object(Path,"rename",move):
                self.run_action("rollback")
        self.assertEqual(failures,[32])
        self.assertEqual(self.original,setup.verify(self.root))
        self.assert_preserved()

    @unittest.skipUnless(sys.platform=="win32","Windows sharing semantics")
    def test_rollback_persistent_lock(self):
        self.modify_package()
        self.run_action()
        current=setup.verify(self.root)
        marker=self.root/"var/desktop-release.json"
        pointer=self.root/".nai-history/previous.json"
        before=(marker.read_bytes(),pointer.read_bytes())
        with (self.root/"web-board/app.js").open("rb"),self.assertRaises(OSError) as error:
            self.run_action("rollback")
        self.assertEqual(error.exception.winerror,32)
        self.assertEqual(current,setup.verify(self.root))
        self.assertEqual(before,(marker.read_bytes(),pointer.read_bytes()))
        self.assert_preserved()
        self.run_action("rollback")
        self.assertEqual(self.original,setup.verify(self.root))

    def test_history_write_failure(self):
        self.modify_package()
        marker=self.root/"var/desktop-release.json"
        pointer=self.root/".nai-history/previous.json"
        write=setup.write
        def fail_pointer(path,value):
            if path==pointer:
                raise PermissionError("history locked")
            write(path,value)
        for present in (True,False):
            if not present:
                marker.unlink()
            before=marker.read_bytes() if present else None
            with patch.object(setup,"write",side_effect=fail_pointer),self.assertRaises(PermissionError):
                self.run_action()
            self.assertEqual(marker.read_bytes() if marker.exists() else None,before)
            self.assertFalse(pointer.exists())
            self.assertEqual(self.original,setup.verify(self.root))
            self.assert_preserved()

    @unittest.skipUnless(sys.platform=="win32","Windows sharing semantics")
    def test_locked_rollback_pointer(self):
        self.modify_package()
        self.run_action()
        current=setup.verify(self.root)
        marker=self.root/"var/desktop-release.json"
        pointer=self.root/".nai-history/previous.json"
        before=(marker.read_bytes(),pointer.read_bytes())
        with pointer.open("rb"),self.assertRaises(OSError) as error:
            self.run_action("rollback")
        self.assertIn(error.exception.winerror,(5,32,33))
        self.assertEqual(current,setup.verify(self.root))
        self.assertEqual(before,(marker.read_bytes(),pointer.read_bytes()))
        self.assertFalse(list(pointer.parent.glob("previous.json.*.tmp")))
        self.assert_preserved()

    def test_corruption(self):
        (self.source/"scripts/new_task.py").write_text("broken")
        with self.assertRaises(ValueError):
            self.run_action()
        self.assertEqual(self.original,setup.verify(self.root))
        (self.root/"scripts/new_task.py").write_text("user changes")
        with self.assertRaises(ValueError):
            self.run_action("uninstall")
        self.assert_preserved()

    def test_choose_migrated_installation(self):
        setup.deploy(self.source,self.root,"install")
        with patch("tkinter.messagebox.askyesnocancel",return_value=False),patch("tkinter.filedialog.askdirectory",return_value=str(self.root)):
            self.assertEqual(setup.choose_installation(self.root.parent/"other","install"),self.root)
            self.assertEqual(setup.choose_installation(self.root.parent/"other","connect"),self.root)
        with patch("tkinter.messagebox.askyesnocancel",return_value=None):
            self.assertIsNone(setup.choose_installation(self.root,"uninstall"))
        with patch("tkinter.filedialog.askdirectory",return_value=str(self.source)),self.assertRaises(ValueError):
            setup.choose_installation(self.root.parent/"other","disconnect")
