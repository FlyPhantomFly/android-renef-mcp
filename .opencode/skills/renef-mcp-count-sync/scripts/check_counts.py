#!/usr/bin/env python3
"""Do the tool counts stated in this repo and in its GitHub description match the code? Changes nothing.

Exit code: 0 they agree, 1 something is stale, 2 the check itself could not run.
Usage: check_counts.py [--no-github]
"""
import ast, json, re, subprocess, sys, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
REPO = "FlyPhantomFly/android-renef-mcp"


def count():
    functions = [n for n in ast.walk(ast.parse((ROOT / "renef_mcp/server.py").read_text())) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    tools = [n for n in functions if any(getattr(getattr(d, "func", d), "id", None) == "tool" for d in n.decorator_list)]
    return {"tools": len(tools), "scripts": len(list((ROOT / "renef_mcp/scripts").rglob("*.lua")))}


# (file, pattern with one group, which count). Each must be found: when a sentence is reworded, change its pattern too.
CLAIMS = [
    ("README.md", r"## Tools \((\d+)\)", "tools"),
    ("README.md", r"(\d+) focused tools", "tools"),
    ("README.md", r"(\d+) bundled examples", "scripts"),
    ("docs/advanced.md", r"The (\d+) bundled scripts", "scripts"),
    ("docs/using-the-tools.md", r"ships (\d+) ready-made", "scripts"),
    (".opencode/skills/renef-protocol-audit/SKILL.md", r"`tools/list` \((\d+)\)", "tools"),
    ("tests/test_mcp_tools.py", r"len\(self\.tools\), (\d+)\)", "tools"),
]
# Numbers before "tools" that mean something else.
OTHER = {47: "of renef-mcp, in the comparison"}
STATED = re.compile(r"\b(\d{2,3})\b\**\s+(?:[a-z]+ )?(?:tools)\b(?! \d)")


def stale(counts, github):
    for path, pattern, what in CLAIMS:
        found = re.findall(pattern, (ROOT / path).read_text())
        if not found:
            yield f"{path}: no longer says /{pattern}/. Update CLAIMS in this script"
        yield from (f"{path}: says {n}, the code has {counts[what]} {what}" for n in set(found) if int(n) != counts[what])
    known = {*counts.values(), *OTHER}
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "*.md"], capture_output=True, text=True, check=True).stdout.splitlines()
    claimed = {(path, n) for path, pattern, _ in CLAIMS for n in re.findall(pattern, (ROOT / path).read_text())}
    for path in listed:
        if "CHANGELOG" not in path and (ROOT / path).is_file():
            for n in set(STATED.findall((ROOT / path).read_text())):
                if int(n) not in known and (path, n) not in claimed:
                    yield f"{path}: says {n} tools, which is no count of this repo. If it means something else, add it to OTHER in this script"
    if github:
        with urllib.request.urlopen(urllib.request.Request(f"https://api.github.com/repos/{REPO}", headers={"User-Agent": "check-counts"}), timeout=20) as r:
            text = json.load(r)["description"] or ""
        wrong = [f"says {n} tools, the code has {counts['tools']}" for n in STATED.findall(text) if int(n) not in counts.values()]
        if wrong:
            yield f"GitHub description: {'; '.join(wrong)}. It is now: {text}"


def main():
    try:
        counts = count()
        problems = list(stale(counts, "--no-github" not in sys.argv[1:]))
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as e:
        print(f"could not check: {type(e).__name__}: {e}")
        return 2
    print(", ".join(f"{n} {what}" for what, n in counts.items()), "in the code;", "stale:" if problems else "everything agrees")
    for p in problems:
        print("  " + p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
