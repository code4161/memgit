# Two-developer sync test, 2026-12-11

Drives two real memgit MCP servers over stdio (dev A backend store, dev B frontend store, one cloud team) and uses only MCP tools; no sync command is run.

Run 73FB11 on core 9de51e4: 6 of 7 checks passed. A save pushed in about 1 s; a new session on the other store saw it on its first read (0.63 s and 0.75 s); a repo-only fact did not cross. Failed: a session already open saw the teammate's new fact only after 301 s (gap_test.py), the FETCH_MAX_AGE_SECS window.

Paths inside the scripts point at session scratchpads and need editing to rerun.
