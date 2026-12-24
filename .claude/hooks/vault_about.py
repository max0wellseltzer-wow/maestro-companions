"""SessionStart hook: tell the session what this vault is for. Installed by obsidian.base as
.claude/hooks/vault_about.py. Prints VAULT.md from the repo root, at most CAP bytes."""

import sys
from pathlib import Path

CAP = 1_200
HERE = Path(__file__).resolve()      # the root, whether this was copied into .claude/hooks/ or runs where it lives


def about(here: Path = HERE) -> str:
    """VAULT.md of the first folder above `here` that is a repo or a workspace, cut to CAP bytes; "" when there is none."""
    page = next((p for p in here.parents if (p / ".git").exists() or (p / ".claude").is_dir()), here.parent) / "VAULT.md"
    if not page.is_file():
        return ""
    return page.read_text(encoding="utf-8", errors="replace").encode()[:CAP].decode(errors="ignore").strip()


def selftest() -> int:
    import tempfile
    bad = []
    root = Path(tempfile.mkdtemp(prefix="vault-"))
    hook = root / ".claude" / "hooks" / "vault_about.py"
    hook.parent.mkdir(parents=True)
    (root / ".git").mkdir()
    bad += ["a vault with no VAULT.md printed something"] * (about(hook) != "")
    (root / "VAULT.md").write_text("  # My vault\nnotes on bees\n\n", encoding="utf-8")
    bad += [f"VAULT.md was not printed, trimmed: {about(hook)!r}"] * (about(hook) != "# My vault\nnotes on bees")
    (root / ".claude" / "VAULT.md").write_text("not this one", encoding="utf-8")
    bad += ["the page was read from .claude/, not the root"] * (about(hook) != "# My vault\nnotes on bees")
    (root / "VAULT.md").write_text("é" * CAP, encoding="utf-8")       # 2 bytes each: the cut falls inside a letter
    cut = about(hook)
    bad += [f"the page was not cut to {CAP} bytes on a whole letter: {len(cut.encode())} bytes"] * (cut != "é" * (CAP // 2))
    plain = root / "sub" / "kits" / "vault_about.py"                     # where it lives, under a .claude-less folder
    plain.parent.mkdir(parents=True)
    bad += ["run where it lives, the root above was not found"] * (about(plain) != cut)
    for line in bad:
        print("FAIL", line)
    print("VAULT_ABOUT OK" if not bad else f"VAULT_ABOUT FAILED ({len(bad)})")
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        sys.exit(selftest())
    said = about()
    if said:
        sys.stdout.reconfigure(encoding="utf-8")
        print(said)
