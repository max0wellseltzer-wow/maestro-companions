"""SessionStart hook, installed by graphify.base as .claude/hooks/graph_fresh.py. Standard library only.

Keeps the code graph true so that nobody has to run graphify. At every session start it asks whether a
commit or a changed code file is newer than the graph. If so it rebuilds in the background
(`graphify update . --force`, no model call) and waits WAIT seconds for it. --force lets the graph shrink,
so a deleted or archived file leaves it; a rebuild that loses more than half the nodes is thrown away, the
old graph is kept and every session is told until a rebuild holds. It also puts graphify's own git hooks
back when git was pointed at another hooks folder after they were installed (gate.base --commits does that).
What it cannot see until the next commit: a file deleted or moved into an archive folder and not committed.
graphify's own git hooks (after a commit, checkout, merge or rewrite) each started a rebuild of their own, with
no lock: on 2026-12-08 rebuilds from several sessions piled up on a 4 GB PC. So each of those hooks is guarded
(GUARD): it asks this file to rebuild instead (--after-git), and every rebuild runs one at a time under Deck's
machine-wide heavy-job lock (DECK_HOME/locks/heavy-job.lock, the lock `deck heavy` and `deck sys run` hold).
While another heavy job holds it, the rebuild waits for the next session start or commit (DEFERRED says why).
A rebuild that runs past LONGEST is stopped with every process it started (graphify's workers too).
A git worktree has its own graph (aim): its first one is built in the background without making the session
wait, and until it is there the map (graph_map.py) is drawn from the main checkout's.
A folder with no code of its own that holds git repos (a cloud session's /home/user, with one checkout per
repo) has no graph of its own: graphify finds nothing there and stops. Each repo's graph is kept instead, all
rebuilt at once, and the session is told which are fresh (repos). One graph across repos is graphify.base+repos.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = next((p for p in HERE.parents if (p / ".git").exists() or (p / ".claude").is_dir()), HERE.parent)
OWNER = os.environ.get("GHM_OWNER") or "the owner"      # what this PC's owner is called: an installer writes it into the settings
OUT = ROOT / "graphify-out"
GRAPH, LOCK, KEPT, REFUSED = OUT / "graph.json", OUT / ".fresh.lock", OUT / ".fresh.kept.json", OUT / ".fresh.refused"
TOOK = OUT / ".fresh.took"         # seconds the last rebuild took: a start does not wait for one that never fits in WAIT
DEFERRED = OUT / ".fresh.deferred"  # why the last rebuild waited: another heavy job held the PC
GIT_HOOKS = ("post-commit", "post-checkout", "post-merge", "post-rewrite")   # the ones `graphify hook install` writes
GUARD = "# graph-fresh-guard"      # marks a git hook whose rebuild goes through this file
HOME = GRAPH      # the graph of the checkout this file is in: what a new worktree is mapped from until its own is built
# Seconds: a session start waits WAIT for a rebuild; graphify is stopped after LONGEST; a lock older than STUCK
# is a dead one. STUCK is longer than LONGEST, so a lock is never taken from a rebuild that is still running.
WAIT, LONGEST, STUCK = 20, 1500, 1800
QUEUE = 1500     # seconds a rebuild waits for another heavy job before it leaves the graph for the next start or commit
SOURCE = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".cs", ".rb",
          ".php", ".swift", ".sh", ".ps1", ".sql"}
# git log asks for the files each commit changed; a merge counts what it brought in over its first parent.
CHANGED = ("--diff-merges=first-parent", "--name-only", "--format=")
LEFT_OUT = "what the graph leaves out was changed"     # stale()'s reason when .graphifyignore is newer than the graph


def code_in(names: str) -> bool:
    """Whether any of these file names, one per line, is code the graph reads. A commit of notes or settings
    leaves the graph as it was: graphify finds nothing to change and does not touch the file, so a commit
    newer than the graph says nothing on its own."""
    return any(Path(name).suffix in SOURCE for name in names.splitlines())


def aim(event: dict) -> Path:
    """Turn to the checkout the session works in, and return it. In a git worktree Claude Code runs the main
    checkout's hooks and names the worktree only in the event, so the graph kept is the one of the checkout
    that holds the session's folder: never this file's own. graph_map.py turns with it."""
    asked = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    at = Path(os.path.abspath(str(asked.get("file_path") or event.get("cwd") or ROOT)))
    return turn(next((tree for tree in ((note.parent / note.read_text(encoding="utf-8", errors="replace").strip()).resolve().parent
                                        for note in (ROOT / ".git" / "worktrees").glob("*/gitdir")) if tree == at.resolve() or tree in at.resolve().parents), ROOT))


def turn(root: Path) -> Path:
    """Make `root` the checkout whose graph is kept, and return it."""
    global ROOT, OUT, GRAPH, LOCK, KEPT, REFUSED, TOOK, DEFERRED
    ROOT, OUT = Path(root), Path(root) / "graphify-out"
    GRAPH, LOCK, KEPT, REFUSED = OUT / "graph.json", OUT / ".fresh.lock", OUT / ".fresh.kept.json", OUT / ".fresh.refused"
    TOOK, DEFERRED = OUT / ".fresh.took", OUT / ".fresh.deferred"
    return ROOT


def own_code(root: Path) -> bool:
    """Whether `root` holds a code file of its own: one outside its hidden folders, graphify-out, node_modules
    and the git repos inside it, nor one git ignores (graphify does not look at any of them). A cloud session's
    folder of repos ignores everything (`*`), and scratch/ holds code an experiment left: counted, it made this
    hook ask graphify for a graph of nothing, which failed at every session start (found 2026-12-04)."""
    for folder, subs, files in os.walk(root):
        subs[:] = [sub for sub in subs if not sub.startswith(".") and sub not in ("graphify-out", "node_modules")
                   and not (Path(folder) / sub / ".git").exists()]
        code = [str(Path(folder) / name) for name in files if Path(name).suffix in SOURCE]
        if not code:
            continue
        try:
            ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "--stdin"], input="\n".join(code),
                                     capture_output=True, text=True, encoding="utf-8", timeout=30).stdout.splitlines()
        except (OSError, subprocess.TimeoutExpired):
            return True
        if len(set(ignored)) < len(code):
            return True
    return False


def repos() -> list:
    """The git repos directly inside ROOT whose graphs are kept instead of its own, when it has no code of its
    own; [] when ROOT's own graph is the one to keep."""
    if own_code(ROOT):
        return []
    return sorted(sub for sub in ROOT.iterdir() if sub.is_dir() and not sub.name.startswith(".") and (sub / ".git").exists())


def git(*args: str) -> str:
    """What git prints for this repo, or '' if git refuses or is not there."""
    try:
        return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True, encoding="utf-8",
                                       errors="replace", stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def stale() -> str:
    """Why the graph is behind the repo, or '' when it is not."""
    mark = GRAPH if GRAPH.is_file() else REFUSED if REFUSED.is_file() else None    # a failed first build was tried
    if not mark:
        return "there was no graph"
    built = mark.stat().st_mtime
    if code_in(git("log", f"--since=@{int(built)}", *CHANGED)):
        return "a commit newer than the graph changed code"
    ignore = ROOT / ".graphifyignore"
    if ignore.is_file() and ignore.stat().st_mtime > built:
        return LEFT_OUT
    for name in git("ls-files", "-m", "-o", "--exclude-standard").splitlines():
        path = ROOT / name
        if path.suffix in SOURCE and path.is_file() and path.stat().st_mtime > built:
            return f"{name} changed after the graph was built"
    return ""


def nodes() -> int:
    try:
        return len(json.loads(GRAPH.read_text(encoding="utf-8")).get("nodes", []))
    except (OSError, ValueError):
        return 0


def heavy_lock() -> Path | None:
    """Deck's machine-wide heavy-job lock (deck/run/heavy.py), or None on a PC without Deck."""
    home = Path(os.environ.get("DECK_HOME") or Path.home() / ".deck")
    return home / "locks" / "heavy-job.lock" if home.is_dir() else None


def running(pid: int) -> bool:
    """Whether a process runs. Never signals it: os.kill on Windows would end it."""
    if os.name == "nt":                                          # Windows API, no tasklist.exe: a console child flashed a window
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5                 # ERROR_ACCESS_DENIED: it exists, another user's
        code = ctypes.c_ulong()
        got = kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return not got or code.value == 259                     # STILL_ACTIVE; unsure counts as running
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:    # Linux: a zombie has ended
            if stat.read().rsplit(")", 1)[-1].split()[0] == "Z":
                return False
    except (OSError, IndexError):
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def heavy_take(wait: float = 0) -> str:
    """Take the heavy-job lock for this rebuild: '' when taken (or there is no Deck), else who held it all `wait`
    seconds. Waiting, this repo's LOCK is kept fresh, so it is never taken for a dead one (STUCK).
    A lock whose time ran out, or whose process is gone, is dead and taken over."""
    end = time.time() + wait
    while True:
        holder = heavy_try()
        if not holder or time.time() >= end:
            return holder
        LOCK.touch()
        time.sleep(2)


def heavy_try() -> str:
    lock = heavy_lock()
    if not lock:
        return ""
    lock.parent.mkdir(exist_ok=True)
    for _ in range(2):
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                held = json.loads(lock.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                held = None
            if not isinstance(held, dict):
                if time.time() - lock.stat().st_mtime < 5:
                    return "another job is taking it"
            elif float(held.get("until") or 0) > time.time() and not (held.get("proc") and not running(int(held.get("pid") or 0))):
                return str(held.get("run") or held.get("cmd") or "another heavy job")
            lock.unlink(missing_ok=True)
            continue
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump({"run": f"graph rebuild of {ROOT.name}", "cmd": "graphify update . --force", "pid": os.getpid(),
                       "proc": True, "t": time.time(), "until": time.time() + LONGEST + 60}, out)
        return ""
    return "another job"


def heavy_drop() -> None:
    lock = heavy_lock()
    try:
        if lock and json.loads(lock.read_text(encoding="utf-8")).get("pid") == os.getpid():
            lock.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def graphify() -> str:
    """Run `graphify update . --force`: '' when it worked, else why not. Past LONGEST it is stopped with every
    process it started; stopping only graphify left its workers running (2026-12-08)."""
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    job = subprocess.Popen(["graphify", "update", ".", "--force"], cwd=ROOT, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **group)
    try:
        code = job.wait(timeout=LONGEST)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(job.pid), "/T", "/F"], capture_output=True, timeout=60)
        else:
            os.killpg(job.pid, 9)
        job.wait(timeout=60)
        return f"graphify did not finish in {LONGEST} seconds (it and its workers were stopped)"
    return "" if code == 0 else f"graphify stopped with exit code {code}"


def rebuild() -> None:
    """Run detached, holding LOCK. A rebuild that fails (graphify stops, runs past LONGEST, or loses more than
    half the graph) leaves REFUSED saying why: every session is told, doctorGHM counts it, and it is not tried
    again at every session start, because the graph (or REFUSED) is dated now. The next change to the code
    tries again. Dated the last commit's date if that is later: a clock set wrong must not rebuild forever."""
    try:
        why = stale()
        if not why:
            return                     # another rebuild finished between the check and this one starting
        holder = heavy_take(QUEUE)     # the repos of a folder rebuild one after another, not all at once
        if holder:                     # one heavy job at a time on this PC: the graph waits, nothing is marked failed
            DEFERRED.write_text(holder, encoding="utf-8")
            return
        DEFERRED.unlink(missing_ok=True)
        before, t0 = nodes(), time.time()
        if before:
            shutil.copyfile(GRAPH, KEPT)
        failed = graphify()
        after = nodes()
        # .graphifyignore changed: a graph that shrinks is what was asked (brain, 2026-12-11: skill-library/ and
        # harnesses/ left it, 247,434 nodes to 13,209), so it is kept; any other rebuild that loses half is refused
        if before and after * 2 < before and why != LEFT_OUT:
            shutil.copyfile(KEPT, GRAPH)
            failed = f"the rebuild lost more than half of it ({before} nodes before, {after} after), so the old graph is kept"
        TOOK.write_text(str(round(time.time() - t0)), encoding="utf-8")
        if failed:
            REFUSED.write_text(failed, encoding="utf-8")
        else:
            REFUSED.unlink(missing_ok=True)
        if GRAPH.is_file():
            stamp = max(time.time(), float(git("log", "-1", "--format=%ct") or 0))
            os.utime(GRAPH, (stamp, stamp))
    finally:
        heavy_drop()
        KEPT.unlink(missing_ok=True)
        LOCK.unlink(missing_ok=True)


def git_hooks() -> None:
    """graphify's git hooks are there (installed again if git lost them), and each is guarded: its rebuild is
    asked of this file (--after-git), which starts one only when the graph is behind and no rebuild runs, under
    the heavy-job lock. The rest of graphify's hook is kept below the guard, never run, so `graphify hook
    install` and doctorGHM still find it. GRAPHIFY_SKIP_HOOK=1 still skips it."""
    folder = git("rev-parse", "--git-path", "hooks")
    if not folder:
        return
    hooks = ROOT / folder
    post = hooks / "post-commit"
    if "graphify" not in (post.read_text(encoding="utf-8", errors="replace") if post.is_file() else ""):
        subprocess.run(["graphify", "hook", "install"], cwd=ROOT, capture_output=True)
    try:               # inside the repo: a path from its top, so a hook git tracks (.githooks) works on every PC
        me = "$_GF_TOP/" + HERE.relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        me = HERE.as_posix()
    guard = (f'{GUARD}: one rebuild at a time, under the heavy-job lock (graph_fresh.py)\n'
             '[ "${GRAPHIFY_SKIP_HOOK:-0}" = "1" ] && exit 0\n'
             '_GF_TOP=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0\n'
             '_GF_PY=python3; [ -n "${WINDIR:-}" ] && _GF_PY=python\n'
             f'( "$_GF_PY" -S -B "{me}" --after-git "$_GF_TOP" </dev/null >/dev/null 2>&1 & )\nexit 0\n')
    for name in GIT_HOOKS:
        hook = hooks / name
        text = hook.read_text(encoding="utf-8", errors="replace") if hook.is_file() else ""
        if not re.search(r"^# graphify-[\w-]*hook-start", text, re.M) or GUARD in text:
            continue
        head, _, rest = text.partition("\n")
        hook.write_text(head + "\n" + guard + rest if head.startswith("#!") else "#!/bin/sh\n" + guard + text,
                        encoding="utf-8", newline="\n")


def start_wait() -> int:
    """Seconds a session start waits for a rebuild (idea #26, 2026-12-18): 0 once git's post-commit hook carries
    GUARD, since then every commit rebuilds the graph and a start only starts one in the background and goes on;
    WAIT otherwise. GHM_GRAPH_WAIT (seconds) overrides both. Measured: a fresh clone of GithubMaster waited 20.4 s in
    graph_map.py and 20.2 s in fractal.py for one rebuild (cache_startpack.py ablate, build-A.md)."""
    try:
        return max(0, int(os.environ["GHM_GRAPH_WAIT"]))
    except (KeyError, ValueError):
        pass
    folder = git("rev-parse", "--git-path", "hooks")
    post = (ROOT / folder / "post-commit") if folder else None
    try:
        return 0 if post and GUARD in post.read_text(encoding="utf-8", errors="replace") else WAIT
    except OSError:
        return WAIT


def keep(wait: int | None = None) -> str:
    """Rebuild the graph if it is behind and say what happened in one line ('' when there is nothing to say).
    In a folder of repos with no code of its own, each repo's graph instead, one line for each.
    A subagent's start (GHM_SUBAGENT=1, set by subagent_start.py) rebuilds nothing and says nothing: the
    session that started it keeps the graph fresh, and ten subagents must not start ten rebuilds. When the graph is
    behind it says so in one line: a skipped rebuild that is needed is never silent (handoff 2026-12-13)."""
    if os.environ.get("GHM_SUBAGENT") == "1":
        why = stale() if own_code(ROOT) else ""
        return f"The code graph is behind ({why}); a subagent does not rebuild it, so it may miss the newest files." if why else ""
    wait = start_wait() if wait is None else wait
    if not shutil.which("graphify"):
        return "THE CODE GRAPH IS OFF: graphify is not installed (uv tool install graphifyy[mcp]). Tell " + OWNER + "."
    home, kids = ROOT, repos()
    if not kids:
        why, first = begin()
        return told(why, first, wait)
    started = [(kid, begin() if own_code(turn(kid)) else None) for kid in kids]
    end = time.time() + (0 if all(slow(kid, wait) for kid, b in started if b) else wait)   # every repo rebuilds at once: the session waits WAIT once, not once a repo
    nap = 0.02                          # 20 ms, doubling to 0.5 s: a small graph is there in a tenth of a second
    while any(begun and not begun[1] and (kid / "graphify-out" / ".fresh.lock").is_file() for kid, begun in started) and time.time() < end:
        time.sleep(nap)
        nap = min(nap * 2, 0.5)
    news = []
    for kid, begun in started:
        turn(kid)
        said = told(*begun, 0) if begun else "it has no code files, so it has no code graph."
        news += [f"  {kid.name}: {said}"] if said else []
    turn(home)
    # Silent when every repo's graph is fresh, as one repo's start is: "fresh" changes nothing a session does, and it
    # was said at every start of the cloud folder of repos (2026-12-12), beside graph_map's line about the same repos.
    head = f"{home.name or home} has no code of its own; the code graphs of the repos in it were kept instead:"
    return "\n".join([head] + news) if news else ""


def slow(kid: Path, wait: int) -> bool:
    """Whether this repo's last rebuild took longer than a start is willing to wait."""
    try:
        return float((kid / "graphify-out" / ".fresh.took").read_text()) > wait
    except (OSError, ValueError):
        return False


def begin() -> tuple:
    """Start a rebuild of ROOT's graph in the background if it is behind: (why it is behind or '', whether this
    is a worktree's first graph)."""
    git_hooks()
    why = stale()
    # a worktree with no graph yet (its .git is a file; a repo held in a folder of repos is no worktree of this one)
    first = (ROOT / ".git").is_file() and GRAPH != HOME and HOME.is_file() and not GRAPH.is_file() and not REFUSED.is_file()
    if LOCK.is_file() and time.time() - LOCK.stat().st_mtime > STUCK:
        LOCK.unlink(missing_ok=True)
    if why:
        OUT.mkdir(exist_ok=True)
        for attempt in range(100):
            try:
                os.close(os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                break                  # another hook of this same session start is already rebuilding it
            except PermissionError:    # Windows, while another rebuild deletes its lock (as in ledger.record): again
                if attempt == 99:
                    raise              # a folder that always refuses: the hook says it was not checked
                time.sleep(0.05)
            else:                      # the rebuild is told its checkout: started alone it would take this file's
                quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
                # not DETACHED_PROCESS: with no console at all, each git or graphify it runs opens its own window (Windows)
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                subprocess.Popen([sys.executable, "-S", "-B", str(HERE), "--rebuild", str(ROOT)], cwd=ROOT, creationflags=flags, **quiet)
                break
    return why, first


def told(why: str, first: bool, wait: int) -> str:
    """Wait up to `wait` seconds for ROOT's rebuild, then say how its graph stands ('' when nothing changed)."""
    try:                               # measured 2026-12-04: brain's rebuild never fits in 20 s, so every start
        if float(TOOK.read_text()) > wait:   # waited 20 s (twice: fractal.py calls keep too) for nothing
            wait = 0
    except (OSError, ValueError):
        pass
    end = time.time() + (0 if first else wait)
    nap = 0.02                          # 20 ms, doubling to 0.5 s: a small graph is there in a tenth of a second
    while LOCK.is_file() and time.time() < end:
        time.sleep(nap)
        nap = min(nap * 2, 0.5)
    if LOCK.is_file() and first:
        return "This worktree's code graph is being built in the background; until it is there, the map is the main checkout's."
    if LOCK.is_file():
        return f"The code graph is rebuilding in the background ({why or 'started by another hook'}); it may miss the newest files."
    if DEFERRED.is_file() and why:
        return (f"The code graph is behind ({why}) and waits: one heavy job at a time on this PC, and "
                f"{DEFERRED.read_text(encoding='utf-8', errors='replace')[:120]} holds it. It rebuilds at the next start or commit.")
    if REFUSED.is_file():
        return "THE CODE GRAPH WAS NOT REBUILT: " + REFUSED.read_text(encoding="utf-8") + ". Tell " + OWNER + "."
    return f"The code graph was rebuilt ({why})." if why else ""


def selftest() -> int:
    """A folder with code keeps its own graph; a folder of two repos with none keeps both repos' graphs, through
    a stand-in graphify (posix only), and says each is fresh with no fault. The first 3 tries at the lock are
    refused as Windows refuses it while another rebuild deletes it: the lock must be taken after 3 sleeps. A lock
    always refused must raise after 100 tries (else the hook would say a rebuild ran); a lock another hook holds
    must be left at once, with no sleep and no rebuild."""
    import tempfile
    bad, top = [], Path(tempfile.mkdtemp())
    os.environ["DECK_HOME"] = str(Path(tempfile.mkdtemp()))      # never the PC's own heavy-job lock
    def repo(at: Path) -> Path:    # a git repo with one code file and no graph yet
        (at / "src").mkdir(parents=True)
        (at / "src" / "main.py").write_text("def go():\n    return 1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(at)], capture_output=True)
        return at
    for name in ("one", "two"):
        repo(top / name)
    (top / ".claude" / "hooks").mkdir(parents=True)
    (top / ".claude" / "hooks" / "graph_fresh.py").write_text("", encoding="utf-8")     # hooks are not its code
    subprocess.run(["git", "init", "-q", str(top)], capture_output=True)       # as a local apply leaves it:
    (top / ".git" / "info").mkdir(parents=True, exist_ok=True)                 # every path ignored, and code an
    (top / ".git" / "info" / "exclude").write_text("*\n", encoding="utf-8")     # experiment left in scratch/
    (top / "scratch" / "left").mkdir(parents=True)
    (top / "scratch" / "left" / "old.py").write_text("x = 1\n", encoding="utf-8")
    turn(top)
    bad += ["a folder of repos was taken to have code of its own"] * own_code(top)
    bad += ["the repos in a folder without code were not found"] * (repos() != [top / "one", top / "two"])
    bad += ["a repo with code was not kept by its own graph"] * (turn(top / "one") and repos() != [])
    if os.name == "posix":
        tools = Path(tempfile.mkdtemp())
        (tools / "graphify").write_text("#!/bin/sh\n[ \"$1\" = update ] || exit 0\n[ -n \"$(ls src 2>/dev/null)\" ] || exit 1\n"
                                        "mkdir -p graphify-out && echo '{\"nodes\": [{\"id\": \"go\"}]}' > graphify-out/graph.json\n", encoding="utf-8", newline="\n")
        (tools / "graphify").chmod(0o755)
        path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(tools) + os.pathsep + path
        real, nap, popen = os.open, time.sleep, subprocess.Popen
        refusals, tries, slept, waited, spawned, awake = [PermissionError(13, "Permission denied")] * 3, [], [], [], [], [1]
        def busy(file, flags, *more):  # the lock as Windows gives it while another rebuild is deleting it
            if str(file).endswith(".fresh.lock"):
                tries.append(file)
                if refusals:
                    raise refusals.pop()
                waited.append(sum(seconds >= 0.05 for seconds in slept))    # retry sleeps before the lock was taken
            return real(file, flags, *more)
        def doze(seconds):
            slept.append(seconds)
            if awake:
                nap(seconds)
        def spawn(*args, **kwargs):
            spawned.extend(["rebuild"] * ("--rebuild" in args[0]))      # git and graphify run through Popen too
            return popen(*args, **kwargs)
        os.open, time.sleep, subprocess.Popen = busy, doze, spawn
        try:
            turn(top)
            said = keep(wait=30)
            again = keep(wait=30)
            refusals[:], awake[:], tries[:] = [PermissionError(13, "Permission denied")] * 1000, [], []
            turn(repo(Path(tempfile.mkdtemp()) / "refused"))     # a folder that always refuses the lock
            try:
                hook = keep(wait=0)
            except PermissionError:
                hook = ""
            refused = len(tries)
            refusals[:], awake[:], slept[:], ran = [], [1], [], len(spawned)
            turn(repo(Path(tempfile.mkdtemp()) / "busy"))        # behind, and another hook is rebuilding it now
            OUT.mkdir()
            LOCK.write_text("", encoding="utf-8")
            clock = time.time()
            begin()
            clock = time.time() - clock
        except PermissionError as error:
            said = again = hook = f"PermissionError: {error}"
            clock, ran, refused = 99, -1, 0
        finally:
            os.environ["PATH"], os.open, time.sleep, subprocess.Popen = path, real, nap, popen
        bad += ["a lock another rebuild was deleting was not taken on the retry"] * bool("PermissionError" in said)
        bad += [f"the lock was taken without waiting between tries: {waited[:1]}"] * (waited[:1] != [3])
        bad += [f"a lock always refused did not raise after 100 tries ({refused}): {hook!r}"] * bool(hook or refused != 100)
        bad += [f"a lock another hook holds was waited on ({clock:.2f} s) or rebuilt anyway"] * (clock > 0.5 or slept != [] or len(spawned) != ran)
        bad += [f"the folder of repos was not kept: {said!r}"] * ("NOT REBUILT" in said or said.count("was rebuilt") != 2)
        bad += ["a repo's graph was not built"] * (not all((top / name / "graphify-out" / "graph.json").is_file() for name in ("one", "two")))
        bad += [f"a folder of fresh graphs was not silent: {again!r}"] * (again != "")
        bad += ["the folder itself was given a graph"] * (top / "graphify-out").exists()
    sub, os.environ["GHM_SUBAGENT"] = os.environ.get("GHM_SUBAGENT"), "1"     # a subagent skips the rebuild: one line
    try:                                                                       # when it is needed, none when it is not
        turn(repo(Path(tempfile.mkdtemp()) / "sub"))
        behind = keep(wait=0)
        bad += [f"a subagent skipped a needed rebuild silently or rebuilt: {behind!r}"] * (
            "behind (there was no graph)" not in behind or behind.count("\n") or LOCK.is_file())
        if os.name == "posix" and (top / "one" / "graphify-out" / "graph.json").is_file():
            turn(top / "one")
            bad += [f"a subagent spoke of a fresh graph: {keep(wait=0)!r}"] * (keep(wait=0) != "")
    finally:
        os.environ.pop("GHM_SUBAGENT") if sub is None else os.environ.__setitem__("GHM_SUBAGENT", sub)
    bad += wait_selftest(tempfile)
    if os.name == "posix":
        bad += shrink_selftest(tempfile)
    bad += heavy_selftest(tempfile)
    for item in bad:
        print("  " + item)
    print("GRAPH FRESH FAILED" if bad else "GRAPH FRESH OK (own graph; a folder of two repos keeps both, no fault)")
    return 1 if bad else 0

def wait_selftest(tempfile) -> list:
    """A start waits WAIT with no guarded post-commit hook, 0 with one, and GHM_GRAPH_WAIT wins over both."""
    global ROOT
    old, bad, at = ROOT, [], Path(tempfile.mkdtemp())
    saved = os.environ.pop("GHM_GRAPH_WAIT", None)
    try:
        subprocess.run(["git", "init", "-q", str(at)], capture_output=True)
        # its own hooks folder: a global core.hooksPath (the bench's hostile machine has one, shared by every
        # selftest) would let another run's guarded post-commit answer this one's "no guard" question
        subprocess.run(["git", "-C", str(at), "config", "core.hooksPath", ".git/hooks"], capture_output=True)
        ROOT = at
        bad += [f"no guard: waited {start_wait()}, not {WAIT}"] * (start_wait() != WAIT)
        hooks = at / (git("rev-parse", "--git-path", "hooks") or ".git/hooks")   # where git looks (core.hooksPath too)
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "post-commit").write_text(f"#!/bin/sh\n{GUARD}: x\n", encoding="utf-8")
        bad += [f"guarded post-commit: waited {start_wait()}, not 0"] * (start_wait() != 0)
        os.environ["GHM_GRAPH_WAIT"] = "7"
        bad += ["GHM_GRAPH_WAIT was not honoured"] * (start_wait() != 7)
    finally:
        ROOT = old
        os.environ.pop("GHM_GRAPH_WAIT", None)
        if saved is not None:
            os.environ["GHM_GRAPH_WAIT"] = saved
    return bad


def shrink_selftest(tempfile) -> list:
    """A rebuild that loses more than half the graph is refused, unless .graphifyignore is what changed."""
    bad, tools = [], Path(tempfile.mkdtemp())
    (tools / "graphify").write_text("#!/bin/sh\n[ \"$1\" = update ] || exit 0\nmkdir -p graphify-out && "
                                    "echo '{\"nodes\": [{\"id\": \"go\"}]}' > graphify-out/graph.json\n", encoding="utf-8", newline="\n")
    (tools / "graphify").chmod(0o755)
    path = os.environ.get("PATH", "")
    os.environ["PATH"] = str(tools) + os.pathsep + path
    try:
        for case, ignored in (("ignore", True), ("code", False)):
            at = Path(tempfile.mkdtemp()) / case
            (at / "src").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(at)], capture_output=True)
            turn(at)
            OUT.mkdir()
            GRAPH.write_text(json.dumps({"nodes": [{"id": str(n)} for n in range(4)]}), encoding="utf-8")
            old = time.time() - 60
            os.utime(GRAPH, (old, old))
            (at / (".graphifyignore" if ignored else "src/main.py")).write_text("big/\n" if ignored else "x = 1\n", encoding="utf-8")
            rebuild()
            kept = nodes()
            bad += [f"{case}: a shrink after .graphifyignore changed was refused ({kept} nodes)"] * (ignored and kept != 1)
            bad += [f"{case}: a rebuild that lost half was kept ({kept} nodes)"] * (not ignored and (kept != 4 or not REFUSED.is_file()))
    finally:
        os.environ["PATH"] = path
    return bad


def heavy_selftest(tempfile) -> list:
    """One heavy job at a time (2026-12-08): a rebuild while another job holds the heavy-job lock waits, then is
    left for later, and nothing is marked failed; a dead holder is taken over; a rebuild holds the lock and frees
    it; graphify's git hooks are guarded once, shebang first, and a guarded hook is valid sh; a graphify that runs
    past LONGEST is stopped with its workers (posix only, through a stand-in graphify)."""
    global QUEUE, LONGEST
    bad, queue, longest, path = [], QUEUE, LONGEST, os.environ.get("PATH", "")
    lock = heavy_lock()
    lock.parent.mkdir(exist_ok=True)
    at = Path(tempfile.mkdtemp()) / "heavy"
    (at / "src").mkdir(parents=True)
    (at / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(at)], capture_output=True)
    turn(at)
    OUT.mkdir()
    try:
        QUEUE = 0
        lock.write_text(json.dumps({"run": "session aaaa1111: learn bench", "until": time.time() + 600}), encoding="utf-8")
        LOCK.write_text("", encoding="utf-8")
        rebuild()
        said = told("there was no graph", False, 0)
        bad += [f"a rebuild did not wait for another heavy job: {said!r}"] * ("learn bench holds it" not in said or GRAPH.is_file())
        bad += ["a rebuild that waited was marked failed"] * REFUSED.is_file()
        bad += ["the other job's heavy-job lock was taken or dropped"] * ("aaaa1111" not in lock.read_text(encoding="utf-8"))
        lock.write_text(json.dumps({"run": "gone", "proc": True, "pid": 2 ** 22 + 7, "until": time.time() + 600}), encoding="utf-8")
        bad += ["a dead holder's lock was not taken over"] * bool(heavy_try())
        bad += ["this rebuild's own lock does not name it"] * ("graph rebuild of heavy" not in lock.read_text(encoding="utf-8"))
        heavy_drop()
        bad += ["a rebuild's heavy-job lock was not freed"] * lock.exists()
        hooks = at / git("rev-parse", "--git-path", "hooks")     # where git runs them (a PC may point it elsewhere)
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "post-commit").write_text("#!/bin/sh\n# graphify-hook-start\necho rebuild\n", encoding="utf-8")
        (hooks / "post-merge").write_text("#!/bin/sh\n# graphify-merge-hook-start\necho rebuild\n", encoding="utf-8")
        (hooks / "post-checkout").write_text("#!/bin/sh\necho \"someone else's hook\"\n", encoding="utf-8")
        git_hooks()
        git_hooks()
        text = (hooks / "post-commit").read_text(encoding="utf-8")
        bad += [f"graphify's post-commit hook was not guarded once, shebang first: {text!r}"] * (
            text.count(GUARD) != 1 or not text.startswith("#!/bin/sh\n" + GUARD) or "graphify-hook-start" not in text)
        bad += ["graphify's post-merge hook was not guarded"] * (GUARD not in (hooks / "post-merge").read_text(encoding="utf-8"))
        bad += ["a git hook that is not graphify's was changed"] * (GUARD in (hooks / "post-checkout").read_text(encoding="utf-8"))
        if shutil.which("sh"):
            bad += ["a guarded git hook is not valid sh"] * bool(subprocess.run(["sh", "-n", str(hooks / "post-commit")]).returncode)
            skipped = subprocess.run(["sh", str(hooks / "post-commit")], cwd=at, capture_output=True, text=True,
                                     env={**os.environ, "GRAPHIFY_SKIP_HOOK": "1"})
            bad += [f"a guarded hook ran graphify's own rebuild: {skipped.stdout!r}"] * ("rebuild" in skipped.stdout or skipped.returncode)
        if os.name == "posix":
            tools = Path(tempfile.mkdtemp())
            mark = tools / "worker.pid"
            (tools / "graphify").write_text(f"#!/bin/sh\nsleep 60 &\necho $! > \"$(dirname \"$0\")/{mark.name}\"\nsleep 60\n", encoding="utf-8", newline="\n")
            (tools / "graphify").chmod(0o755)
            os.environ["PATH"] = str(tools) + os.pathsep + path
            LONGEST, t0 = 1, time.time()
            why = graphify()
            time.sleep(0.3)
            worker = int(mark.read_text().strip()) if mark.is_file() else 0
            bad += [f"a graphify past LONGEST was not stopped: {why!r}"] * ("did not finish" not in why or time.time() - t0 > 30)
            bad += ["graphify's worker outlived the stopped rebuild"] * bool(worker and running(worker))
    finally:
        QUEUE, LONGEST, os.environ["PATH"] = queue, longest, path
        lock.unlink(missing_ok=True)
    return bad


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--after-git" in sys.argv:      # a guarded git hook: start a rebuild if one is due, say nothing
        try:
            turn(Path(sys.argv[-1]))
            begin()
        except Exception:              # noqa: BLE001 a git command must never fail because of the graph
            pass
        sys.exit(0)
    try:
        event = {"cwd": sys.argv[-1]} if "--rebuild" in sys.argv else {} if sys.stdin.isatty() else json.load(sys.stdin)
    except ValueError:
        event = {}
    event = event if isinstance(event, dict) else {}
    try:
        turn(Path(sys.argv[-1])) if "--rebuild" in sys.argv else aim(event)
        said = rebuild() if "--rebuild" in sys.argv else keep()
    except Exception as error:         # a graph that cannot be kept fresh must never stop a session from starting
        said = f"(the code graph was not checked: {type(error).__name__}: {error})"
    if said:
        print(said)
