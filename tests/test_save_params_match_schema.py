"""save_memory's known-argument list must match the arguments its schema publishes.

In 0.20.0 share was added to the schema but not to SAVE_PARAMS, so every org share
returned both "shared with every repository under ..." and "ignored unknown argument(s):
share", and an agent read the second and reported the share as lost (measured 2026-12-11).
"""
import asyncio

from memgit.markup import SAVE_PARAMS
from memgit.mcp_server import handle_tool, tool_definitions
from memgit.repo import Repository


def test_every_schema_argument_is_known():
    t = next(x for x in tool_definitions() if x.name == "save_memory")
    assert set(t.inputSchema["properties"]) == set(SAVE_PARAMS)


def test_share_org_reply_has_no_unknown_argument_warning(tmp_path, monkeypatch):
    repo = Repository.init(tmp_path / "store")
    out = asyncio.run(handle_tool(repo, "save_memory",
                                  {"slug": "x-share", "rule": "a contract fact", "share": "org"}, remote=True))
    assert "ignored unknown argument" not in out[0].text
