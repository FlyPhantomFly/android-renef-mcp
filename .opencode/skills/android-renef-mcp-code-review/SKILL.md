---
name: android-renef-mcp-code-review
description: Code review for android-renef-mcp changes. Use when the user asks for a code review, a review before merge/push, a review of the current diff or latest release, or a dated review summary. Inspects the working tree and recent commits, runs the standing checks and tests, records findings with file:line and severity, and writes reports/SUMMARY-YYYY-MM-DD.md with the run date in the filename and title. Read-only unless the user explicitly asks for fixes; commit or push only when explicitly instructed.
---

# Android RE NEF MCP Code Review

A review is a judgment about whether the change is correct, safe, tested, and consistent with this repo — not a summary of the diff. The deliverable is a dated report under `reports/`, not a patch, unless the user explicitly asks you to fix what you find.

## Standing facts about this repo

- stdio MCP server (`FastMCP("renef")`), 39 tools, one `renef_*` namespace.
- One single-client text-protocol connection to `renef_server` on the device (adb forward tcp:1907). The client holds the connection for the whole process; everything is serialized by `SessionManager`'s RLock.
- Host-side code is stdlib + `mcp`; no runtime dependency on the device binaries. Binaries are optionally downloaded from this repo's release assets and SHA256-verified.
- `tests/` and `reports/` are gitignored (local-only); the review skills are committed under `.opencode/skills/`. The published wheel contains only `renef_mcp/`.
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

If the `renef` MCP namespace is connected, call `renef_status` and `tools/list`; compare the tool count and each tool's input schema against `server.py`. If the device is unavailable, record that as a limitation — never report a skipped check as passed.

### 3. Review the change

Read `references/review-checklist.md` first. Focus on changed files, then contracts they touch: tool schema vs implementation, `_SERIALIZE`-style state ownership, adb command construction, docs claims, and data files. For every finding record:

- `file:line`
- what is wrong and the impact
- the evidence (command output, test, or quoted code)
- severity (High / Medium / Low) and confidence
- the smallest correct fix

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
