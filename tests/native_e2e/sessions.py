#!/usr/bin/env python3
"""T3's own record of each provider instance's sessions (test harness only; runs in the coordinator).

  sessions.py INSTANCE...   one JSON object: {INSTANCE: {"bindings": [[thread, session, status]],
                                                        "effects": [[effect, status, thread, session]]}}

`bindings` are the thread bindings of the instance's sessions in T3's projection and `effects` the
provider-session.detach effects T3's effect outbox holds for them, read with lib/t3_sessions.py's read-only queries
(the ones boat-worker stop uses), so the evidence is T3's database as it is, never written to.
"""
import json
import sys

sys.path.insert(0, "/opt/t3-boat/lib")
import t3_sessions  # noqa: E402

print(json.dumps({instance: {
    "bindings": [list(row) for row in t3_sessions.bindings(instance)],
    "effects": [[effect, *row] for effect, row in sorted(t3_sessions.detach_effects(instance).items())],
} for instance in sys.argv[1:]}, sort_keys=True))
