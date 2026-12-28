---
name: android-renef-mcp-code-review
description: Code review for android-renef-mcp changes. Use when the user asks for a code review, a review before merge/push, a review of the current diff or latest release, or a dated review summary. Inspects the working tree and recent commits, runs the standing checks and tests, records findings with file:line and severity, and writes reports/SUMMARY-YYYY-MM-DD.md with the run date in the filename and title. Read-only unless the user explicitly asks for fixes; commit or push only when explicitly instructed.
---

# android-renef-mcp code review

A review is a judgment about whether the change is correct, safe, tested, and consistent with this repo — not a summary of the diff. The deliverable is a dated report under `reports/`, not a patch, unless the user explicitly asks you to fix what you find.

## Standing facts about this repo

- stdio MCP server (`FastMCP("renef")`), 50 tools, one `renef_*` namespace. Tools are registered with `tool()`, which runs them in worker threads.
- Runs on `mcp` 1.x and 2.x: `server.py` imports `FastMCP`/`MCPServer` and `ToolError` with a try/except, and the `tool()` decorator re-raises non-`ToolError` exceptions as `ToolError` (2.x hides other messages). Tests use `tests/mcpcompat.py`; CI runs the suite under both majors.
- Each `@tool()` carries a read-only or destructive annotation (or neither for arbitrary side effects like `renef_exec`).
- One single-client text-protocol connection to `renef_server` on the device (adb forward tcp:1907). The client holds the connection for the whole process; everything is serialized by `SessionManager`'s RLock.
- Host-side code is stdlib + `mcp`; no runtime dependency on the device binaries. Binaries are optionally downloaded from this repo's release assets and SHA256-verified.
- Offline tests in `tests/` are tracked and run in CI (`.github/workflows/ci.yml`, Python 3.10–3.14). The device suites (`test_e2e.py`, Frida_Labs harness) and `reports/` are gitignored. Skills are committed under `.opencode/skills/`, with a relative symlink per skill in `.claude/skills/`. Edit the `.opencode` copy. The published wheel contains only `renef_mcp/`; the sdist include list is in `pyproject.toml`.
- Python >= 3.10, venv at `.venv`. Use `.venv/bin/python` — a bare interpreter may lack `mcp`.

## Workflow

### 1. Snapshot the change

```bash
git status --short
git diff --stat
git log --oneline -5
```

Record branch, HEAD, dirty/untracked files, and the exact diff reviewed. A review of a dirty tree describes that tree — say so.

### 2. Run the standing checks

```bash
.venv/bin/python -m compileall -q renef_mcp
.venv/bin/python -m unittest discover -s tests -v     # unit + fake-socket tests, no device
.venv/bin/python tests/test_e2e.py                    # needs a device + renef_server; skip if absent
```

Before the e2e run:

- More than one adb device: `export RENEF_SERIAL=<serial>` (or `ANDROID_SERIAL`). Without it, adb-backed tools refuse with `more than one adb device is attached`. The suite's own `adb` helper calls also read `ANDROID_SERIAL`, so set that one too.
- Launch the test app fresh (force-stop it, then start it). The suite attaches to a running process first, and attaching to a long-running instance has failed. One failed attach makes every later check fail too, so report it as one failure, not many.
- Note whether `renef_server` was running, and leave it as you found it. The suite does not start it (use `renef_server_start`), and it restarts the server near the end, so stop it afterwards if it was not running before.
- Root-hiding modules can block injection. If attach is accepted but the target then dies with `SIGTRAP` at an address ending in `060`, the app cannot see `/data/local/tmp`. Report it as an environment failure; changing the hiding config is the user's call.

If the `renef` MCP namespace is connected, call `renef_status` and `tools/list`; compare the tool count and each tool's input schema against `server.py`. If the device is unavailable, record that as a limitation — never report a skipped check as passed.

### 3. Review the change

Read `references/review-checklist.md` first. Focus on changed files, then contracts they touch: tool schema vs implementation, state owned by the `SessionManager` lock, adb command construction, docs claims, and data files. For every finding record:

- `file:line`
- what is wrong and the impact
- the evidence (command output, test, or quoted code)
- severity (High / Medium / Low) and confidence
- the smallest correct fix

If a device test makes the app crash on attach with `SIGTRAP`, see `../renef-instrumentation/references/susfs.md`: SUSFS hides the agent, and unhiding it needs the user's go-ahead.

Do not report style preferences as defects. Do not call a test failure a code bug until you have separated code, environment, and test-harness causes. Use the sibling `renef-protocol-audit` skill for deep protocol/framing reviews.

### 4. Write the dated report

Use `references/report-template.md`. Name the file `reports/SUMMARY-YYYY-MM-DD.md`; never overwrite an earlier summary. Add `reports/` to `.gitignore` if it is not already there.

### 5. Fixes (only when asked)

1. Fix only findings you agree with; say why for any you decline.
2. Add or update a test for every behavioral fix.
3. Re-run compileall, unit tests, then e2e (if a device is available), then re-check tools/list.
4. Update the same dated report with **Changes made** and **Verification** sections, including exact test counts and remaining risks.
5. Do not commit, tag, or push on your own; do it only when the user explicitly asks.

## Verdicts

- **APPROVE** — no blocking findings; only informational notes.
- **APPROVE WITH NITS** — Low findings or documentation drift.
- **REQUEST CHANGES** — a Medium/High correctness, security, or test-coverage finding.
- **BLOCK** — a framing defect that can execute user Lua twice, a command-injection vector, a broken deploy, or a release artifact that cannot be trusted.

## Honesty rules

- "Skipped" is not "passed"; list skips separately.
- A green suite in a corrected environment does not erase latent hazards; distinguish active failures from structural risks.
- A finding without a `file:line` or a command is an opinion, not a review result.
- If a change cannot be exercised (no device, no APK, no network), say so explicitly.
- Never push, tag, or publish as part of a review.
