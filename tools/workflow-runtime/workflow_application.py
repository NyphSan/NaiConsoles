"""Compose the original task state machine, private executor, hooks and board.

This entry only runs explicit task bindings from its supplied authorized config.
It never discovers business tasks or resumes existing chats.
"""
from __future__ import annotations
import argparse
import importlib.util
import json
from pathlib import Path
import sys
import time

from workflow_agent_executor import WorkflowAgentExecutor
from workflow_native_runner import NativeRunner, _write_json


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Application:
    def __init__(self, evidence_root, *, board_bindings=None, board_roles=None, board_cli=None,
                 hook_policy=None):
        self.root = Path(__file__).resolve().parents[2]
        self.evidence = Path(evidence_root).resolve()
        self.evidence.mkdir(parents=True, exist_ok=True)
        board_module = _load('workflow_app_board_sync', self.root/'plugins/control-console/board_sync.py')
        self.board = board_module.BoardSync(self.root,
            Path(board_bindings or self.root/'var/config/board-bindings.json'),
            roles_path=Path(board_roles or self.root/'var/board/roles.json'),
            cli_path=Path(board_cli or self.root/'web-board/submit_progress.py'))
        self.native = NativeRunner(self.evidence/'native',
            policy_path=Path(hook_policy or self.root/'var/config/controller-hook-policy.json'))
        prior=self.evidence/'execution-calls.json'
        self.calls=json.loads(prior.read_text(encoding='utf-8')) if prior.exists() else []
        if not isinstance(self.calls,list): raise ValueError('execution_history_invalid')

    def executor_factory(self, flow, config):
        def executor(handoff, binding):
            def native(binding, prompt, tools, handler, on_event=None):
                def callback(context):
                    result = handler(context)
                    # Board delivery failure cannot erase an already committed
                    # task action or cause the action to be repeated.
                    if isinstance(result, dict) and result.get('event_id'):
                        self.sync(flow, handoff['task_id'])
                    return result
                return self.native({**binding,'source_handoff_id':handoff['handoff_id']},
                                   prompt, tools, callback, on_event=on_event)
            started = time.time()
            try:
                result = WorkflowAgentExecutor(flow, native_runner=native)(handoff, binding)
                self.calls.append({'task_id':handoff['task_id'], 'kind':handoff['kind'],
                    'handoff_id':handoff['handoff_id'], 'started_at':started,
                    'finished_at':time.time(), 'receipt':result})
                _write_json(self.evidence/'execution-calls.json', self.calls)
                return result
            except Exception as exc:
                self.calls.append({'task_id':handoff['task_id'], 'kind':handoff['kind'],
                    'handoff_id':handoff['handoff_id'], 'started_at':started,
                    'finished_at':time.time(), 'error_type':type(exc).__name__, 'code':str(exc)})
                _write_json(self.evidence/'execution-calls.json', self.calls)
                raise
        return executor

    def sync(self, flow, task_id):
        try:
            value = self.board.sync_after_change(flow, task_id)
        except Exception as exc:
            value = {'status':'board_attention', 'error_type':type(exc).__name__}
        _write_json(self.evidence/'board-latest.json', value)
        return value

    def after_tick(self, flow, tick):
        for task in sorted({x['task_id'] for x in tick.get('processed', [])}): self.sync(flow, task)
        _write_json(self.evidence/'last-tick.json', tick)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--evidence-root', type=Path, required=True)
    parser.add_argument('--max-runtime-seconds', type=float, default=1800)
    parser.add_argument('--board-bindings', type=Path)
    parser.add_argument('--board-roles', type=Path)
    parser.add_argument('--board-cli', type=Path)
    parser.add_argument('--hook-policy', type=Path)
    args = parser.parse_args()
    from workflow_service import run_service
    app = Application(args.evidence_root, board_bindings=args.board_bindings,
        board_roles=args.board_roles, board_cli=args.board_cli, hook_policy=args.hook_policy)
    result = run_service(args.config, executor_factory=app.executor_factory,
                         after_tick=app.after_tick, max_runtime_seconds=args.max_runtime_seconds)
    _write_json(args.evidence_root/'service-result.json', result)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__': main()
