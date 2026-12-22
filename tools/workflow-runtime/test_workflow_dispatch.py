import importlib.util
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('dispatch',Path(__file__).with_name('workflow_dispatch.py'))
dispatch=importlib.util.module_from_spec(spec); spec.loader.exec_module(dispatch)


class Flow:
    def __init__(self,handoff): self.handoff=handoff; self.state='pending'; self.calls=0; self.queries=[]
    def list_handoffs(self,*,state,recipient,task_ids,limit):
        self.queries.append((state,recipient,list(task_ids),limit))
        if state=='pending' and recipient==self.handoff['recipient'] and self.handoff['task_id'] in task_ids:
            return [self.handoff]
        return []
    def reserve_handoff(self,handoff_id,dispatcher):
        if self.state!='pending': return {'reserved':False,'reason':self.state}
        self.state='sending'; return {'reserved':True,'handoff':self.handoff}
    def record_handoff(self,handoff_id,dispatcher,outcome,receipt):
        self.state=outcome; self.receipt=receipt; return {'state':outcome}


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name); self.db=self.root/'threads.sqlite'
        self.thread='01a15f5e-8025-71a2-8622-4f99281a7c94'
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute('CREATE TABLE threads(id TEXT, archived INTEGER, cwd TEXT)')
            db.execute('INSERT INTO threads VALUES(?,0,?)',(self.thread,str(self.root)))
        authority=self.root/'WORKLOG.md'; authority.write_text('explicit scoped authority',encoding='utf8')
        self.binding={'thread_id':self.thread,'cwd':str(self.root),'task_ids':['p1'],
            'authority_ref':str(authority)}
        self.handoff={'handoff_id':'h1','event_id':'e1','task_id':'p1','recipient':self.thread,
            'kind':'ready','payload':{'scope_version':'v1','package_ref':str(authority)}}
        self.flow=Flow(self.handoff)

    def deliver(self,runner,popen=None):
        return dispatch.deliver_one(self.flow,self.handoff,self.binding,thread_db=self.db,
            codex='codex.exe',dispatcher='root',runner=runner,
            **({'popen':popen} if popen is not None else {}))

    def test_queue_is_not_execution_and_no_duplicate(self):
        calls=[]
        def runner(argv,**kw):
            calls.append(argv); self.assertNotIn('shell',kw)
            return SimpleNamespace(returncode=0,stderr='')
        self.assertEqual(self.deliver(runner)['state'],'queued')
        self.assertFalse(self.deliver(runner)['sent'])
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][1:4],['queue','--thread',self.thread])
        self.assertFalse(self.flow.receipt['actual_execution_verified'])

    def test_logical_recipient_is_scoped_but_queue_uses_bound_thread(self):
        self.binding['recipient']='legacy-actor'
        self.handoff['recipient']='legacy-actor'
        calls=[]
        def runner(argv,**kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=0,stderr='')
        original=dispatch.deliver_one
        with patch.object(dispatch,'deliver_one',side_effect=lambda flow,handoff,binding,**kwargs:
                original(flow,handoff,binding,runner=runner,**kwargs)):
            result=dispatch.pump(self.flow,[self.binding],thread_db=self.db,codex='codex.exe',
                dispatcher='explicit-dispatcher')
        self.assertEqual(self.flow.queries,[('pending','legacy-actor',['p1'],100)])
        self.assertEqual(result[0]['state'],'queued')
        self.assertEqual(calls[0][1:4],['queue','--thread',self.thread])

    def test_alias_does_not_expand_declared_task_scope(self):
        self.binding['recipient']='legacy-actor'
        self.handoff['recipient']='legacy-actor'
        self.handoff['task_id']='outside-task'
        with self.assertRaisesRegex(ValueError,'explicit_binding'):
            dispatch.validate_handoff(self.handoff,self.binding,self.db)
        self.assertEqual(self.flow.state,'pending')

    def test_alias_recipient_requires_exact_match(self):
        self.binding['recipient']='legacy-actor'
        self.handoff['recipient']='another-actor'
        with self.assertRaisesRegex(ValueError,'explicit_binding'):
            dispatch.validate_handoff(self.handoff,self.binding,self.db)
        self.assertEqual(self.flow.state,'pending')

    def test_timeout_remains_unknown_no_retry(self):
        calls=[]
        def runner(*args,**kwargs):
            calls.append(1); raise subprocess.TimeoutExpired('codex',45)
        self.assertEqual(self.deliver(runner)['state'],'unknown')
        self.assertFalse(self.deliver(runner)['sent']); self.assertEqual(len(calls),1)

    def test_resume_warning_does_not_erase_queue_acceptance(self):
        class Child: pid=4321
        calls=[]
        def popen(argv, **kwargs):
            calls.append(argv); return Child()
        self.assertEqual(self.deliver(lambda *a,**k:SimpleNamespace(returncode=0,stderr='resume failed'), popen)['state'],'queued')
        self.assertTrue(self.flow.receipt['resume_warning'])
        self.assertTrue(self.flow.receipt['actual_execution_verified'])
        self.assertEqual(self.flow.receipt['resume_pid'], 4321)
        self.assertEqual(calls[0][0:3], ['codex.exe', 'exec', 'resume'])

    def test_archive_or_cwd_refused_before_reservation(self):
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db: db.execute('UPDATE threads SET archived=1')
        with self.assertRaisesRegex(ValueError,'archived'): self.deliver(None)
        self.assertEqual(self.flow.state,'pending')
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db: db.execute('UPDATE threads SET archived=0,cwd=?',('elsewhere',))
        with self.assertRaisesRegex(ValueError,'cwd_mismatch'): self.deliver(None)

    def test_scope_refused_before_reservation(self):
        self.binding['task_ids']=['another']
        with self.assertRaisesRegex(ValueError,'explicit_binding'): self.deliver(None)
        self.assertEqual(self.flow.state,'pending')

    def test_interrupted_sending_not_replayed(self):
        self.flow.state='sending'
        self.assertFalse(self.deliver(None)['sent'])
        self.assertEqual(self.flow.state,'sending')

    def test_wrong_authority_refused(self):
        other=self.root/'other.md'; other.write_text('not authority',encoding='utf8')
        self.handoff['payload']['package_ref']=str(other)
        with self.assertRaisesRegex(ValueError,'authority_mismatch'): self.deliver(None)
        self.assertEqual(self.flow.state,'pending')

    def test_reserved_payload_checked_again(self):
        original=self.flow.reserve_handoff
        def reserve(*args):
            result=original(*args)
            result['handoff']={**result['handoff'],'recipient':'00000000-0000-0000-0000-000000000000'}
            return result
        self.flow.reserve_handoff=reserve
        result=self.deliver(None)
        self.assertFalse(result['sent']); self.assertEqual(result['state'],'failed')


if __name__=='__main__': unittest.main()
