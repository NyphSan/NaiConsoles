"""Build a single host configuration without changing a client's receipt binding."""
import argparse
import json
from pathlib import Path


def combine(source, board, ui_root):
    source = source.resolve(strict=True)
    original = json.loads(source.read_text(encoding="utf-8-sig"))
    if set(original["mcpServers"]) != {"control_console"}:
        raise ValueError("Expected a single existing workflow service")
    control = dict(original["mcpServers"]["control_console"])
    token = "$" + "{PLUGIN_ROOT}"
    plugin = source.parent.as_posix()
    root = Path(control["cwd"].replace(token, plugin)).resolve(strict=True)
    args = [arg.replace(token, plugin) for arg in control["args"]]
    for flag in ("--state", "--project-root"):
        if args.count(flag) != 1 or args[-1] == flag:
            raise ValueError("Missing or duplicate workspace binding")
    if not Path(control["cwd"].replace(token, plugin)).is_absolute():
        raise ValueError("Require an absolute workflow cwd")
    if (root / args[args.index("--project-root")+1]).resolve(strict=True) != root:
        raise ValueError("Project root must match the service working directory")
    state = (root / args[args.index("--state")+1]).resolve(strict=True)
    board = board.resolve(strict=True)
    entry = (ui_root / "scripts/workspace_sidebar.py").resolve(strict=True)
    if (not state.is_relative_to(root) or not state.is_file() or not board.is_relative_to(root)
            or not board.is_dir() or not entry.is_file()):
        raise ValueError("Invalid workspace data or sidebar entry")
    for index, arg in enumerate(args):
        if arg.endswith("/server.py") and Path(arg).is_absolute() and Path(arg).is_relative_to(root):
            args[index] = Path(arg).relative_to(root).as_posix()
    control.update(args=args, cwd=root.as_posix())
    script = entry.relative_to(root) if entry.is_relative_to(root) else entry
    side = dict(command=control["command"], cwd=root.as_posix(), args=[
        "-X", "utf8", "-B", script.as_posix(), "--project-root", root.as_posix(),
        "--state", state.as_posix(), "--board", board.as_posix()])
    return {"mcpServers": {"control_console": control, "nai_sidebar_preview": side}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-config", required=True, type=Path)
    parser.add_argument("--board", required=True, type=Path)
    parser.add_argument("--ui-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", required=True, type=Path)
    opts = parser.parse_args()
    cfg = combine(opts.client_config, opts.board, opts.ui_root)
    with opts.output.open("x", encoding="utf8") as out:
        json.dump(cfg, out, indent=2, ensure_ascii=False)
        out.write("\n")
