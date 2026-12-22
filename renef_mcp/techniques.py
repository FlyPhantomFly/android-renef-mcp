"""Vendored technique documentation loader (from ahmeth4n/renef-mcp, MIT).

Currently ships the ssl_pinning knowledge base: platform-mapped markdown that
explains how certificate pinning works per framework (android_native, flutter,
react_native, unity, xamarin, cordova/ionic) and how to bypass it.  Exposed to
agents via the renef_technique_list / renef_technique tools.
"""

from __future__ import annotations

import json
from pathlib import Path

_TECH_DIR = Path(__file__).resolve().parent / "techniques"

# Keep assembled documents within a sane context budget.
MAX_CHARS = 120_000

# The vendored guides explain the techniques with Frida JavaScript. Say so
# before anything else, so an agent does not paste that code into renef_exec.
RENEF_NOTE = """\
> **Note for Renef users.** The code examples in this guide are **Frida
> JavaScript** (`Java.perform`, `Interceptor.attach`, `.implementation`). They
> do not run in Renef. Use them to learn which classes and functions to target,
> then write Renef Lua:
>
> - ready-made Renef scripts: `renef_get_script("ssl_unpin")` (Java and native
>   TLS checks) and `renef_get_script("flutter_ssl")` (Flutter / BoringSSL);
> - the Renef API: resource `renef://docs/lua-api`. Java hooks are
>   `hook("pkg/Class", "method", "(sig)V", {onEnter=..., onLeave=...})`;
>   `args.skip = true` skips a void method; native hooks take a library offset.
"""


def list_categories() -> dict[str, list[str]]:
    """Map technique category -> available platforms."""
    out: dict[str, list[str]] = {}
    for category_dir in sorted(_TECH_DIR.iterdir()):
        mapping = category_dir / "platform_mapping.json"
        if category_dir.is_dir() and mapping.is_file():
            data = json.loads(mapping.read_text(encoding="utf-8"))
            out[category_dir.name] = sorted(data.get("platforms", {}))
    return out


def get_technique(category: str, platform: str) -> str:
    """Assemble the markdown documents for category+platform.

    Platform names are normalized like upstream: case-insensitive, hyphens to
    underscores, with common aliases (android -> android_native,
    rn/reactnative -> react_native, cordova/ionic -> cordova_ionic).
    """
    categories = list_categories()
    if category not in categories:
        raise ValueError(
            f"unknown technique category {category!r}; "
            f"available: {', '.join(categories)}"
        )
    mapping = json.loads(
        (_TECH_DIR / category / "platform_mapping.json").read_text(encoding="utf-8")
    )

    key = platform.strip().lower().replace("-", "_")
    aliases = {
        "android": "android_native",
        "rn": "react_native",
        "reactnative": "react_native",
        "cordova": "cordova_ionic",
        "ionic": "cordova_ionic",
    }
    key = aliases.get(key, key)
    if key not in mapping.get("platforms", {}):
        raise ValueError(
            f"unknown platform {platform!r} for {category}; "
            f"available: {', '.join(sorted(mapping['platforms']))}"
        )

    base = _TECH_DIR / category
    sections = []
    for filename in mapping["platforms"][key].get("files", []):
        path = base / filename
        if not path.is_file():
            continue
        sections.append(path.read_text(encoding="utf-8", errors="replace"))

    text = RENEF_NOTE + "\n---\n\n" + "\n\n---\n\n".join(sections)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + f"\n\n... [truncated, {len(text) - MAX_CHARS} chars dropped]"
    return text
