"""Bounded stdio client for the installed control-console plugin. No model calls."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import queue
import subprocess
import threading
import hashlib
import os
import re


class MCPClient:
    def __init__(self, plugin_root: Path):
        root = plugin_root.resolve(strict=True)
        self.plugin_root=root
        config = json.loads((root / '.mcp.json').read_text(encoding='utf-8'))['mcpServers']['control_console']
        self.project_root=Path(config['cwd']).resolve(strict=True)
        self.binding=hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest()
        args = [str(v).replace('${PLUGIN_ROOT}', str(root)) for v in config['args']]
        self.process = subprocess.Popen([config['command'], *args], cwd=config['cwd'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding='utf-8', bufsize=1)
        self.responses = queue.Queue()
        self.sequence = 0
        def reader():
            try:
                for line in self.process.stdout:
                    self.responses.put(line)
            finally:
                self.responses.put(None)
        self.reader = threading.Thread(target=reader, daemon=True)
        self.reader.start()
        self.request('initialize', {'protocolVersion':'2024-11-05', 'capabilities':{},
            'clientInfo':{'name':'control-console-local-client','version':'0.4.0'}})
        self.process.stdin.write(json.dumps({'jsonrpc':'2.0','method':'notifications/initialized'})+'\n')
        self.process.stdin.flush()

    def request(self, method, params=None, *, timeout=20):
        self.sequence += 1
        self.process.stdin.write(json.dumps({'jsonrpc':'2.0','id':self.sequence,
            'method':method,'params':params or {}},ensure_ascii=True)+'\n')
        self.process.stdin.flush()
        try:
            line = self.responses.get(timeout=timeout)
        except queue.Empty:
            self.close()
            raise RuntimeError('mcp_response_timeout') from None
        if line is None:
            raise RuntimeError('mcp_server_closed')
        result = json.loads(line)
        if result.get('id') != self.sequence or 'error' in result:
            raise RuntimeError('mcp_protocol_error')
        return result['result']

    def call(self, name, arguments):
        side_effect_tools={'workflow_submit','workflow_submit_package','workflow_claim',
            'workflow_start','workflow_report','workflow_accept','workflow_recover','workflow_progress',
            'workflow_reject_result','workflow_block','workflow_analyze_blocked','workflow_revise','workflow_board_flush',
            'workflow_dispatch_flush','workflow_board_reconcile','workflow_set_execution_authorization',
            'workflow_checkpoint','workflow_set_entry_requirements','workflow_write_artifact',
            'workflow_original_entry_readback'}
        timeout=90 if name in side_effect_tools else 20
        if name=='intake_control' and arguments.get('action')=='start': timeout=90
        result = self.request('tools/call', {'name':name,'arguments':arguments},timeout=timeout)
        if result.get('isError'):
            raise RuntimeError('mcp_tool_rejected: '+result['content'][0]['text'])
        return result.get('structuredContent', json.loads(result['content'][0]['text']))

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try: self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=5)
        self.process.stdout.close()

    def __enter__(self): return self
    def __exit__(self, *_): self.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plugin-root', type=Path, default=Path(__file__).parent)
    parser.add_argument('--call')
    parser.add_argument('--input', type=Path)
    parser.add_argument('--action', choices=['read-package','read-skill','claim','start','progress','block','report'])
    parser.add_argument('--task-id')
    parser.add_argument('--actor')
    parser.add_argument('--receipt',type=Path)
    parser.add_argument('--result-file',type=Path)
    parser.add_argument('--input-file',type=Path)
    args=parser.parse_args()
    with MCPClient(args.plugin_root) as client:
        if args.action:
            result=package_action(client,args.action,receipt=args.receipt,
                task_id=args.task_id,actor=args.actor,result_file=args.result_file,
                input_file=args.input_file,task_id_for_read=args.task_id)
        elif args.call and args.input:
            result=client.call(args.call,json.loads(args.input.read_text(encoding='utf-8')))
        else: parser.error('use --action with receipt, or --call with input')
    print(json.dumps(result,ensure_ascii=True))


def package_action(client,action,*,receipt=None,task_id=None,actor=None,result_file=None,
                   input_file=None,task_id_for_read=None):
    if action == 'read-skill':
        skill = (Path(client.plugin_root) / 'skills/control-console/SKILL.md').resolve(strict=True)
        skill.relative_to(client.plugin_root)
        return {'path':str(skill),'text':skill.read_text(encoding='utf-8')}
    if action == 'read-package':
        if not task_id_for_read:
            raise ValueError('task_id_required')
        projection=client.call('workflow_board_list',{'task_ids':[task_id_for_read]})
        rows=projection.get('tasks',[]) if isinstance(projection,dict) else []
        if len(rows)!=1 or rows[0].get('task_id')!=task_id_for_read:
            raise ValueError('exact_task_package_not_found')
        package_ref=rows[0].get('package_ref')
        if not isinstance(package_ref,str) or not package_ref.strip():
            raise ValueError('package_reference_unavailable')
        source, anchor = _readable_package_path(client.project_root,package_ref)
        full=source.read_text(encoding='utf-8')
        text=full
        if anchor:
            text=_markdown_section(full,anchor)
        return {'task_id':task_id_for_read,'source':str(source),'anchor':anchor,'text':text}
    if receipt is None: raise ValueError('private_receipt_required')
    receipt=Path(receipt)
    if receipt.is_symlink(): raise ValueError('receipt_symlink_refused')
    receipt=receipt.resolve()
    receipt.relative_to(client.project_root)
    receipt.parent.mkdir(parents=True,exist_ok=True)
    lock=receipt.with_suffix(receipt.suffix+'.lock')
    fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    try:
        if action=='claim':
            if not task_id or not actor: raise ValueError('task_and_actor_required')
            if receipt.exists():
                data=json.loads(receipt.read_text(encoding='utf-8'))
                if data.get('binding')!=client.binding or data.get('task_id')!=task_id or data.get('actor')!=actor:
                    raise ValueError('receipt_binding_mismatch')
                status=client.call('workflow_status',{'task_id':task_id})
                return {'task_id':task_id,'status':status.get('status'),'receipt_exists':True,'claimed':False}
            # Reserve this path before RPC. A crash after claim still requires explicit owner recovery.
            data={'binding':client.binding,'task_id':task_id,'actor':actor,'status':'claim_requesting'}
            with receipt.open('x',encoding='utf-8') as stream: json.dump(data,stream)
            os.chmod(receipt,0o600)
            value=client.call('workflow_claim',{'task_id':task_id,'actor':actor})
            if not value.get('claimed'):
                receipt.unlink()
                return value
            data.update(claim_token=value['claim_token'],scope_version=value['scope_version'],
                generation=value['generation'],status='claimed')
            save_receipt(receipt,data)
            return {k:v for k,v in value.items() if k!='claim_token'}|{'receipt_saved':True}
        data=json.loads(receipt.read_text(encoding='utf-8'))
        if data.get('binding')!=client.binding or not data.get('claim_token'):
            raise ValueError('receipt_binding_or_token_invalid')
        if task_id is not None and task_id!=data.get('task_id'):
            raise ValueError('receipt_task_mismatch')
        if actor is not None and actor!=data.get('actor'):
            raise ValueError('receipt_actor_mismatch')
        arguments={k:data[k] for k in ('task_id','actor','claim_token')}
        if action in ('progress','block'):
            if input_file is None: raise ValueError('input_file_required')
            body_path=Path(input_file).resolve(strict=True)
            body_path.relative_to(client.project_root)
            body=json.loads(body_path.read_text(encoding='utf-8'))
            required={'action','evidence','next_action'} if action=='progress' else {'blocker','evidence','last_valid_action','next_action'}
            if not isinstance(body,dict) or set(body)!=required or any(
                    not isinstance(value,str) or not value.strip() or len(value)>4096 for value in body.values()):
                raise ValueError('input_file_invalid_shape')
            arguments.update(body)
            name='workflow_progress' if action=='progress' else 'workflow_block'
        elif action=='report':
            if result_file is None: raise ValueError('result_file_required')
            result_path=Path(result_file).resolve(strict=True)
            result_path.relative_to(client.project_root)
            arguments['result']=json.loads(result_path.read_text(encoding='utf-8'))
            if arguments['result'].get('scope_version')!=data['scope_version']:
                raise ValueError('result_scope_mismatch')
            name='workflow_report'
        else:
            name='workflow_start'
        value=client.call(name,arguments)
        data['status']=value.get('status');save_receipt(receipt,data)
        return {k:value[k] for k in ('task_id','status','idempotent') if k in value}
    finally:
        os.close(fd)
        lock.unlink()


def _readable_package_path(project_root: Path, package_ref: str) -> tuple[Path,str]:
    path_text, _, anchor=package_ref.partition('#')
    if not path_text:
        raise ValueError('package_reference_invalid')
    source=Path(path_text).expanduser()
    if not source.is_absolute():
        source=project_root/source
    source=source.resolve(strict=True)
    source.relative_to(project_root)
    if not source.is_file():
        raise ValueError('package_reference_not_file')
    return source,anchor.strip()


def _markdown_section(text: str, anchor: str) -> str:
    lines=text.splitlines(keepends=True)
    start=None
    level=None
    for index,line in enumerate(lines):
        match=re.match(r'^(#{1,6})\s+(.+?)\s*#*\s*$',line.rstrip('\r\n'))
        if match and match.group(2).strip(' `')==anchor:
            start=index;level=len(match.group(1));break
    if start is None:
        raise ValueError('package_anchor_not_found')
    end=len(lines)
    for index in range(start+1,len(lines)):
        match=re.match(r'^(#{1,6})\s+',lines[index])
        if match and len(match.group(1))<=level:
            end=index;break
    preamble_end=start
    for index,line in enumerate(lines[:start]):
        match=re.match(r'^(#{1,6})\s+',line)
        if match and len(match.group(1))==level:
            preamble_end=index;break
    preamble=''.join(lines[:preamble_end])
    section=''.join(lines[start:end])
    return preamble+section


def save_receipt(path,data):
    temporary=path.with_suffix(path.suffix+'.tmp')
    with temporary.open('x',encoding='utf-8') as stream:
        json.dump(data,stream);stream.flush();os.fsync(stream.fileno())
    os.chmod(temporary,0o600)
    os.replace(temporary,path)


if __name__=='__main__': main()
