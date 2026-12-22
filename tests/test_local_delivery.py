"""Exercise local text delivery against disposable task packages only."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import new_task as nt
import review_task as rt


class LocalDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.var = Path(tmp.name).resolve() / "var"
        (self.var / "config").mkdir(parents=True)
        db = self.var / "workflow.sqlite3"
        self.flow = nt.Workflow(db)
        self.db = sqlite3.connect(db)
        self.addCleanup(self.db.close)
        self.actor = "win:S-1-5-21-123"
        owner = patch.object(nt, "owner", return_value=self.actor)
        owner.start()
        self.addCleanup(owner.stop)
        self.data = dict(task_id="LOCAL", project="样例", worker="撰稿人", goal="撰写报告",
                         constraints="保留原件", inputs="", criteria="包含编号", deps="", next="撰写正文")

    def create(self, **changes):
        nt.submit(self.var, {**self.data, "local_role": True, **changes}, self.actor)

    def snapshot(self):
        tables = [self.db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                  for table in ("tasks", "workflow_events", "workflow_handoffs")]
        files = {file.relative_to(self.var): file.read_bytes()
                 for file in (self.var / "evidence").rglob("*") if file.is_file()}
        return tables, files

    def status(self, task="LOCAL"):
        return self.db.execute("SELECT status FROM tasks WHERE task_id=?", (task,)).fetchone()[0]

    def refuse(self, expected, worker="撰稿人", content="编号 1"):
        before = self.snapshot()
        with self.assertRaises((ValueError, rt.ContractError)):
            rt.deliver(self.var, expected, worker, content)
        self.assertEqual(self.snapshot(), before)

    def control(self, action):
        rt.control(self.var, rt.control_preview(self.var, "LOCAL"), action, "核对版本")

    def test_old_packages_do_not_gain_permission(self):
        nt.submit(self.var, self.data, self.actor)
        package = next(self.var.rglob("package.json"))
        self.assertNotIn("local_role", json.loads(package.read_bytes())["fields"])
        before = self.snapshot()
        with self.assertRaises(ValueError):
            rt.delivery_preview(self.var, "LOCAL")
        with self.assertRaises(ValueError):
            self.create()
        self.assertEqual(self.snapshot(), before)
        # The original worker can still use the regular workflow.
        token = self.flow.claim("撰稿人", task_id="LOCAL")["claim_token"]
        self.flow.start("LOCAL", "撰稿人", token)
        path = "deliverables/report.txt"
        self.flow.write_artifact("LOCAL", "撰稿人", token, "v1", 1, path, "编号 1")
        self.flow.result("LOCAL", "撰稿人", token, dict(scope_version="v1", summary="完成", artifacts=[dict(path=path)]))
        self.assertFalse(rt.preview(self.var, "LOCAL").get("local_role", False))

    def test_role_cannot_be_a_windows_sid(self):
        for name in ("S-1-5-21-123", "win:S-1-5-21-999", " s-1-5-21-0999 ", "WIN:s-1-5-32-544"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.create(worker=name)
        self.assertEqual(self.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        self.assertFalse(list(self.var.rglob("package.json")))

    def test_only_an_explicit_boolean_can_enable_local_delivery(self):
        for value in ("true", "false", 1, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.create(local_role=value)
        self.create(local_role=False)
        with self.assertRaises(ValueError):
            rt.delivery_preview(self.var, "LOCAL")

    def test_identity_and_project_rechecked_at_commit(self):
        self.create()
        expected = rt.delivery_preview(self.var, "LOCAL", project="样例")
        for name in ("", "其他人", self.actor):
            with self.subTest(name=name):
                self.refuse(expected, worker=name)
        with patch.object(nt, "owner", return_value="win:S-1-5-21-999"):
            with self.assertRaises(ValueError):
                rt.delivery_preview(self.var, "LOCAL")
            self.refuse(expected)
        nt.assign(self.var, "LOCAL", "v1", 1, "新项目", previous="样例")
        with self.assertRaises(ValueError):
            rt.delivery_preview(self.var, "LOCAL", project="样例")
        self.refuse(expected)
        current = rt.delivery_preview(self.var, "LOCAL", project="新项目")
        rt.deliver(self.var, current, "撰稿人", "编号 1")
        self.assertEqual(self.status(), "result")

    def test_all_projects_view_still_tracks_the_actual_project(self):
        self.create()
        expected = rt.delivery_preview(self.var, "LOCAL")
        nt.assign(self.var, "LOCAL", "v1", 1, "新项目", previous="样例")
        self.refuse(expected)
        current = rt.delivery_preview(self.var, "LOCAL")
        nt.assign(self.var, "LOCAL", "v1", 1, None, previous="新项目")
        self.refuse(current)
        rt.deliver(self.var, rt.delivery_preview(self.var, "LOCAL"), "撰稿人", "编号 1")
        self.assertEqual(self.status(), "result")

    def test_existing_original_is_never_overwritten(self):
        self.create()
        expected = rt.delivery_preview(self.var, "LOCAL")
        existing = next(self.var.rglob("deliverables")) / "submission.txt"
        existing.write_bytes(b"existing original")
        self.refuse(expected)

    def test_active_claim_cannot_be_superseded(self):
        self.create()
        expected = rt.delivery_preview(self.var, "LOCAL")
        self.assertTrue(self.flow.claim("撰稿人", task_id="LOCAL")["claimed"])
        self.refuse(expected)
        with self.assertRaises(ValueError):
            rt.delivery_preview(self.var, "LOCAL")
        self.assertEqual(self.status(), "claimed")

    def test_pause_resume_cancel_invalidate_open_dialog(self):
        self.create()
        original = rt.delivery_preview(self.var, "LOCAL")
        self.control("pause")
        with self.assertRaises(ValueError):
            rt.delivery_preview(self.var, "LOCAL")
        self.refuse(original)
        self.control("resume")
        self.refuse(original)
        current = rt.delivery_preview(self.var, "LOCAL")
        self.control("cancel")
        self.refuse(current)
        self.assertEqual(self.status(), "cancelled")

    def test_out_of_order_dependencies_require_every_acceptance(self):
        self.create(task_id="FIRST")
        self.create(task_id="SECOND")
        self.create(deps="SECOND\nFIRST")
        for task in ("FIRST", "SECOND"):
            with self.assertRaises(ValueError):
                rt.delivery_preview(self.var, "LOCAL")
            rt.deliver(self.var, rt.delivery_preview(self.var, task), "撰稿人", "编号 1")
            with self.assertRaises(ValueError):
                rt.delivery_preview(self.var, "LOCAL")
            rt.decide(self.var, rt.preview(self.var, task), "accept", "已核对编号", True)
            self.assertEqual(self.status(task), "accepted")
        rt.deliver(self.var, rt.delivery_preview(self.var, "LOCAL"), "撰稿人", "编号 2")
        self.assertEqual(self.status(), "result")

    def test_del_and_c1_control_characters_are_rejected(self):
        self.create()
        expected = rt.delivery_preview(self.var, "LOCAL")
        for code in range(0x7f, 0xa0):
            with self.subTest(code=hex(code)), self.assertRaises(ValueError):
                rt.check_text_delivery(expected, "撰稿人", "编号" + chr(code))

    def test_text_limits_are_measured_in_utf8_bytes(self):
        self.create()
        expected = rt.delivery_preview(self.var, "LOCAL")
        maximum = "甲" * ((512 * 1024) // 3) + "ab"
        for index, bad in enumerate(("", " \t\r\n", "A\x00B", "A\x1f", "\ufeff编号", maximum + "c")):
            with self.subTest(case=index):
                self.refuse(expected, content=bad)
        rt.deliver(self.var, expected, "撰稿人", maximum)
        entry, = rt.preview(self.var, "LOCAL")["entries"]
        self.assertIsNone(entry["issue"])
        self.assertEqual(entry["text"], maximum)

    def test_submit_reject_revise_preserves_first_evidence(self):
        self.create()
        expected = rt.delivery_preview(self.var, "LOCAL")
        text = "编号 1\r\n结果\t已核对\n"
        event = rt.deliver(self.var, expected, "撰稿人", text)
        self.assertIsInstance(event, str)
        first = rt.preview(self.var, "LOCAL")
        self.assertEqual(first["event"], event)
        self.assertIs(first["local_role"], True)
        entry, = first["entries"]
        self.assertEqual(entry["text"], text)
        root = Path(self.db.execute("SELECT artifact_root FROM tasks").fetchone()[0])
        original = root / entry["path"]
        self.assertEqual(original.read_bytes(), text.encode())
        self.assertEqual(self.status(), "result")
        self.refuse(expected, content=text)
        self.refuse(expected, content="覆盖")
        with self.assertRaises(ValueError):
            rt.decide(self.var, first, "accept", "尚未核对")
        rt.decide(self.var, first, "reject", "编号有误", False, "首行编号", "改为 2")
        self.assertEqual(self.status(), "blocked")
        rt.rework(self.var, rt.rework_preview(self.var, "LOCAL", project="样例"))
        with self.assertRaises(ValueError):
            rt.delivery_preview(self.var, "LOCAL")
        self.control("resume")
        self.refuse(expected)
        updated = rt.delivery_preview(self.var, "LOCAL", project="样例")
        event2 = rt.deliver(self.var, updated, "撰稿人", "编号 2")
        second = rt.preview(self.var, "LOCAL")
        self.assertIs(second["local_role"], True)
        self.assertEqual((second["event"], second["generation"], second["scope"]), (event2, 2, "v2"))
        self.assertNotEqual(event2, event)
        revision, = second["entries"]
        self.assertEqual(revision["text"], "编号 2")
        self.assertEqual((root / revision["path"]).parent, root / "deliverables/revision-2")
        rt.decide(self.var, second, "accept", "编号 2 已核实", True)
        self.assertEqual(self.status(), "accepted")
        self.assertEqual(original.read_bytes(), text.encode())
        self.assertEqual(self.db.execute(
            "SELECT event_id,package_generation FROM workflow_events WHERE kind='result' ORDER BY event_seq"
        ).fetchall(), [(event, 1), (event2, 2)])

    def test_failure_after_writing_does_not_leave_a_partial_result(self):
        self.create()
        expected = rt.delivery_preview(self.var, "LOCAL")
        before = self.snapshot()
        self.db.executescript("""
            CREATE TRIGGER fail_result BEFORE INSERT ON workflow_events WHEN NEW.kind='result'
            BEGIN SELECT RAISE(ABORT,'fixture: result write failed'); END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            rt.deliver(self.var, expected, "撰稿人", "编号 1")
        self.assertEqual(self.snapshot(), before)
        self.db.execute("DROP TRIGGER fail_result")
        rt.deliver(self.var, expected, "撰稿人", "编号 1")
        self.assertEqual(self.status(), "result")

    @unittest.skipUnless(sys.platform == "win32", "Windows desktop")
    def test_desktop_new_task_to_review(self):
        import tkinter as tk
        from tkinter import messagebox, ttk
        import manage_console as manager

        app = tk.Tk()
        app.withdraw()
        self.addCleanup(app.destroy)
        errors = []
        app.report_callback_exception = lambda kind, value, tb: errors.append(str(value))
        init = tk.Toplevel.__init__

        def hidden(window, *args, **kwargs):
            init(window, *args, **kwargs)
            window.withdraw()

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        def button(parent, label):
            return next(w for w in widgets(parent) if isinstance(w, ttk.Button) and w.cget("text") == label)

        def body(parent):
            return next(w for w in widgets(parent) if isinstance(w, tk.Text)).get("1.0", "end-1c")

        text = "编号 1\n第二行"

        fields = {}
        build_form = nt.build_window

        def capture_form(window, var, **kwargs):
            form = build_form(window, var, **kwargs)
            fields.update(form[0])
            return form

        def fill_form(window):
            option = next(w for w in widgets(window) if w.winfo_name() == "local_role")
            self.assertIsInstance(option, ttk.Checkbutton)
            self.assertFalse(option.instate(["selected"]))
            self.assertIn("身份自报", option.cget("text"))
            for key, box in fields.items():
                box.delete("1.0", "end")
                box.insert("1.0", self.data[key])
            option.invoke()
            button(window, "预览提交").invoke()
            button(window, "确认提交").invoke()

        def accept(window):
            self.assertIn("身份自报", body(window))
            self.assertIn(text, body(window))
            next(w for w in widgets(window) if type(w) is ttk.Entry).insert(0, "已核对编号")
            next(w for w in widgets(window) if isinstance(w, ttk.Checkbutton)).invoke()
            button(window, "接受交付").invoke()

        with (patch.object(manager.console_host, "HOME", self.var.parent),
              patch.object(tk.Toplevel, "__init__", hidden),
              patch.object(messagebox, "showerror") as error,
              patch.object(messagebox, "showwarning") as warning,
              patch.object(messagebox, "showinfo") as info,
              patch.object(messagebox, "askyesno", side_effect=[True, False, True, True]) as ask):
            tree, _, _ = manager.build(app, self.var)
            # Drive real modal forms synchronously without mapping their windows.
            with patch.object(nt, "build_window", capture_form), patch.object(app, "wait_window", side_effect=fill_form):
                button(app, "新建任务").invoke()
            error.assert_not_called()
            self.assertEqual(self.status(), "submitted")
            self.assertEqual(tree.set(tree.selection()[0], "id"), "LOCAL")
            detail = next(w for w in app.winfo_children() if isinstance(w, tk.Toplevel))
            self.assertIn("身份自报", body(detail))
            submit = button(detail, "提交文本")
            self.assertTrue(submit.winfo_manager())
            nt.assign(self.var, "LOCAL", "v1", 1, "新项目", previous="样例")
            submit.invoke()
            warning.assert_called_once()
            warning.reset_mock()
            self.assertFalse(any(isinstance(w, tk.Toplevel) for w in detail.winfo_children()))
            button(detail, "刷新详情").invoke()
            self.assertIn("新项目", body(detail))
            submit.invoke()
            dialog = next(w for w in detail.winfo_children() if isinstance(w, tk.Toplevel))
            worker = next(w for w in widgets(dialog) if w.winfo_name() == "worker")
            content = next(w for w in widgets(dialog) if w.winfo_name() == "content")
            self.assertIsInstance(worker, ttk.Entry)
            self.assertIsInstance(content, tk.Text)
            self.assertEqual(worker.get(), "")
            worker.insert(0, "撰稿人")
            content.insert("1.0", text)
            send = button(dialog, "提交交付")
            before = self.snapshot()
            send.invoke()
            self.assertIn("身份自报", ask.call_args.args[1])
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(content.get("1.0", "end-1c"), text)
            send.invoke()
            error.assert_not_called()
            self.assertFalse(dialog.winfo_exists())
            self.assertEqual(self.status(), "result")
            self.assertIn(rt.preview(self.var, "LOCAL")["event"], info.call_args.args[1])
            self.assertEqual(tree.set(tree.get_children()[0], "status"), "待验收")
            self.assertIn("待验收", body(detail))
            self.assertFalse(any(type(w) is ttk.Button and w.cget("text")=="提交文本"
                                 for w in widgets(detail)))
            review = button(detail, "核对交付")
            self.assertFalse(review.instate(["disabled"]))
            with patch.object(app, "wait_window", side_effect=accept):
                review.invoke()
            error.assert_not_called()
            warning.assert_not_called()
            self.assertEqual(errors, [])
            self.assertEqual(self.status(), "accepted")
            self.assertEqual(tree.set(tree.get_children()[0], "status"), "已验收")
