# Two-developer sync: why an open session heard a teammate late, and the change watch

## The defect

A session pulled from memgit cloud on its first read and on every save. Between those, a read
pulled only once the last sync was 300 s old (FETCH_MAX_AGE_SECS in memgit/cloud/auto.py), and
the Claude Code prompt hook used the same rule. Measured on api.memgit.dev, 2026-12-11, core
9de51e4: an open dev A session found a fact dev B saved after **301 s** (gap_test.py).

## Options weighed

**A shorter read window (60 s).** One line of code. Every due read spawns a sync worker (0.46 s
wall on a small store, measured 2026-12-11), makes two GET /refs calls, waits up to 3 s and
reloads the store, so a busy session pays that once a minute and still waits up to 60 s. It is
also a fixed-interval remote poll, which the owner ruled out on 2026-12-01
(no-frequent-remote-polling-push-or-hourly-or-local-only).

**A cheap version check on each read.** The ref's version is a plain integer, so comparing it
with state.json needs no decryption (measured: GET /refs 62 to 65 ms warm on the 10,000-memory
Mac store, remote 1411 equal to local 1411). It still polls on every read and still misses a
change until the agent happens to read.

**A change notification (chosen).** The industry shape for clients that cannot accept inbound
connections is a held request on a cursor (Dropbox list_folder/longpoll). The server answers
the moment the ref moves. Nothing runs when nobody works.

## What was built

Server, memgit-cloud api/app/watch.py and GET /v1/repos/{rid}/refs/{ref_id}/watch (PROTOCOL 4d):

- Held at most **55 s**. Azure Container Apps ingress (Envoy) cancels a request at 240 s. No
  Cloudflare sits in front (no cf-ray header, checked 2026-12-11), so 240 s is the binding limit.
- Answers the version only, so end-to-end encryption is unchanged.
- A write on the same replica wakes waiters at once. A write on the other replica (maxReplicas
  2) is found by re-reading the ref every 2 s, one read per ref per replica, only while someone
  waits.
- Same bearer token, membership and entitlement checks as GET /refs, a watch rate class (120 a
  minute per user), at most 8 open watches per user (429 with Retry-After), ref id must be 64
  lowercase hex, Cache-Control no-store, hub state dropped when the last waiter leaves.

Client, memgit core memgit/cloud/watch.py, started from mcp_server.sync_before_read:

- One watcher per store (cloud/watch.lock, the sync worker's liveness rules), only while the MCP
  session is active: it stops after 15 minutes without a tool call.
- On a change it starts the ordinary background sync and writes cloud/watch-changed.json. The
  next read waits up to 3 s for that pull, as a session's first read does.
- A change heard while this machine's own sync runs is settled first (up to 5 s), so its own
  push is not pulled again. Found in the local dry run: the first build ran one extra no-op
  sync per save.
- Errors back off with full jitter to 300 s, Retry-After is honoured, 401/402/403 stop it, and
  404/405 (a server without the endpoint) park it for an hour while the 300 s rule carries on.
  MEMGIT_WATCH=0 turns it off.

## Measured

Local API (MemoryStore, uvicorn on 127.0.0.1), two fresh stores in one team, real MCP servers
over stdio, 2026-12-11:

| check | result |
|---|---|
| open session finds a teammate's save (5 trials) | **0.5 s** each, the first search after the save |
| same, watcher off (control) | not found within 60 s |
| quiet open session | **2** watch requests in 110 s |
| the original six checks (push, first read, repo-only scope, reply) | all pass |

Against live api.memgit.dev, which does not have the endpoint yet: the new client got 404, parked
in 0.33 s and left the 300 s rule in place.

After the roll to API v21 and the memgit 0.21.0 release (2026-12-11, live api.memgit.dev, the same two
stores): live_watch_test.py, an open dev A session found each of 5 dev B saves on its first search
after them in 2.1, 1.7, 1.6, 1.7 and 1.8 s, measured from B's save call, so B's own background push
is inside each figure. devab_test.py run 499D85: 7 of 7, including the open-session check that
measured 301 s on v20.

Tests: memgit-cloud API suite 97 (10 new in tests/test_watch.py); memgit core 887 (18 new in
tests/test_cloud_watch.py). The wake test fails with the notify removed, and the settle test
fails with the settle step removed.

## Cost and limits

Azure bills an idle replica at the reduced idle rate, and each subscription gets 180,000
vCPU-seconds and 360,000 GiB-seconds free a month (learn.microsoft.com/azure/container-apps/billing,
read 2026-12-11). At 0.25 vCPU and 0.5 GiB that is 200 replica-hours a month before any charge.
A held watch keeps a replica up while someone works, where minReplicas 0 let it sleep before.

The HTTP scale rule is the platform default (rules null), so held watches count as concurrent
requests and enough open sessions start the second replica.

## Scripts

devab_test.py (the live two-developer checks), gap_test.py (the 301 s measurement),
local_watch_test.py, local_control.py and local_regress.py (the dry run on a local API). Paths
inside them point at session scratchpads.
