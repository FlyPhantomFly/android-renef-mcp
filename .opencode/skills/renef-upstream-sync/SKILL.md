---
name: renef-upstream-sync
description: Move android-renef-mcp to a newer upstream Renef commit and prepare a release. Use when the user asks to sync or update Renef, bump BINARIES_PIN, check whether the pin is current, adopt a new upstream command or Lua API, refresh bundled scripts, or prepare a version bump. Covers diffing upstream, updating the pin, scripts, docs, tests and version. Never tags, pushes or publishes unless the user explicitly asks.
---

# Syncing with upstream Renef

`renef_mcp/BINARIES_PIN` names the Renef commit whose binaries users download. The tools, docs and pinned agent must describe the same version.

## 1. Compare

```bash
cat renef_mcp/BINARIES_PIN
git ls-remote https://github.com/Byterialab/renef HEAD 'refs/tags/*'
git -C ~/github/renef status -sb
git -C ~/github/renef fetch origin
git -C ~/github/renef log --oneline <pin>..origin/main
```

If nothing changed, say so and stop. Do not switch branches or discard changes in the Renef checkout without asking.

## 2. Read what changed

Diff `<pin>..<new>` for these paths. Commit messages are not enough.

| Upstream path | What it affects here |
|---|---|
| `src/librenef/cmd/`, `transport/server.cpp` | `client.py` commands, reply parsing, timeouts |
| `src/librenef/include/renef/framing.h`, `agent_request.h` | framing and silence limits |
| `src/agent/lua/api_*.c`, `engine.c` | Lua API named in tool descriptions, prompts and the `renef-instrumentation` skill |
| `src/agent/hook/` | hook behaviour, limits, warnings |
| `src/server/main.cpp` | server arguments and socket name |
| `scripts/examples/` | bundled scripts |
| `Makefile` | the capstone patch in `.github/workflows/android-renef-mcp.yml`, which asserts on an exact line |

The registration tables in the C source are authoritative. `RENEF_AI_PROMPT.md` has been wrong before. Update `renef_mcp/docs/lua-api.md` (served as `renef://docs/lua-api`) from them; `LuaApiDocTests.test_covers_every_registered_function` fails while a registered name is missing.

For each workaround in `client.py`, check whether the upstream reason still exists. Stale workarounds produce wrong error messages.

## 3. Update together

1. `renef_mcp/BINARIES_PIN`: full 40-character commit.
2. Scripts: copy changed files to **both** `renef_mcp/scripts/` and `scripts/examples/`, unmodified. The two dirs mirror each other; check with `diff -rq renef_mcp/scripts scripts/examples` (only `LICENSE` may differ). New Renef examples/recipes are Apache-2.0. Update the script count in the README and `test_data.py`.
3. Tool descriptions, server instructions and `renef_expert` in `server.py`, and `renef_mcp/docs/lua-api.md`.
4. README: tool and script counts (the `renef-mcp-count-sync` skill checks them, and the GitHub description), limits, comparison table. Check claims about renef-mcp against its published package.
5. Skills: `renef-instrumentation` for API changes, `renef-protocol-audit` for protocol changes.
6. `Solution_*.md`: each embeds its `.lua` file verbatim. Change both.
7. Version, only for a release: `pyproject.toml`, the fallback in `renef_mcp/__init__.py`, and the project entry in `uv.lock`. Binaries are fetched by package version, so a new pin has no effect for users until a new version is released.

## 4. Verify

- `make check`.
- Build the new commit, deploy with `source="build"`, and run the e2e suite as described in `android-renef-mcp-code-review`.
- Run the bundled `java_hook_engine_test`.
- `uv build`, then confirm the wheel contains the new pin and all scripts.

Local binaries and CI binaries differ byte for byte. After a release exists, test `source="download"` as well.

## 5. Release (only when explicitly asked)

A `v*` tag runs `.github/workflows/android-renef-mcp.yml`: tests, a tag/version check, the binary build, attaching the binaries to the GitHub release, and only then PyPI publishing. A failure at any step stops PyPI. To try the binary build first, run that workflow by hand without a tag (it uploads a workflow artifact and never publishes). Keep the file name: the PyPI trusted publisher is registered for it. After tagging, confirm the release has `renef-android-arm64.tar.gz` and `SHA256SUMS.txt`, then test a clean install with `source="download"`.

PyPI versions cannot be replaced. Show the user the version, pin and diff before tagging.

Finish by reporting old and new pin, what changed for users, checks run, and checks skipped.
