"""Exercise the Windows task bridge without running PowerShell or binding sockets."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch

if __package__:
    from . import test_workspace_sidebar as sidebar
else:
    import test_workspace_sidebar as sidebar


@unittest.skipUnless(os.name == "nt", "Windows desktop task bridge")
class WindowsTask(unittest.TestCase):
    setUp = sidebar.WorkspaceSidebar.setUp

    def invoke(self, mode, *, occupied=False, failure=None, pid=4567, system=True):
        args = [str(sidebar.ENTRY), "--project-root", str(self.root), "--state", str(self.state),
                "--board", str(self.board), "--background-port", "49193", mode]
        call = dict(jsonrpc="2.0", id=1, method="tools/call",
                    params=dict(name=sidebar.TOOL, arguments={"task_id": "WS-7"}))
        out, err = io.StringIO(), io.StringIO()
        (self.base / "pythonw.exe").touch()
        env = {"SystemRoot": str(self.base)} if system else {}
        with (patch.dict(os.environ, env, clear=True),
              patch.object(sys, "path", [str(sidebar.ENTRY.parent), *sys.path]),
              patch.object(sys, "executable", str(self.base / "python.exe")),
              patch.object(sys, "argv", args), patch("os.getppid", return_value=pid),
              patch("socket.socket") as sock, patch("http.client.HTTPConnection") as http,
              patch("subprocess.run", side_effect=failure) as run, patch("subprocess.Popen") as spawn,
              io.TextIOWrapper(io.BytesIO(json.dumps(call).encode())) as stream,
              patch.object(sys, "stdin", stream), redirect_stdout(out), redirect_stderr(err)):
            if occupied:
                sock.return_value.__enter__.return_value.bind.side_effect = OSError("in use")
                http.return_value.getresponse.return_value.status = 404
            runpy.run_path(str(sidebar.ENTRY), run_name="__main__")
            spawn.assert_not_called()
        if mode == "--windows-task":
            message = json.loads(out.getvalue())
            self.assertEqual(message["result"]["structuredContent"]["detail"]["task_id"], "WS-7")
        else:
            self.assertEqual(out.getvalue(), "")
        self.assertNotIn(self.base.name, err.getvalue())
        return run, err.getvalue()

    def test_opt_in_registration_and_run_share_fixed_action(self):
        registered, _ = self.invoke("--register-listener")
        started, errors = self.invoke("--windows-task")
        self.assertEqual(errors, "")
        registered.assert_called_once()
        started.assert_called_once()
        command, = registered.call_args.args
        self.assertIn("-NonInteractive", command)
        self.assertNotIn(str(self.root), command[-1])
        # COM is mocked at the process boundary. Check the emitted definition too.
        self.assertIn("$def.Triggers.Count -ne 0", command[-1])
        self.assertNotRegex(command[-1], r"(?i)\.Triggers\.Create\s*\(")
        fixed = registered.call_args.kwargs["env"]
        live = started.call_args.kwargs["env"]
        self.assertEqual((fixed["NAI_LISTENER_ACTION"], live["NAI_LISTENER_ACTION"]), ("register", "run"))
        self.assertEqual(live["NAI_LISTENER_PID"], "4567")
        self.assertEqual(live["NAI_LISTENER_DIR"], str(self.root))
        self.assertEqual(live["NAI_LISTENER_EXE"], str(self.base / "pythonw.exe"))
        for field in ("NAME", "EXE", "DIR", "ARGS"):
            self.assertEqual(live["NAI_LISTENER_" + field], fixed["NAI_LISTENER_" + field])
        expected = ["-X", "utf8", "-B", str(sidebar.ENTRY), "--project-root", str(self.root),
                    "--state", str(self.state), "--board", str(self.board), "--background-port",
                    "49193", "--serve-only", "--host-pid", "$(Arg0)"]
        self.assertEqual(live["NAI_LISTENER_ARGS"], subprocess.list2cmdline(expected))
        self.assertTrue(started.call_args.kwargs["check"])
        self.assertEqual(started.call_args.kwargs["stdout"], subprocess.DEVNULL)

    def test_occupied_port_never_runs_task(self):
        run, errors = self.invoke("--windows-task", occupied=True)
        run.assert_not_called()
        self.assertTrue(errors)

    def test_missing_system_root_or_invalid_host_skips_task(self):
        for options in (dict(system=False), dict(pid=0)):
            with self.subTest(**options):
                run, errors = self.invoke("--windows-task", **options)
                run.assert_not_called()
                self.assertTrue(errors)

    def test_task_failure_still_serves_sidebar(self):
        for failure in (subprocess.CalledProcessError(1, "scheduler"),
                        subprocess.TimeoutExpired("scheduler", 7), OSError("unavailable")):
            with self.subTest(failure=type(failure).__name__):
                run, errors = self.invoke("--windows-task", failure=failure)
                run.assert_called_once()
                self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
