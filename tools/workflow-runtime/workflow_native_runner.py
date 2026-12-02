"""Private, bounded governance execution with original hooks and event receipts.

No Desktop endpoint, other chat, shared worker, or arbitrary command capability.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any

from workflow_native_entry import run_owned_turn


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    for attempt in range(5):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 4: raise
            # Only retry this idempotent local metadata replacement, never a
            # native turn, callback, task action or external delivery.
            time.sleep(0.02 * (attempt + 1))


@contextmanager
def _policy_lock(policy_path: Path):
    import msvcrt
    lock = policy_path.with_suffix('.workflow.lock')
    with lock.open('a+b') as stream:
        stream.seek(0)
        if stream.read(1) == b'':
            stream.write(b'0'); stream.flush()
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def _bind_owner(policy_path: Path, session_id: str, marker: str, authority_ref: str) -> None:
    with _policy_lock(policy_path):
        data = json.loads(policy_path.read_text(encoding='utf-8'))
        if session_id in data.get('session_ids', []) or session_id in data.get('responsibility_bindings', {}):
            raise ValueError('ephemeral_hook_binding_already_exists')
        data.setdefault('session_ids', []).append(session_id)
        data.setdefault('responsibility_bindings', {})[session_id] = {
            'kind': 'decision_owner', 'label': '当前治理包临时验收负责人',
            'record_ref': authority_ref, 'workflow_run_marker': marker,
        }
        _write_json(policy_path, data)


def _unbind_owner(policy_path: Path, session_id: str, marker: str) -> None:
    with _policy_lock(policy_path):
        data = json.loads(policy_path.read_text(encoding='utf-8'))
        row = data.get('responsibility_bindings', {}).get(session_id, {})
        if row.get('workflow_run_marker') != marker:
            return
        del data['responsibility_bindings'][session_id]
        data['session_ids'] = [sid for sid in data.get('session_ids', []) if sid != session_id]
        _write_json(policy_path, data)


class NativeRunner:
    def __init__(self, evidence_root: Path, *, codex_executable: str | None = None,
                 context_profile: str = 'package', policy_path: Path | None = None):
        if context_profile not in {'standard', 'package'}:
            raise ValueError('context_profile_must_be_standard_or_package')
        self.evidence_root = evidence_root.resolve()
        self.evidence_root.mkdir(parents=True, exist_ok=True)
        self.codex_executable = codex_executable
        self.context_profile = context_profile
        self.policy_path = (policy_path or (self.evidence_root.parent / 'controller-hook-policy.json')).resolve()
        if not self.policy_path.is_file():
            raise ValueError('hook_policy_missing')

    @staticmethod
    def private_process(command, **kwargs):
        # Process-only supported feature controls; never rewrite shared config.
        command = [command[0], '--disable', 'apps', '--disable', 'shell_tool',
                   '--disable', 'multi_agent', '--disable', 'sleep_tool', '--disable', 'skill_search',
                   '--enable', 'code_mode_host', '-c', 'web_search="disabled"', *command[1:]]
        return subprocess.Popen(command, **kwargs)

    def __call__(self, binding, prompt, tools, handler, on_event=None, *, context_profile=None):
        selected_profile = self.context_profile if context_profile is None else context_profile
        if selected_profile not in {'standard', 'package'}:
            raise ValueError('context_profile_must_be_standard_or_package')
        identity = {key: binding[key] for key in ('task_id', 'actor', 'generation', 'scope_version', 'role')}
        identity['handoff_id'] = binding['source_handoff_id']
        marker = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]
        run_dir = self.evidence_root / marker
        run_dir.mkdir(exist_ok=True)
        # Existing evidence means this exact invocation may have had side effects.
        started = run_dir / 'started.json'
        if started.exists():
            raise ValueError('native_identity_already_attempted_do_not_replay')
        with started.open('x', encoding='utf-8') as stream:
            json.dump({**identity, 'pid': os.getpid(), 'started_at': time.time()}, stream, ensure_ascii=False)
        records = []
        owner_session = None

        def append_record(row):
            records.append(row)
            with (run_dir/'events.jsonl').open('a',encoding='utf-8') as stream:
                stream.write(json.dumps(row,ensure_ascii=False)+'\n')
                stream.flush()

        def event(value):
            nonlocal owner_session
            method, params = value.get('method'), value.get('params', {})
            row = {'method': method, 'observed_at': time.time()}
            for key in ('threadId', 'turnId', 'callId', 'tool'):
                if isinstance(params.get(key), str): row[key] = params[key]
            if method == 'thread/started':
                sid = params.get('thread', {}).get('id')
                row['thread_id'] = sid
                if binding['role'] == 'owner' and isinstance(sid, str):
                    _bind_owner(self.policy_path, sid, marker, binding['authority_ref'])
                    owner_session = sid
                    row['hook_scope_bound'] = True
            if method in ('item/started', 'item/completed'):
                item = params.get('item', {})
                row['item_type'] = item.get('type')
                row['item_id'] = item.get('id')
                # Deliberately no reasoning, message contents or tool arguments.
                if (binding['role'] == 'probe' and item.get('type') == 'agentMessage'
                        and isinstance(item.get('text'), str)):
                    # Public assistant output is needed to diagnose no-action
                    # turns. Never log reasoning items or callback arguments.
                    row['public_text'] = item['text'][:1000]
            if method == 'turn/completed':
                row['status'] = params.get('turn', {}).get('status')
            if method == 'thread/tokenUsage/updated': row['tokenUsage'] = params.get('tokenUsage')
            if method == 'item/tool/call' and type(params.get('outputBytes')) is int:
                row['output_bytes'] = params['outputBytes']
            append_record(row)
            if on_event is not None: on_event(value)

        def controlled_handler(context):
            output = handler(context)
            # Trace side effects by IDs only; claim credentials stay in closure.
            receipt = {'method':'workflow/callback', 'tool':context['tool'],
                       'call_id':context['call_id'], 'turn_id':context['turn_id'],
                       'observed_at':time.time()}
            if isinstance(output, dict):
                for key in ('event_id', 'status', 'claimed', 'path', 'sha256', 'verified'):
                    if key in output: receipt[key] = output[key]
                error = output.get('error')
                if isinstance(error, str) and len(error) <= 160 and all(
                        character.isascii() and (character.isalnum() or character == '_') for character in error):
                    receipt['error'] = error
                if type(output.get('requires_owner')) is bool:
                    receipt['requires_owner'] = output['requires_owner']
            append_record(receipt)
            return output

        if binding['role'] == 'owner':
            prompt = ('验收职责自检：不要只顺着执行者自报改判断。你有依据吗？先核对原标准与实际原产物，'
                      '证据不足时保留未知；这不改变本包权限或要求用户重新解释。\n' + prompt)
        try:
            result = run_owned_turn(binding, prompt, tools, controlled_handler, on_event=event,
                max_tool_calls=20, timeout_seconds=600,
                codex_executable=self.codex_executable, popen_factory=self.private_process,
                context_profile=selected_profile)
            _write_json(run_dir/'receipt.json', result)
            return result
        except Exception as exc:
            _write_json(run_dir/'failure.json', {'error_type':type(exc).__name__,
                'code':str(exc), 'stage':getattr(exc,'stage',None),
                'thread_id':getattr(exc,'thread_id',None), 'turn_id':getattr(exc,'turn_id',None),
                'callback_tool':getattr(exc,'callback_tool',None),
                'callback_error_type':getattr(exc,'callback_error_type',None),
                'callback_error_code':getattr(exc,'callback_error_code',None),
                'effect_status':'unknown_do_not_replay'})
            raise
        finally:
            if owner_session: _unbind_owner(self.policy_path, owner_session, marker)
            _write_json(run_dir/'events.json', records)
