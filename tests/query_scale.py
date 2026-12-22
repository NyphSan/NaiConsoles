"""Isolated synthetic workload for the read-only task list."""
from contextlib import closing
import json
import sqlite3
import statistics
import time
from unittest.mock import patch
import test_desktop_control as control


def run():
    case = control.ControlTest()
    try:
        case.setUp()
        count = 50000
        with closing(sqlite3.connect(case.path)) as db, db:
            db.row_factory = sqlite3.Row
            sample = dict(db.execute("SELECT * FROM tasks").fetchone())
            fields = ",".join(sample)
            slots = ",".join(":"+k for k in sample)
            db.executemany(f"INSERT INTO tasks({fields}) VALUES({slots})",
                (dict(sample, task_id=f"T{i:06}", worker=f"W{i%10}") for i in range(count)))
        labels = case.var/"config/task-projects.json"
        cfg = json.loads(labels.read_bytes())
        cfg["bindings"].extend(dict(cfg["bindings"][0], task_id=f"T{i:06}", project=f"P{i%20}") for i in range(count))
        labels.write_text(json.dumps(cfg), encoding="utf8")
        host = control.manager.console_host
        with patch.object(host,"HOME",case.home):
            for name, args, expected in [
                ("first", {}, count+1), ("last", dict(offset=count), count+1),
                ("filter", dict(project="P3", worker="W3"), count//20),
                ("detail", dict(task_id="A"), count+1)]:
                times = []
                for _ in range(3):
                    start = time.perf_counter()
                    page = host.snapshot(limit=25, **args)
                    times.append(time.perf_counter()-start)
                    assert page["matched"] == expected and not page["project_issue"]
                    if name == "first":
                        revision = page["list_revision"]
                    if name == "last":
                        assert page["list_revision"] == revision and len(page["tasks"]) == 1
                    if name == "filter":
                        assert all(t["project"]=="P3" and t["worker"]=="W3" for t in page["tasks"])
                    if name == "detail":
                        assert page["detail"]["task_id"] == "A"
                print(name, round(statistics.median(times)*1000), "ms")
    finally:
        case.doCleanups()


if __name__ == "__main__":
    run()
