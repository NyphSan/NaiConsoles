"""On-demand loopback board; evidence is read-only and limited to this task root."""
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, unquote
import argparse
import ipaddress
import json

from progress_store import (
    ConflictError,
    IdentityError,
    PROGRESS_ROOT,
    board_progress,
    ValidationError,
    import_inbox_reports,
    submit_report,
)

ROOT=Path(__file__).resolve().parent
ARTIFACTS=(ROOT/'examples'/'evidence').resolve()


def _loopback_host(value):
 try:
  parsed=urlsplit('//' + value)
  host=parsed.hostname
  return bool(host) and (host.lower() == 'localhost' or ipaddress.ip_address(host).is_loopback)
 except ValueError:
  return False


def _board_cards():
 raw=(ROOT/'board-data.js').read_text(encoding='utf-8')
 prefix='window.BOARD_DATA='
 if not raw.startswith(prefix): raise ValueError('board-data.js format is invalid')
 data=json.loads(raw[len(prefix):].strip().rstrip(';'))
 cards=data.get('cards')
 if not isinstance(cards,list): raise ValueError('board cards are invalid')
 return cards


def _unique_object(pairs):
 result={}
 for key,value in pairs:
  if key in result:raise ValueError('duplicate JSON object key')
  result[key]=value
 return result


def _resolve_evidence_path(raw_path):
 relative=Path(raw_path)
 if relative.is_absolute() or '..' in relative.parts:raise ValueError('evidence path must be relative to evidence/')
 candidate=(ARTIFACTS/relative).resolve(strict=False)
 if not candidate.is_relative_to(ARTIFACTS):raise ValueError('outside evidence scope')
 candidate=candidate.resolve(strict=True)
 if not candidate.is_relative_to(ARTIFACTS) or not candidate.is_file():raise ValueError('outside evidence scope')
 if candidate.suffix.lower() not in {'.md','.json','.txt','.py','.js','.css','.html'}:raise ValueError('unsupported evidence type')
 return candidate


def _resolve_static_target(request_path):
 decoded_path=unquote(request_path)
 first=decoded_path.lstrip('/').split('/',1)[0].lower()
 if first in {'progress','var','config'}:raise PermissionError('private runtime/config path')
 target=(ROOT/decoded_path.lstrip('/')).resolve()
 if not target.is_relative_to(ROOT) or target.is_dir() and decoded_path!='/':raise PermissionError('static path is outside board root')
 return target


class Handler(SimpleHTTPRequestHandler):
 def __init__(self,*args,**kwargs):super().__init__(*args,directory=str(ROOT),**kwargs)
 def _json(self,status,value):
  raw=json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8')
  self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
 def _local_request_error(self):
  if not _loopback_host(self.headers.get('Host','')) or not ipaddress.ip_address(self.client_address[0]).is_loopback:
   return 'Loopback clients only'
  origin=self.headers.get('Origin')
  if origin:
   try:
    parsed=urlsplit(origin)
    expected=urlsplit('http://' + self.headers['Host'])
    if parsed.scheme!='http' or not parsed.hostname or not _loopback_host(parsed.netloc) or parsed.netloc.lower()!=expected.netloc.lower():
     return 'Origin must match this local board'
   except (KeyError,ValueError):
    return 'Origin must match this local board'
  return None
 def do_GET(self):
  u=urlsplit(self.path)
  if u.path=='/api/board':
   try:self._json(200,dict({'schema_version':1,'cards':_board_cards()},**board_progress()))
   except (OSError,ValueError,RuntimeError) as exc:self._json(500,{'error':str(exc)})
   return
  if u.path=='/evidence':
   try:
    p=_resolve_evidence_path(parse_qs(u.query).get('path',[''])[0])
    raw=p.read_bytes()
    self.send_response(200);self.send_header('Content-Type','text/plain; charset=utf-8');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
   except (OSError,ValueError):self.send_error(403,'Evidence is outside the authorized artifact root or missing')
   return
  decoded_path=unquote(u.path)
  try:target=_resolve_static_target(decoded_path)
  except PermissionError as exc:self.send_error(403,str(exc));return
  super().do_GET()
 def do_HEAD(self):
  if self._local_request_error():return self.send_error(403)
  if self.path!="/api/progress":return self.send_error(404)
  self.send_response(200)
  self.send_header("X-Nai-Access","report-submission")
  self.end_headers()
 def do_POST(self):
  path=urlsplit(self.path).path
  if path not in {'/api/progress','/api/import-inbox'}:self.send_error(404);return
  local_error=self._local_request_error()
  if local_error:self.send_error(403,local_error);return
  if self.headers.get('Transfer-Encoding'):
   self.send_error(400,'Transfer-Encoding is unsupported');return
  if path=='/api/import-inbox':
   try:size=int(self.headers.get('Content-Length','0'))
   except ValueError:self.send_error(400,'Content-Length is invalid');return
   if size!=0:self.send_error(400,'Inbox import does not accept a request body');return
   try:
    self._json(200,import_inbox_reports())
   except (OSError,ValueError,RuntimeError) as exc:self._json(500,{'ok':False,'error':str(exc)})
   return
  try:
   size=int(self.headers.get('Content-Length',''))
   if size<0 or size>2*1024*1024:raise ValidationError('payload exceeds 2 MiB')
   raw=self.rfile.read(size)
   if len(raw)!=size:raise ValidationError('incomplete request body')
   payload=json.loads(raw.decode('utf-8-sig'),object_pairs_hook=_unique_object)
   result=submit_report(payload,raw_size=size)
   self._json(200,result)
  except (ValueError,UnicodeDecodeError,json.JSONDecodeError) as exc:self._json(400,{'error':str(exc)})
  except ValidationError as exc:self._json(400,{'error':str(exc)})
  except IdentityError as exc:self._json(403,{'error':str(exc)})
  except ConflictError as exc:self._json(409,{'error':str(exc)})
  except OSError as exc:self._json(500,{'error':str(exc)})
 def end_headers(self):
  self.send_header('Cache-Control','no-store')
  super().end_headers()
if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('--port',type=int,default=8768);args=parser.parse_args()
 if not 1<=args.port<=65535: parser.error('--port must be between 1 and 65535')
 print(f'Board: http://127.0.0.1:{args.port}',flush=True)
 ThreadingHTTPServer(('127.0.0.1',args.port),Handler).serve_forever()
