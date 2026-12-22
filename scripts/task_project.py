"""Assign one task revision to a project without touching task status or authority."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"web-board"))
from task_projects import load_projects


def assign(var, task, scope, generation, label, previous=None):
    from new_task import owner
    actor=owner()
    db = var/"workflow.sqlite3"
    config = var/"config"
    if db.resolve()!=db or config.resolve()!=config:
        raise ValueError("Unexpected database or config path")
    target=config/"task-projects.json"
    key=(task,scope,generation)
    conn=sqlite3.connect(db.as_uri()+"?mode=rw",uri=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("SELECT scope_version,package_generation,acceptor FROM tasks WHERE task_id=?",(task,)).fetchone()
        if not row or row[2]!=actor:
            raise PermissionError("仅任务指定的本机验收人可以调整项目")
        if row[:2]!=(scope,generation):
            raise ValueError("Task missing or revision changed")
        entries={r[:3]:r[3] for r in load_projects(var)}
        if entries.get(key)==label:
            return "unchanged"
        if entries.get(key)!=previous:
            raise ValueError("Project changed; specify the exact previous project")
        if label is None:
            del entries[key]
        else:
            entries[key]=label
        data=dict(version=1,bindings=[dict(task_id=t,scope_version=s,package_generation=g,project=p)
                                      for (t,s,g),p in entries.items()])
        with tempfile.TemporaryDirectory(dir=config) as tmp:
            base=Path(tmp)
            (base/"config").mkdir()
            new=base/"config"/target.name
            new.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
            load_projects(base)
            os.replace(new,target)
        return "updated"
    finally:
        conn.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task")
    parser.add_argument("scope")
    parser.add_argument("generation",type=int)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--project")
    group.add_argument("--detach",action="store_true")
    parser.add_argument("--previous")
    args=parser.parse_args()
    print(assign(ROOT/"var",args.task,args.scope,args.generation,args.project,args.previous))
