"""What memgit cloud signup tells the server about where the account came from
(memgit-cloud docs/PROTOCOL.md section 4c): how memgit was installed, its version, an
optional answer to "How did you hear about memgit?", and a ref from MEMGIT_REF when a
guide or teammate set one. Nothing else; the server drops anything it does not expect.
"""
from __future__ import annotations

import os

# Keep in step with memgit-cloud api/app/attribution.py HEARD.
HEARD = (
    ("search", "Search engine"),
    ("ai-assistant", "An AI assistant suggested it"),
    ("github", "GitHub"),
    ("mcp-directory", "An MCP directory (registry, Glama, a list)"),
    ("claude-plugin", "Claude Code plugin marketplace"),
    ("package-registry", "PyPI, npm or Homebrew"),
    ("hacker-news", "Hacker News"),
    ("reddit", "Reddit"),
    ("x", "X (Twitter)"),
    ("linkedin", "LinkedIn"),
    ("youtube", "YouTube"),
    ("blog-or-newsletter", "A blog or newsletter"),
    ("friend-or-colleague", "A friend or colleague"),
    ("teammate-invite", "A teammate invited me"),
    ("other", "Somewhere else"),
)
HEARD_KEYS = tuple(k for k, _ in HEARD)


def install_channel(path: str | None = None) -> str:
    """Read from where this memgit package lives on disk."""
    p = (path or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))).replace("\\", "/").lower()
    if ".memgit-npm-venv" in p:
        return "npm"             # the npm package and the Claude Code plugin share this venv
    if "/pipx/" in p:
        return "pipx"
    if "/uv/tools/" in p or "/uv/archive" in p:
        return "uv"
    if "/cellar/" in p or "homebrew" in p or "linuxbrew" in p:
        return "brew"
    if "chocolatey" in p:
        return "choco"
    if "site-packages" in p or "dist-packages" in p:
        return "pip"
    return "source"


def collect(heard: str | None = None) -> dict:
    from .. import __version__
    out = {"install": install_channel(), "cli_version": __version__}
    if heard in HEARD_KEYS:
        out["heard"] = heard
    ref = (os.environ.get("MEMGIT_REF") or "").strip()
    if ref:
        out["ref"] = ref[:64]
    return out


def ask(console, invite: str | None) -> str | None:
    """One optional question; Enter skips it. Not asked without a terminal."""
    import sys
    if invite:
        return "teammate-invite"
    if not sys.stdin.isatty():
        return None
    console.print("[dim]Optional: how did you hear about memgit? Pick a number, or press Enter to skip.[/dim]")
    for i, (_k, label) in enumerate(HEARD, 1):
        console.print(f"[dim]  {i:>2}. {label}[/dim]")
    try:
        answer = input("  > ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if answer.isdigit() and 1 <= int(answer) <= len(HEARD):
        return HEARD[int(answer) - 1][0]
    return None
