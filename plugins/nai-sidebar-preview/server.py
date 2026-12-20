"""Read-only desktop task overview over MCP stdio."""
import hashlib
import json
import desktop
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UI_PATH = ROOT / "ui" / "index.html"
UI_REVISION = hashlib.sha256(UI_PATH.read_bytes()).hexdigest()[:12]
UI_URI_BASE = "ui://nai-sidebar-preview/home"
UI_URI = f"{UI_URI_BASE}-{UI_REVISION}"
MIME = "text/html;profile=mcp-app"
TOOL_NAME = "open_nai_console_preview"
FIELDS = {k:{"type":"string","maxLength":160} for k in ("q","status","worker","task_id","project")}
FIELDS["plugin"]={"type":"string","enum":["art-review"]}
FIELDS.update(before={"type":"integer","minimum":0,"maximum":2**53-1},
              offset={"type":"integer","minimum":0,"maximum":10000000},
              limit={"type":"integer","minimum":1,"maximum":100})

def process(method, params):
    if method == "initialize":
        requested = params.get("protocolVersion")
        supported = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
        return {
            "protocolVersion": requested if requested in supported else "2025-11-25",
            "serverInfo": {"name": "nai-sidebar-preview", "version": "1.0.0"},
            "capabilities": {"tools": {}, "resources": {}},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        # No model-visible action; the global entrypoint can still invoke it.
        return {"tools": [{
            "name": TOOL_NAME,
            "title": "奈主控台",
            "description": "Read local task status and role report counts.",
            "inputSchema": {"type": "object", "properties": FIELDS, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "_meta": {
                "ui": {"resourceUri": UI_URI, "visibility": ["app"]},
                "openai/ui": {"entrypoints": [{"type": "global"}]},
            },
        }]}
    if method == "tools/call":
        args = params.get("arguments", {})
        if params.get("name") != TOOL_NAME or not isinstance(args,dict) or args.keys()-FIELDS.keys():
            raise ValueError("Invalid task query")
        if "plugin" in args and args!={"plugin":"art-review"}:
            raise ValueError("Invalid plugin query")
        for key,value in args.items():
            rule = FIELDS[key]
            if rule["type"] == "integer":
                if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                    raise ValueError("Invalid page")
            elif not isinstance(value,str) or len(value)>160:
                raise ValueError("Invalid filter")
        return {"content": [{"type": "text", "text": "奈主控台 · 只读概览"}], "structuredContent": desktop.read(args)}
    if method == "resources/list":
        return {"resources": [{"uri": UI_URI, "name": "奈主控台", "mimeType": MIME}]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        requested_uri = params.get("uri")
        # Existing Codex MCP Apps can keep the previous URI in an open sidebar
        # instance. Serve current bytes for the base URI and older hashed
        # revisions so reopening the existing entry does not pin stale HTML.
        if not isinstance(requested_uri, str) or not (
            requested_uri == UI_URI_BASE or requested_uri == UI_URI
            or requested_uri.startswith(UI_URI_BASE + "-")
        ):
            raise ValueError("Unknown resource.")
        return {"contents": [{
            "uri": requested_uri, "mimeType": MIME,
            "text": UI_PATH.read_text(encoding="utf-8"),
            "_meta": {"ui": {"csp": {"connectDomains": [], "resourceDomains": []}}},
        }]}
    raise KeyError(method)

def handle(message):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request."}}
    if "id" not in message:
        return None
    response = {"jsonrpc": "2.0", "id": message["id"]}
    try:
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("Parameters must be an object.")
        response["result"] = process(message["method"], params)
    except (OSError,UnicodeError):
        response["error"] = {"code": -32603, "message": "侧栏资源读取失败，请检查安装完整性后重新连接"}
    except ValueError as exc:
        response["error"] = {"code": -32602, "message": str(exc)}
    except KeyError:
        response["error"] = {"code": -32601, "message": "Method not found."}
    return response

if __name__ == "__main__":
    desktop.start()
    for raw in sys.stdin.buffer:
        try:
            response = handle(json.loads(raw))
        except (ValueError, UnicodeDecodeError):
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON."}}
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=True) + "\n")
            sys.stdout.flush()

    desktop.shutdown()
