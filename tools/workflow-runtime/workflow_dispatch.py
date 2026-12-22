"""Bounded event delivery for explicitly bound existing Codex threads.

Uses the original Workflow outbox. No thread creation, model override, business
execution or automatic retry of unknown delivery. queue acceptance is not work.
"""
from __future__ import annotations
import argparse
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import uuid


def normalized(path):
    return os.path.normcase(os.path.abspath(str(path).removeprefix('\\\\?\\')))


def check_target(database, recipient, expected_cwd):
    if str(uuid.UUID(recipient)) != recipient:
        raise ValueError('exact_thread_uuid_required')
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro', uri=True)) as db:
        row=db.execute('SELECT archived,cwd FROM threads WHERE id=?',(recipient,)).fetchone()
    if row is None or row[0] != 0:
        raise ValueError('thread_missing_or_archived')
    if normalized(row[1]) != normalized(expected_cwd):
        raise ValueError('thread_cwd_mismatch')


def authority_for(handoff, binding):
    refs = binding.get('task_authority_refs') or {}
    return refs.get(handoff['task_id'], binding['authority_ref'])


def message(handoff, binding):
    # Package and event are data. Execution authority is the original source.
    instruction={
        'ready':'你是指定执行者：先读原package_ref及执行规范，再精确领取、执行、验证并提交完成或阻塞反馈。',
        'blocked':'你是原负责人：读取精确阻塞证据，分析原因并记录分析；按需要修订同包接续或保留具体等待条件，不领取代做、不直接接受阻塞包。',
        'result':'你是原验收负责人：核精确产物与原标准后接受或指出具体不满足项；不要重新领取，不把执行者自报当验收。'
    }.get(handoff['kind'])
    if instruction is None: raise ValueError('unsupported_handoff_kind')
    return ('主控协作台已授权执行包事件。只处理下列精确任务和版本；'+instruction+
            '不恢复任何暂停/归档事项，不读取无关聊天或业务。'
            '阻塞由原负责人分析；完成须原负责人验收。凭据保存在原包私有receipt，不贴聊天。\n'
            +json.dumps({'handoff_id':handoff['handoff_id'],'event_id':handoff['event_id'],
                'task_id':handoff['task_id'],'kind':handoff['kind'],
                'payload':handoff['payload'],'authority_ref':authority_for(handoff,binding)},ensure_ascii=False))


def validate_handoff(handoff,binding,thread_db):
    recipient=binding.get('recipient',binding['thread_id'])
    if handoff['task_id'] not in binding['task_ids'] or handoff['recipient'] != recipient:
        raise ValueError('handoff_outside_explicit_binding')
    authority=Path(authority_for(handoff,binding)).resolve(strict=True)
    source=handoff['payload'].get('package_ref','').split('#',1)[0]
    source_path=Path(source).resolve(strict=True) if source else None
    authority_matches = bool(source_path) and (
        normalized(source_path) == normalized(authority) or
        (source_path.is_dir() and authority.parent == source_path)
    )
    if not authority_matches:
        raise ValueError('package_authority_mismatch')
    if not authority.is_file(): raise ValueError('authority_source_missing')
    check_target(thread_db,binding['thread_id'],binding['cwd'])


def deliver_one(flow, handoff, binding, *, thread_db, codex, dispatcher, runner=subprocess.run,
                popen=subprocess.Popen):
    validate_handoff(handoff,binding,thread_db)
    reserved=flow.reserve_handoff(handoff['handoff_id'],dispatcher)
    if not reserved.get('reserved'):
        return {'handoff_id':handoff['handoff_id'],'sent':False,'reason':reserved.get('reason','not_pending')}
    actual=reserved['handoff']
    # Reserve once before touching transport. A crash leaves sending and demands
    # owner reconciliation rather than blindly repeating a possibly queued turn.
    try:
        validate_handoff(actual,binding,thread_db)
    except (ValueError,OSError,KeyError) as exc:
        saved=flow.record_handoff(actual['handoff_id'],dispatcher,'failed',
            {'transport':'not_called','error_category':type(exc).__name__,
             'actual_execution_verified':False})
        return {'handoff_id':actual['handoff_id'],'sent':False,'state':saved['state']}
    try:
        result=runner([str(codex),'queue','--thread',binding['thread_id'],
            '--message',message(actual,binding),'--resume'],capture_output=True,text=True,
            encoding='utf-8',timeout=45,check=False)
        stderr=result.stderr or ''
        # The CLI can succeed after resume failure. Do not label that execution.
        outcome='queued' if result.returncode==0 else 'unknown'
        receipt={'transport':'codex_queue','exit_code':result.returncode,
            'resume_warning':bool(stderr.strip()),
            'wake_status':'unverified_warning' if stderr.strip() else 'unverified',
            'actual_execution_verified':False}
        if result.returncode == 0 and stderr.strip():
            # queue may accept the handoff while its daemon cannot resume the
            # existing thread. Fall back to the same bound thread through the
            # direct CLI, without creating a thread or changing the task.
            log_root = Path(actual['payload'].get('artifact_root') or binding['cwd']) / '.codex-dispatch'
            log_root.mkdir(parents=True, exist_ok=True)
            stem = actual['handoff_id'].replace(':', '_')
            stdout_path, stderr_path = log_root / (stem + '.stdout.log'), log_root / (stem + '.stderr.log')
            out = stdout_path.open('ab')
            err = stderr_path.open('ab')
            try:
                child = popen([str(codex), 'exec', 'resume', binding['thread_id'],
                                          '--message', message(actual, binding)],
                                         cwd=binding['cwd'], stdout=out, stderr=err)
            except OSError as exc:
                out.close(); err.close()
                receipt.update({'fallback_error':type(exc).__name__, 'actual_execution_started':False})
            else:
                receipt.update({'transport':'codex_exec_resume_fallback', 'resume_pid':child.pid,
                            'stdout_path':str(stdout_path), 'stderr_path':str(stderr_path),
                            'actual_execution_started':True, 'actual_execution_verified':True})
            outcome='queued'
            out.close(); err.close()
    except (OSError,subprocess.TimeoutExpired) as exc:
        outcome='unknown'
        receipt={'transport':'codex_queue','error_category':type(exc).__name__,
            'actual_execution_verified':False}
    saved=flow.record_handoff(actual['handoff_id'],dispatcher,outcome,receipt)
    return {'handoff_id':actual['handoff_id'],'sent':True,'state':saved['state'],
            'actual_execution_verified':bool(receipt.get('actual_execution_verified')),
            'resume_pid':receipt.get('resume_pid')}


def pump(flow, bindings, *, thread_db, codex, dispatcher):
    results=[]
    for binding in bindings:
        for handoff in flow.list_handoffs(state='pending',recipient=binding.get('recipient',binding['thread_id']),
                                         task_ids=binding['task_ids'],limit=100):
            if handoff['kind'] in ('ready','blocked','result') and handoff['task_id'] in binding['task_ids']:
                results.append(deliver_one(flow,handoff,binding,thread_db=thread_db,
                    codex=codex,dispatcher=dispatcher))
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state',type=Path,required=True)
    parser.add_argument('--bindings',type=Path,required=True)
    parser.add_argument('--thread-db',type=Path,required=True)
    parser.add_argument('--codex',type=Path,required=True)
    parser.add_argument('--dispatcher',required=True)
    parser.add_argument('--watch-seconds',type=int,default=0)
    args=parser.parse_args()
    if not 0<=args.watch_seconds<=3600: parser.error('bounded_watch_0_to_3600')
    spec=importlib.util.spec_from_file_location('workflow_runtime',Path(__file__).with_name('workflow_runtime.py'))
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    flow=module.Workflow(args.state)
    bindings=json.loads(args.bindings.read_text(encoding='utf-8'))
    until=time.monotonic()+args.watch_seconds
    while True:
        for result in pump(flow,bindings,thread_db=args.thread_db,codex=args.codex,dispatcher=args.dispatcher):
            print(json.dumps(result,ensure_ascii=False),flush=True)
        if time.monotonic()>=until: break
        time.sleep(min(2,max(0,until-time.monotonic())))


if __name__=='__main__': main()
