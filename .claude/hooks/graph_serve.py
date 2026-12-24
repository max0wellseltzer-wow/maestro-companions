"""Start graphify's MCP server for the workspace this file is in, on any PC.

    .mcp.json runs it:  python -B .claude/hooks/graph_serve.py

.mcp.json used to name the python graphify was installed with by its whole path on one PC
(C:/Users/Max/AppData/...), so the server started nowhere else: not for another user, not on Linux, not in a
cloud session. This finds that python where uv keeps it on Windows, Linux and macOS, or from the `graphify`
program on PATH, and runs `graphify.serve` on the workspace's graph with this process's own input and output,
which is how an MCP server talks. With no graphify installed it says so on stderr and ends with 1; the session
then starts without the graph tools, as it did before. Standard library only.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HOMES = ["AppData/Roaming/uv/tools/graphifyy/Scripts/python.exe", ".local/share/uv/tools/graphifyy/bin/python",
         "Library/Application Support/uv/tools/graphifyy/bin/python"]


def graphify_python(home: Path, on_path: str | None) -> str | None:
    """The python that has graphify: uv's tool folder first, then the first line of the `graphify` script."""
    for place in HOMES:
        if (home / place).is_file():
            return str(home / place)
    if on_path and Path(on_path).is_file():
        beside = [Path(on_path).resolve().parent / name for name in ("python.exe", "python")]
        first = Path(on_path).read_bytes()[:300].splitlines()[:1]
        named = [Path(first[0][2:].decode("utf-8", "replace").strip())] if first and first[0].startswith(b"#!") else []
        return next((str(path) for path in named + beside if path.is_file()), None)
    return None


def workspace(here: Path) -> Path:
    """The workspace: the folder above .claude/hooks/ once copied; in GithubMaster, where the graph is."""
    return next((folder for folder in here.parents if (folder / "graphify-out").is_dir() or (folder / ".mcp.json").is_file()),
                here.parents[2])


def selftest() -> int:
    import tempfile
    bad, home = [], Path(tempfile.mkdtemp())
    bad += ["a python was named where none is"] * (graphify_python(home, None) is not None)
    tool = home / HOMES[1]
    tool.parent.mkdir(parents=True)
    tool.write_text("", encoding="utf-8")
    bad += ["uv's python was not found"] * (graphify_python(home, None) != str(tool))
    other = Path(tempfile.mkdtemp())
    (other / "py").write_text("", encoding="utf-8")
    (other / "graphify").write_text(f"#!{(other / 'py').as_posix()}\nimport graphify\n", encoding="utf-8")
    bad += ["the script's first line was not followed"] * (graphify_python(Path(tempfile.mkdtemp()), str(other / "graphify")) != str(other / "py"))
    repo = Path(tempfile.mkdtemp())
    (repo / ".claude" / "hooks").mkdir(parents=True)
    (repo / ".mcp.json").write_text("{}", encoding="utf-8")
    bad += ["the workspace was not found from .claude/hooks"] * (workspace(repo / ".claude" / "hooks" / "graph_serve.py") != repo)
    for item in bad:
        print("  " + item)
    print("GRAPH SERVE FAILED" if bad else "GRAPH SERVE OK (uv on 3 systems, then the graphify script's own python)")
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--selftest"]:
        sys.exit(selftest())
    python = graphify_python(Path.home(), shutil.which("graphify"))
    if not python:
        sys.exit("graph_serve: graphify is not installed (uv tool install graphifyy[mcp]); the graph tools are off")
    graph = workspace(Path(__file__).resolve()) / "graphify-out" / "graph.json"
    sys.exit(subprocess.call([python, "-m", "graphify.serve", str(graph)], env=dict(os.environ)))
