"""SessionStart hook: print what already exists in this repo, from graphify's graph, so a session knows
before it builds. Installed by graphify.base+map as .claude/hooks/graph_map.py. Standard library only.

First, what the repo is, from the first words of its README. Then one line per code file, most connected
first: the folder, the file, what its first docstring says it is
for, and the functions and classes in it. At most CAP bytes; what does not fit is counted, and the session
is told how to ask the graph for it. Before printing it waits for graph_fresh.py (graphify.base) to bring
the graph up to date, so the map is as fresh as the files and costs no model call.

Printed when a session starts, and again after a clear or a compaction, which take it out of what the
session holds. Not when a session is resumed or forked: it still holds the map it was given, and the whole
map again is CAP bytes paid twice (said). Those get one line that says how to ask the graph.

Measured on 2026-11-18 over every GithubMaster transcript (3,560 requests). Bytes are counted; tokens are
bytes / 3.6, an estimate.
- The map rode in 2,282 requests: 18.4 MB, about 5.1M tokens read from cache, about 0.23% of the cost. It
  stays whole. Max doubled its cap to 16,000 bytes on 2026-11-19, so every code file fits.
- Sent as an image (sutra-glyph, ceil(w/28)*ceil(h/28) tokens) the map costs more than as text at 13 px
  (about 3,159 against 2,957 tokens) and only saves at 8 to 10 px, where exact names are misread silently;
  and a SessionStart hook can give a session text only. So it stays text.
- The graphify skill (52,603 B) was loaded by the model itself twice, to learn how to ask the graph, and was
  then carried by 542 requests: 28.5 MB, about 7.9M tokens, more than the map ever cost. So the map says the
  commands are all it takes.
- `graphify query` answers at its default budget (2,000 tokens) ran to 6.6 to 12.7 KB. At 600 the nodes listed
  first were the same in five questions out of five (two of them neither budget answered), at about 2.5 KB.
  So the map's query carries `--budget 600`.
- A name defined in COMMON files or more (install 22, main 17, selftest 15, git 11) says nothing about any one
  of them; it is left out, as graph_repos.py leaves out one-word names, and more files fit under CAP. The
  room for files is CAP less the two opening lines as printed, so the map never runs past CAP.

    --selftest
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = next((p for p in HERE.parents if (p / ".git").exists() or (p / ".claude").is_dir()), HERE.parent)
GRAPH = ROOT / "graphify-out" / "graph.json"
HOME = GRAPH      # the graph of the checkout this file is in: a new git worktree is mapped from it until its own is built
# Max, 2026-11-19: "I am doubling the start maps budget" (16,000). Measured 2026-11-25 (haiku, one-turn start,
# GithubMaster): Claude Code cuts a hook's output over ~10,000 characters to a short preview and a file path, so the
# 16,000 map never reached a session whole: 25,029 start tokens at 16,000, 27,998 at 9,800 (whole), 25,236 at 3,000.
# 2026-11-30, Max: "I want maximum savings". Rebuilt master, 250-char skill descriptions: 12,343 start tokens at
# 16,000 (cut preview), 12,485 at 2,500, 11,767 at 900 (twice each, same to the token). 900 keeps the opening that
# says "ask the graph before you build", which is the map's job. GHM_MAP_CAP=<bytes> overrides (under 10,000).
import os  # noqa: E402
CAP = int(os.environ.get("GHM_MAP_CAP") or 900)
NAMES = 40        # functions and classes named per file. With the doubled CAP every telling name fits (10,645 B, 2026-11-19)
COMMON = 3        # a name defined in this many files is in none of their lines
SKIP = ("archived/", "graphify-out/", "scratch/", "node_modules/")
ASK = ("Find code through the graph, one Bash call, before grep or opening files: `graphify def <name>` (where), "
       "`graphify callers <name>` (who calls it), `graphify outline <file>`, `graphify affected <name>` (what a "
       "change touches), `graphify query \"<words>\" --budget 600` (fuzzy). Grep only what the graph misses.")
INTRO = ("WHAT ALREADY EXISTS HERE (code graph, {files} code files, {notes} notes). " + ASK + " Before you create "
         "a file, a function or a class, find it below: extend it, never build a second.")
AGAIN = ("The map is printed at start and after a clear or a compaction, not on resume. " + ASK + " Before you "
         "create a file, a function or a class, ask the graph: extend it, never build a second.")


def about() -> list:
    """What this repo is, in the first words of its own README, so a session is told what it is in before
    it is shown the names in it. The README is the one beside the graph that is mapped: in a git worktree,
    the worktree's own. Nothing if there is no README, or if the repo's CLAUDE.md already sends the session to
    README.md: Claude Code loads that file at every start, so the line would say it twice (GithubMaster's own
    start, 2026-12-16: 273 B a session)."""
    claude_md = GRAPH.parents[1] / "CLAUDE.md"
    if claude_md.is_file() and "README.md" in claude_md.read_text(encoding="utf-8", errors="replace"):
        return []
    readme = GRAPH.parents[1] / "README.md"
    blocks = readme.read_text(encoding="utf-8", errors="replace").split("\n\n") if readme.is_file() else []
    for block in blocks:
        said = " ".join(line.strip() for line in block.splitlines() if line.strip())
        if said and said[0] not in "#|`<!-":
            return ["THIS REPO: " + said[:300] + "  README.md says what to do first here: read it before other work."]
    return []


def graphed_repos(folder: Path) -> list:
    """The repos in a folder with no code of its own that have a graph, by graph_fresh's own rule (so the two hooks
    never disagree about a folder); [] for any other folder, or when graph_fresh cannot be found."""
    sys.path[:0] = [str(HERE.parent), str(HERE.parents[1] / "graphify.base")]   # installed, or where it lives
    try:
        import graph_fresh
    except ImportError:
        return []
    held = graph_fresh.ROOT
    try:
        graph_fresh.turn(folder)
        return [kid.name for kid in graph_fresh.repos() if (kid / "graphify-out" / "graph.json").is_file()]
    finally:
        graph_fresh.turn(held)


def build() -> str:
    held = next((path for path in (GRAPH, HOME) if path.is_file()), None)
    if not held:
        kids = graphed_repos(GRAPH.parents[1])
        if kids:
            return (f"No graph for this folder: it only holds repos, each with its own ({', '.join(kids)}). Ask one "
                    f"from inside it, as `cd {kids[0]} && graphify def <name>`. " + ASK)
        return "No code graph yet: run `graphify update .` (the map of what already exists is printed from it)."
    graph = json.loads(held.read_text(encoding="utf-8"))
    degree: Counter = Counter()
    for link in graph.get("links", []):
        degree[link.get("source")] += 1
        degree[link.get("target")] += 1
    names, purpose, weight, notes, homes = defaultdict(list), {}, Counter(), 0, defaultdict(set)
    for node in graph.get("nodes", []):
        source, label = str(node.get("source_file") or "").replace("\\", "/"), str(node.get("label") or "")
        if not source or source.startswith(SKIP):
            continue
        kind = node.get("file_type")
        if kind == "document":
            notes += label == source.rsplit("/", 1)[-1]
        elif kind == "rationale" and node.get("source_location") == "L1":
            purpose[source] = label.split(". ")[0].rstrip(".:,…�")[:110]
        elif kind == "code":
            weight[source] += degree[node.get("id")]
            if not label.endswith(source.rsplit("/", 1)[-1]):      # the file's own node is not a name in it
                names[source].append((degree[node.get("id")], label))
                homes[label].add(source)
    out, used, left, last = [], 0, 0, None
    files = sorted(weight, key=lambda source: (-weight[source], source))
    opening = about() + [INTRO.format(files=len(files), notes=notes)]
    room = CAP - sum(len(text.encode()) + 1 for text in opening) - 160    # 160: the two closing lines at their longest
    for source in files:
        folder, _, name = source.rpartition("/")
        telling = [item for item in names[source] if len(homes[item[1]]) < COMMON]
        listed = [label for _, label in sorted(telling, reverse=True)[:NAMES]]
        more = len(telling) - len(listed)
        line = (f"  {name}" + (f" - {purpose[source]}" if source in purpose else "")
                + (": " + ", ".join(listed) + (f" (+{more})" if more > 0 else "") if listed else ""))
        head = [] if folder == last else [(folder or ".") + "/"]
        cost = sum(len(text.encode()) + 1 for text in head + [line])
        if used + cost > room:
            left += 1
            continue
        out += head + [line]
        used, last = used + cost, folder
    if not out:      # under the 900 B cap the opening fills it: no file is listed, so none is pointed "below"
        opening[-1] = opening[-1].replace("find it below or ask.", "ask the graph.")
        left = 0
    tail = [f"(+{left} more files not shown: ask the graph)"] if left else []
    tail += [] if held == GRAPH else ["(This is the main checkout's map: this worktree's own graph is still being built.)"]
    return "\n".join(opening + out + tail)


def said(event: dict) -> str:
    """What one SessionStart is told. A session that is resumed or forked still holds the map it was given
    when it started, so it is not given the whole map again: measured on 2026-11-17, 23 sessions were resumed
    24 times, about 8,000 characters each time. A start, a clear and a compaction get the map."""
    return AGAIN if event.get("source") in ("resume", "fork") else build()


def for_hook(text: str) -> str:
    """A warning goes to the owner only, never to the model (Max, 2026-12-05); the map itself goes to the model."""
    return json.dumps({"systemMessage": text, "suppressOutput": True}) if text.startswith("No code graph yet") else text


def selftest() -> int:
    import tempfile
    global GRAPH, HOME
    problems = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        GRAPH = HOME = Path(tmp) / "graph.json"
        code = lambda nid, label, source: {"id": nid, "label": label, "file_type": "code", "source_file": source}
        GRAPH.write_text(json.dumps({"links": [], "nodes": [
            code("n", "load_prices()", "src/app/price_store.py"), code("m1", "main()", "src/app/price_store.py"),
            code("m2", "main()", "src/app/a.py"), code("m3", "main()", "src/app/b.py"),
            code("s", "save_prices()", "src/app/a.py"), code("s2", "save_prices()", "src/app/b.py")]}), encoding="utf-8")
        for source in ("startup", "clear", "compact", None):
            if "price_store.py: load_prices()" not in said({"source": source} if source else {}):
                problems.append(f"a session was not given the map (source: {source})")
        text = said({"source": "startup"})
        many = {"links": [], "nodes": [code(f"f{i}", f"step_{i}()", f"src/app/part_{i:03d}.py") for i in range(400)]}
        GRAPH.write_text(json.dumps(many), encoding="utf-8")
        if len(said({"source": "startup"}).encode()) > CAP:
            problems.append(f"the map ran past CAP ({CAP} bytes)")
        if "main()" in text:
            problems.append(f"a name defined in {COMMON} files was listed")
        if "save_prices()" not in text:
            problems.append(f"a name defined in fewer than {COMMON} files was left out")
        for source in ("resume", "fork"):
            if "load_prices" in said({"source": source}) or "graphify query" not in said({"source": source}):
                problems.append(f"a {source} was given the whole map again, or was not told how to ask the graph")
        for source in ("startup", "resume"):
            if "--budget 600" not in said({"source": source}):
                problems.append(f"a {source} was not given the budgeted query")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        # a folder of repos (a cloud session's /home/user): each repo has a graph, the folder none. It was told to run
        # `graphify update .`, which would graph every repo again as one (2026-12-11), right after graph_fresh said
        # the repos' graphs were kept.
        GRAPH = HOME = Path(tmp) / "graphify-out" / "graph.json"
        for kid in ("alpha", "beta"):
            (Path(tmp) / kid / ".git").mkdir(parents=True)
            (Path(tmp) / kid / "graphify-out").mkdir()
            (Path(tmp) / kid / "graphify-out" / "graph.json").write_text('{"nodes": [], "links": []}', encoding="utf-8")
        text = said({"source": "startup"})
        if "graphify update ." in text or "cd alpha && graphify def" not in text:
            problems.append(f"a folder of repos was told to graph itself, not to ask each repo's graph: {text!r}")
        (Path(tmp) / "tool.py").write_text("x = 1\n", encoding="utf-8")     # code of its own: it does need a graph
        if "graphify update ." not in said({"source": "startup"}):
            problems.append("a folder with code of its own and no graph was not told to build one")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        GRAPH = HOME = Path(tmp) / "graphify-out" / "graph.json"
        GRAPH.parent.mkdir()
        GRAPH.write_text('{"nodes": [], "links": []}', encoding="utf-8")
        (Path(tmp) / "README.md").write_text("A tool that sorts prices.\n", encoding="utf-8")
        if "THIS REPO: A tool that sorts prices." not in "\n".join(about()):
            problems.append("a repo with a README and no CLAUDE.md was not told what it is")
        (Path(tmp) / "CLAUDE.md").write_text("Read README.md first.\n", encoding="utf-8")
        if about():
            problems.append("a repo whose CLAUDE.md already names README.md was told what it is a second time")
    warn = for_hook("No code graph yet: run `graphify update .`")
    if not warn.startswith('{"systemMessage"') or for_hook("map: x") != "map: x":
        problems.append("the no-graph warning was not sent to the owner only, or the map was wrapped")
    for line in problems:
        print("  " + line, file=sys.stderr)
    print("GRAPH MAP " + ("FAILED" if problems else "OK"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    try:
        event = {} if sys.stdin.isatty() else json.load(sys.stdin)
    except ValueError:
        event = {}
    event = event if isinstance(event, dict) else {}
    fresh = ""
    try:                               # one start hook for the graph (plan task 9): graph_fresh.py is no longer wired at
        sys.path[:0] = [str(HERE.parent), str(HERE.parents[1] / "graphify.base")]   # start beside this; its rebuild and
        import graph_fresh                                                         # its line run here, then the map
        GRAPH = graph_fresh.aim(event) / "graphify-out" / "graph.json"    # the session's checkout: a git worktree has its own
        fresh = graph_fresh.keep()
    except Exception as error:         # a graph that cannot be kept fresh must never stop a session from starting
        fresh = f"(the code graph was not checked: {type(error).__name__}: {error})"
    if fresh:
        print(fresh)
    try:
        print(for_hook(said(event)))
    except Exception as error:                      # a broken map must never stop a session from starting
        print(f"(code map unavailable: {type(error).__name__}: {error})")
