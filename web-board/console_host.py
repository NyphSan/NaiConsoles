"""Local read-only task view and production board host."""
import argparse
import re
import json
import hashlib
import os
from datetime import datetime, timezone
import sqlite3
import sys
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from http.server import ThreadingHTTPServer
from task_projects import project_view
from progress_store import load_roles
from serve import Handler, ROOT, board_progress

HOME = ROOT.parent
RELEASE_FILE = HOME / "var/desktop-release.json"
INSTANCE = uuid.uuid4().hex
HOST_VERSION = "1.0.0"
PAGE = HOME / "plugins/nai-sidebar-preview/ui/index.html"


def _art_adapter():
    # Only load the packaged adapter. The settings contain no paths or commands.
    import importlib.util
    path=HOME/"plugins/art-review/art_review.py"
    if not path.is_file() or path.resolve()!=path:return None
    spec=importlib.util.spec_from_file_location("nai_art_review",path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ART_REVIEW=_art_adapter()


def plugin_snapshot():
    return dict(identity(),art_review=ART_REVIEW.overview(HOME) if ART_REVIEW else None)


def task_detail(conn, task_id, before, project=""):
    # Explicit projection: no raw payload, receipt, claim, result or paths.
    record = conn.execute("""SELECT project_label AS project,task_id,status,worker,acceptor,scope_version,
        package_generation,dependencies,accepted_by,accepted_at,created_at,updated_at
        FROM scoped_tasks WHERE task_id=?
          AND (?='' OR coalesce(project_label,'未关联')=?)""", (task_id,project,project)).fetchone()
    if record is None:
        return None
    detail = dict(record)
    deps = json.loads(detail["dependencies"] or "[]")
    if not isinstance(deps,list) or not all(isinstance(item,str) for item in deps):
        raise sqlite3.DataError("Invalid dependencies")
    detail["dependencies"] = deps
    # Read prerequisites in the same transaction, including those off page.
    states={}
    for start in range(0,len(deps),400):
        batch=deps[start:start+400]
        marks=",".join("?" for _ in batch)
        for item in conn.execute(f"""SELECT task_id,status,scope_version,package_generation
                FROM visible_tasks WHERE task_id IN ({marks})""",batch):
            states[item["task_id"]]=dict(item)
    detail["dependency_states"]=[states.get(key) for key in deps]
    detail["history_head"]=conn.execute("SELECT max(event_seq) FROM workflow_events WHERE task_id=?",(task_id,)).fetchone()[0]
    decision="NULL"
    if any(c[1]=="payload" for c in conn.execute("pragma table_info(workflow_events)")):
        decision="""CASE WHEN kind='execution_authorization' AND json_valid(payload)
                      THEN CASE json_extract(payload,'$.decision')
                        WHEN 'pause' THEN 'pause' WHEN 'resume' THEN 'resume' WHEN 'cancel' THEN 'cancel'
                      END END"""
    events = conn.execute(f"""SELECT event_seq,kind,actor,created_at,package_generation,{decision} AS decision
        FROM workflow_events WHERE task_id=? AND (?=0 OR event_seq<?)
        ORDER BY event_seq DESC LIMIT 26""", (task_id,before,before)).fetchall()
    detail["history"] = [dict(e) for e in events[:25]]
    detail["before"] = events[24]["event_seq"] if len(events)>25 else None
    return detail


def database_uri():
    path=HOME/"var/workflow.sqlite3"
    if path.resolve()!=path or not path.is_file() or path.stat().st_nlink!=1:
        raise OSError("工作库缺失或路径不属于当前安装")
    return path.as_uri()+"?mode=ro"


def snapshot(offset=0, limit=100, q="", status="", worker="", task_id="", before=0, project="", *, _public=False, _connection=None):
    if len(task_id)>160 or not 0<=before<2**63 or (before and not task_id):
        raise ValueError("Invalid history cursor")
    if not (0 <= offset <= 10000000 and 1 <= limit <= 100) or max(map(len,(q,status,worker,project)))>160:
        raise ValueError("Invalid page or filter")
    worker_column = "public_actor(worker)" if _public else "worker"
    predicates, args = [], []
    if q:
        predicates.append(f"(instr(lower(task_id),lower(?)) OR instr(lower({worker_column}),lower(?)))")
        args.extend((q,q))
    for column, value in (("status",status),(worker_column,worker),("coalesce(project_label,'未关联')",project)):
        if value:
            predicates.append(column+"=?")
            args.append(value)
    where = " WHERE "+" AND ".join(predicates) if predicates else ""
    conn = _connection if _connection is not None else sqlite3.connect(database_uri(), uri=True, timeout=1)
    try:
        conn.row_factory = sqlite3.Row
        if _public:
            conn.create_function("public_actor",1,public_actor,deterministic=True)
        conn.execute("BEGIN")
        project_issue = project_view(conn, HOME/"var",require_mapping=bool(project))
        projects = {} if project_issue else dict(conn.execute("""
            SELECT coalesce(project_label,'未关联'),count(*) FROM scoped_tasks
            GROUP BY project_label ORDER BY project_label"""))
        focus = [dict(r) for r in conn.execute("""
            SELECT task_id,worker,status,updated_at,project_label AS project FROM scoped_tasks
            WHERE (?='' OR coalesce(project_label,'未关联')=?)
            ORDER BY CASE status WHEN 'result' THEN 0 WHEN 'blocked' THEN 1 WHEN 'recovery_required' THEN 2 ELSE 3 END,
                     updated_at DESC,task_id LIMIT 4""",(project,project))]
        # Only current-generation delivery events can be attributed to the
        # project's current mapping. Keep comments and artifact paths local.
        activity=None
        event_columns={col[1] for col in conn.execute("pragma table_info(workflow_events)")}
        task_columns={col[1] for col in conn.execute("pragma table_info(tasks)")}
        if (not project_issue and {"task_id","package_generation","event_seq","kind","created_at"}<=event_columns
                and {"scope_version","package_generation"}<=task_columns):
            activity=[dict(r) for r in conn.execute("""
                SELECT t.task_id,t.scope_version,t.package_generation,t.project_label AS project,e.kind,e.created_at
                FROM workflow_events e JOIN scoped_tasks t ON t.task_id=e.task_id
                    AND t.package_generation=e.package_generation
                WHERE e.kind IN ('result','result_rejected','accepted')
                  AND (?='' OR coalesce(t.project_label,'未关联')=?)
                ORDER BY e.event_seq DESC LIMIT 5""",(project,project))]
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM visible_tasks GROUP BY status"))
        distribution = dict(conn.execute("""SELECT status,count(*) FROM scoped_tasks
            WHERE coalesce(project_label,'未关联')=? GROUP BY status""",(project,))) if project else counts.copy()
        detail = task_detail(conn, task_id, before, project) if task_id else None
        # Detect movement across page boundaries without exposing off-page IDs.
        order = " ORDER BY updated_at DESC, task_id"
        if q:
            # A full ID must remain reachable even with many newer substring matches.
            order = " ORDER BY (task_id=?) DESC, updated_at DESC, task_id"
            args.append(q)
        digest = hashlib.sha256()
        matched = 0
        # Reuse the ordered scan for paging. Without a project filter only
        # join labels for the selected IDs, never the entire matching list.
        source = "scoped_tasks" if project else "visible_tasks"
        page_ids = []
        for matched, item in enumerate(conn.execute("SELECT task_id FROM "+source+where+order,args),1):
            if offset < matched <= offset+limit:
                page_ids.append(item[0])
            key = item[0].encode("utf8")
            digest.update(len(key).to_bytes(4,"big"))
            digest.update(key)
        tasks = []
        if page_ids:
            marks = ",".join("?" for _ in page_ids)
            rows = conn.execute(f"""SELECT project_label AS project,task_id,status,worker,updated_at
                FROM scoped_tasks WHERE task_id IN ({marks})""",page_ids)
            by_id = {row["task_id"]:dict(row) for row in rows}
            tasks = [by_id[key] for key in page_ids]
        visible = tasks + focus + ([detail] if detail else [])
        ids = sorted({item["task_id"] for item in visible})
        if ids and "payload" in event_columns:
            placeholders = ",".join("?" for _ in ids)
            decisions = conn.execute(f"""SELECT task_id,payload FROM workflow_events WHERE event_seq IN
                (SELECT max(event_seq) FROM workflow_events WHERE kind='execution_authorization'
                 AND task_id IN ({placeholders}) GROUP BY task_id)""",ids)
            enabled = {}
            for key,payload in decisions:
                try:
                    record=json.loads(payload)
                except (ValueError,TypeError,RecursionError):
                    record=None
                decision=record.get("decision") if isinstance(record,dict) else None
                enabled[key]=decision=="resume" if decision in ("pause","resume","cancel") else None
            for item in visible:
                state=enabled.get(item["task_id"],True)
                item["execution_enabled"]=state is True
                if state is None:
                    item["authorization_issue"]=True
        total = sum(counts.values())
    finally:
        if _connection is None:
            conn.close()
    return dict(activity=activity,focus=focus,distribution=distribution,projects=projects,project_issue=project_issue,detail=detail, total=total, tasks=tasks, status_counts=counts, matched=matched,
                list_revision=digest.hexdigest(), offset=offset, limit=limit, has_more=offset+len(tasks)<matched)


def report_summary(roles,progress,db):
    """Join only public revision keys. Never expose report text, evidence or thread ids."""
    cards={(c["role"],c["thread_id"]):c for c in progress["progress_cards"]}
    ids={t["id"] for card in cards.values() for t in card["tasks"]}
    revisions={}
    workflow_available=db is not None
    if ids and workflow_available:
        try:
            keys=sorted(ids)
            for start in range(0,len(keys),400):
                batch=keys[start:start+400]
                marks=",".join("?" for _ in batch)
                for key,scope,generation in db.execute(
                        f"select task_id,scope_version,package_generation from tasks where task_id in ({marks})",batch):
                    revisions[key]=(scope,generation)
        except sqlite3.Error:
            workflow_available=False
    summaries=[]
    for role in roles:
        card=cards.get((role["role"],role["thread_id"]))
        entries=[]
        for t in card["tasks"] if card else []:
            scope=t.get("scope_version")
            gen=t.get("package_generation")
            key=t["id"]
            revision=revisions.get(key)
            if t.get("stale_in_latest_report") or key in role.get("desktop_retired",[]):
                link="stale"
            elif not workflow_available:
                link="unknown"
            elif not revision or len(key)>160 or not isinstance(scope,str) or not scope or type(gen)!=int:
                link="unlinked"
            elif revision!=(scope,gen):
                link="stale"
            else:
                link="linked"
            item=dict(task_id=key,link=link)
            if link=="linked":
                item.update(scope_version=scope,package_generation=gen)
            entries.append(item)
        summaries.append(dict(role=role["role"],reported=bool(card),count=len(entries),
                              reported_at=card.get("reported_at") if card else None,entries=entries))
    return summaries


def proposal_summary(db):
    """Expose only safe, reviewable fields for role-originated proposals."""
    if db is None:
        return []
    try:
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='workflow_task_proposals'")}
        if "workflow_task_proposals" not in tables:
            return []
        rows = db.execute("""
            SELECT proposal_id, proposer, proposal_type, priority, payload, created_at, updated_at
            FROM workflow_task_proposals
            WHERE status='proposed'
            ORDER BY updated_at DESC, proposal_id
            LIMIT 50
        """).fetchall()
    except sqlite3.Error:
        return []
    result = []
    for row in rows:
        try:
            payload = json.loads(row[4])
            spec = payload.get("package_spec", {}) if isinstance(payload, dict) else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            payload, spec = {}, {}
        result.append({
            "proposal_id": row[0],
            "proposer": row[1],
            "proposal_type": row[2],
            "priority": row[3],
            "task_id": payload.get("task_id"),
            "goal": spec.get("goal"),
            "next_action": spec.get("next_action"),
            "created_at": row[5],
            "updated_at": row[6],
        })
    return result


def identity():
    return dict(product="NaiConsoles", schema_version=1, host_version=HOST_VERSION, instance=INSTANCE,
                  installation=hashlib.sha256(os.path.normcase(str(HOME)).encode()).hexdigest())


def public_actor(value, designated=None):
    if isinstance(value,str) and re.fullmatch(r"(?:win:)?S-1-[0-9]+(?:-[0-9]+)+",value,re.I):
        return "指定验收人（Windows）" if value==designated else "Windows 用户（身份隐藏）"
    return value


def public_snapshot(**filters):
    # Native controls still need the original identity from snapshot().
    data=snapshot(_public=True,**filters)
    for row in data["tasks"]+data["focus"]:
        row["worker"]=public_actor(row.get("worker"))
    detail=data.get("detail")
    if detail:
        detail["worker"]=public_actor(detail.get("worker"))
        designated=detail.get("acceptor")
        for key in ("acceptor","accepted_by"):
            detail[key]=public_actor(detail.get(key),designated)
        for event in detail["history"]:
            event["actor"]=public_actor(event.get("actor"),designated)
    return data


def overview(**filters):
    result = dict(identity(), observed_at=datetime.now(timezone.utc).isoformat(), issues={})
    # Read the board files before opening the task transaction. Both database
    # projections then see the same revisions even if another writer commits.
    board_errors=(OSError,ValueError,RuntimeError,KeyError,TypeError,sqlite3.Error)
    try:
        roles=load_roles(include_retired=True)
        progress=board_progress(roles)
    except board_errors:
        result["issues"]["board"] = "岗位报告不可读，请检查岗位配置与报告格式"
    conn=None
    result.update(proposals=[], proposal_count=0)
    try:
        try:
            conn=sqlite3.connect(database_uri(),uri=True,timeout=1)
            result.update(public_snapshot(_connection=conn,**filters))
            result["proposals"] = proposal_summary(conn)
            result["proposal_count"] = len(result["proposals"])
            if result["project_issue"]:
                result["issues"]["projects"]=result["project_issue"]
        except (sqlite3.Error, OSError, ValueError, AttributeError):
            result.update(total=None, tasks=[], status_counts={})
            result["issues"]["workflow"] = "工作流数据库不可读，请检查文件和权限"
        result.update(role_count=None,reports=[])
        if "board" not in result["issues"]:
            try:
                result.update(role_count=len(roles),historical_report_tasks=len(progress.get("historical_records",[])),
                              reports=report_summary(roles,progress,None if "workflow" in result["issues"] else conn))
            except board_errors:
                result["issues"]["board"] = "岗位报告不可读，请检查岗位配置与报告格式"
    finally:
        if conn is not None:
            conn.close()
    result["health"] = "degraded" if result["issues"] else "ok"
    return result


def desktop_board():
    """Project validated reports for the read-only page, never the stored payload."""
    data = board_progress()

    def fields(row, names):
        return {k: public_actor(row[k]) if k in ("acceptor","owner","actual_owner") else row[k] for k in names.split() if isinstance(row.get(k), (str, bool, int))}

    def handoff(row):
        value = row.get("handoff")
        if not isinstance(value, dict) or not isinstance(value.get("task_ids"), list):
            return {}
        if not all(isinstance(key, str) for key in value["task_ids"]):
            return {}
        return {"handoff": {**fields(value, "summary"), "task_ids": value["task_ids"]}}

    def evidence(row):
        # Keep empty entries empty: the board uses evidence presence for classification.
        entries = []
        for item in row.get("evidence", []):
            if isinstance(item, dict):
                entries.append({**fields(item, "label source_time received_at"), "restricted": True} if item else {})
            elif isinstance(item, str):
                entries.append({"restricted": True} if item.strip() else "")
        return entries

    def acceptance(row):
        return {**fields(row, "state scope acceptor report_id reported_at received_at"),
                "evidence": evidence(row)}

    meta = "role report_id reported_at received_at coverage_note source_class"

    def task(row):
        identity = json.dumps([row.get(k) for k in ("role", "thread_id", "id")])
        result = fields(row, meta + " id title goal progress state blocker next reviewed_report_id "
                        "stale_in_latest_report owner actual_owner project actual_action last_action "
                        "action_evidence result current_step last_progress_at last_valid_action_at progress_at "
                        "stop_type stop_state stop_reason authorization_state explicit_stop explicitly_stopped "
                        "blocking_reason waiting_for history_kind history_read_only")
        result["board_key"] = hashlib.sha256(identity.encode()).hexdigest()
        for key in ("dependencies", "dependency", "wait_for", "waiting_on"):
            value = row.get(key)
            if isinstance(value, str) or isinstance(value, list) and all(isinstance(v, str) for v in value):
                result[key] = value
        auth = row.get("execution_authorization")
        if isinstance(auth, dict):
            # Preserve explicit refusal for board-state.js without forwarding arbitrary strings.
            public = {k: auth[k] for k in ("authorized", "can_continue") if type(auth.get(k)) is bool}
            for key in ("decision", "action", "state"):
                value = auth.get(key)
                if not isinstance(value, str) or not value.strip():
                    continue
                if value.strip().lower() in (
                    "pause","paused","resume","resumed","cancel","cancelled","canceled","stop","stopped",
                    "terminate","terminated","暂停","已暂停","暂停中","恢复","取消","已取消","停止","终止","取消结束"):
                    public[key] = value.strip()
                elif False in public.values() and any(word in value.lower() for word in
                        ("pause","cancel","stop","暂停","取消","终止","停止")):
                    public[key] = "停止"
            if public:
                result["execution_authorization"] = public
        result["evidence"] = evidence(row)
        result["acceptance"] = acceptance(row.get("acceptance", {}))
        if row.get("source_class") == "board_review":
            result.update(handoff(row))
        # board_progress verifies the full signature before evidence paths are removed.
        review = row.get("acceptance_review")
        if isinstance(review, dict):
            result["acceptance_review"] = {**acceptance(review), **handoff(review)}
        return result

    return dict(schema_version=1, cards=[], desktop_summary=True,
                inventory=fields(data["inventory"], "bound_task_count historical_unique_task_count "
                                 "historical_record_count duplicate_bound_record_count total_known_task_count"),
                role_coverage=[fields(r, meta + " state task_count") for r in data["role_coverage"]],
                progress_cards=[dict(fields(r, meta), tasks=[task(t) for t in r["tasks"]])
                                for r in data["progress_cards"]],
                historical_records=[task(t) for t in data["historical_records"]])


class Console(Handler):
    # Never send raw request lines, headers or exception text to stderr.
    def log_message(self, format, *args):
        pass

    def log_request(self, code="-", size="-"):
        method=self.command if self.command in ("GET","POST","HEAD") else "OTHER"
        status=int(code) if isinstance(code,int) else 0
        if sys.stderr is not None:
            print(f"NaiConsoles HTTP {method} {status}",file=sys.stderr)

    def send_error(self, code, message=None, explain=None):
        # Parser errors can include the original method or request target.
        super().send_error(code)

    def end_headers(self):
        self.send_header("Referrer-Policy","no-referrer")
        # Applies to the loopback browser only. Codex embeds the separate MCP resource.
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "connect-src 'self'; base-uri 'none'; form-action 'none'; "
                         "frame-ancestors 'none'")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Cross-Origin-Resource-Policy","same-origin")
        super().end_headers()

    # The legacy development handler accepts submissions. Desktop writes require native confirmation.
    def do_POST(self):
        self.close_connection=True
        self._json(403,{"error":"网页只读，请在本机管理中导入岗位报告"})

    def do_HEAD(self):
        if self._local_request_error():
            return self.send_error(403)
        self.send_response(405)
        self.send_header("Allow","GET")
        self.send_header("X-Nai-Access","read-only")
        self.end_headers()

    def do_GET(self):
        if self._local_request_error():
            return self.send_error(403)
        try:
            path = urlsplit(self.path).path
        except ValueError:
            return self._json(400, {"error":"无效的请求地址"})
        if self.path=="/api/identity" and self.request_version=="HTTP/1.1":
            self.protocol_version="HTTP/1.1"
            self.close_connection=False
            return self._json(200,identity())
        self.close_connection=True
        self.protocol_version="HTTP/1.0"
        try:
            if path in ("/api/tasks","/api/console"):
                try:
                    params = parse_qs(urlsplit(self.path).query, strict_parsing=True,
                                      keep_blank_values=True, max_num_fields=8)
                    if path=="/api/console" and params=={"plugin":["art-review"]}:
                        return self._json(200,plugin_snapshot())
                    if set(params)-{"q","status","worker","limit","offset","task_id","before","project"} or any(len(v)!=1 for v in params.values()):
                        raise ValueError
                    values = {k:int(v[0]) if k in ("limit","offset","before") else v[0] for k,v in params.items()}
                    page = (public_snapshot if path == "/api/tasks" else overview)(**values)
                except ValueError:
                    return self._json(400, {"error":"无效的查询参数"})
                return self._json(200, page)
            if path == "/api/board":
                return self._json(200, desktop_board())
            if path in ("/", "/index.html"):
                raw = PAGE.read_bytes()
                if path == "/index.html":
                    html = (ROOT/"index.html").read_text(encoding="utf-8")
                    html = html.replace('<script src="board-data.js"></script>', '')
                    for action in ("sync-inbox","open-import"):
                        html=html.replace(f'id="{action}"',f'id="{action}" disabled hidden style="display:none"')
                    html=html.replace('<button id="sync-inbox"', '<span>只读 · 请在本机管理中导入岗位报告</span><button id="sync-inbox"')
                    raw = html.replace("当前页面使用合成演示数据；","本机岗位报告 · ").encode()
                self.send_response(200)
                self.send_header("Content-Type","text/html; charset=utf-8")
                self.send_header("Content-Length",str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path not in {"/app.js","/board-state.js","/styles.css","/vendor/jkanban.min.js","/vendor/jkanban.min.css"}:
                return self.send_error(404)
            target=ROOT/path[1:]
            if target.resolve()!=target:
                return self.send_error(403)
            self.path=path
            return super().do_GET()
        except (sqlite3.Error, OSError, ValueError, RuntimeError, KeyError):
            return self._json(503, {"error":"本机数据读取失败，请检查数据库和岗位配置"})


class LocalServer(ThreadingHTTPServer):
    # Let in-flight requests finish before this process hands over the port.
    daemon_threads = False
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        # The default traceback includes local installation paths.
        if sys.stderr is not None:
            print("NaiConsoles HTTP handler failed: "+type(sys.exception()).__name__,file=sys.stderr)

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(8)
        return client, address


def release_id():
    try:
        data = json.loads(RELEASE_FILE.read_bytes())
        return str(uuid.UUID(data["release"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def serve(port, managed=False, on_ready=None):
    stop = threading.Event()
    if managed:
        def watch_parent():
            os.read(sys.stdin.fileno(),1)
            stop.set()
        threading.Thread(target=watch_parent,daemon=True).start()
    initial = release_id()
    def changed():
        current = release_id()
        return current is not None and current != initial

    while not stop.is_set():
        if changed():
            return 75
        try:
            server = LocalServer(("127.0.0.1",port),Console)
        except OSError as exc:
            if not managed or exc.errno not in (48,98,10048):
                raise
            stop.wait(0.55)
            continue
        with server:
            server.timeout = 0.35
            if on_ready:
                on_ready()
            while not stop.is_set():
                server.handle_request()
                if changed():
                    return 75
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--managed", action="store_true")
    args=parser.parse_args()
    sys.exit(serve(args.port,args.managed))
