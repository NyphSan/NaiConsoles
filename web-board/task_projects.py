"""Explicit project labels for immutable task revisions. No workflow writes."""
import json
import time
from pathlib import Path


def load_projects(var):
    path = var/"config/task-projects.json"
    try:
        path.lstat()
    except FileNotFoundError:
        return []
    if path.resolve()!=path:
        raise ValueError("Unexpected project file")
    data = json.loads(path.read_bytes())
    if not isinstance(data,dict) or type(data.get("version"))!=int or data.get("version")!=1 or not isinstance(data.get("bindings"),list):
        raise ValueError("Invalid project registry")
    seen=set()
    rows=[]
    for item in data["bindings"]:
        if not isinstance(item,dict):
            raise ValueError("Invalid binding")
        task,scope,gen,label = (item.get(k) for k in ("task_id","scope_version","package_generation","project"))
        if not all(isinstance(x,str) and x.strip()==x and 0<len(x)<=160 for x in (task,scope,label)):
            raise ValueError("Invalid task or project")
        if type(gen)!=int or not 1<=gen<2**63 or label=="未关联" or not label.isprintable():
            raise ValueError("Invalid generation or project")
        if (task,scope,gen) in seen:
            raise ValueError("Conflicting project bindings")
        seen.add((task,scope,gen))
        rows.append((task,scope,gen,label))
    return rows


def display_status_sql(now):
    # The caller supplies one clock reading per snapshot, never user input.
    return ("CASE WHEN status IN ('claimed','running') AND typeof(lease_until) IN ('integer','real') "
            f"AND lease_until<={float(now)!r} THEN 'recovery_required' ELSE status END")


def project_view(conn,var,*,require_mapping=False):
    columns={c[1] for c in conn.execute("pragma main.table_info(tasks)")}
    status=display_status_sql(time.time()) if "lease_until" in columns else "status"
    names="task_id worker acceptor scope_version package_generation dependencies accepted_by accepted_at created_at updated_at"
    projection=[name for name in names.split() if name in columns]
    projection.append(status+" AS status")
    conn.execute("CREATE TEMP VIEW visible_tasks AS SELECT "+",".join(projection)+" FROM main.tasks")
    issue=None
    try:
        rows=load_projects(var)
    except (OSError,ValueError):
        issue="项目配置不可读或重复，请核对关联记录"
        rows=[]
    conn.execute("CREATE TEMP TABLE labels(task_id TEXT,scope_version TEXT,package_generation INTEGER,project TEXT,PRIMARY KEY(task_id,scope_version,package_generation))")
    conn.executemany("INSERT INTO labels VALUES(?,?,?,?)",rows)
    if rows:
        conn.execute("""CREATE TEMP VIEW scoped_tasks AS SELECT t.*,l.project AS project_label
                        FROM visible_tasks t LEFT JOIN labels l USING(task_id,scope_version,package_generation)""")
    else:
        # Unknown mappings cannot prove membership, including in the unassigned group.
        suffix=" WHERE 0" if issue and require_mapping else ""
        conn.execute("CREATE TEMP VIEW scoped_tasks AS SELECT t.*,NULL AS project_label FROM visible_tasks t"+suffix)
    return issue
