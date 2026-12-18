#!/usr/bin/env python3
"""A stand-in for ``codex exec --json`` in the API-step tests.

A run with ``CODEX_API_KEY`` is an API run; any other run uses the plan.
``FAKE_CODEX_PLAN_LIMIT=1`` refuses plan runs with the usage-limit error, and
``FAKE_CODEX_API_QUOTA=1`` refuses API runs with ``insufficient_quota``.
``FAKE_CODEX_WARNING=1`` sends a non-fatal warning item first (as the live
"could not update marketplace" item), and ``FAKE_CODEX_CRASH=1`` fails every
run with an error that is not a limit. Each
start is logged to ``FAKE_CODEX_LOG`` (argv, home, prompt). The key itself is
never logged.
"""
import json
import os
import sys

args = sys.argv[1:]
api = bool(os.environ.get("CODEX_API_KEY"))
prompt = sys.stdin.read()
resume = args[-2] if "resume" in args else None  # ... resume [options] THREAD -
with open(os.environ["FAKE_CODEX_LOG"], "a") as out:
    out.write(json.dumps({"argv": args, "api": api, "home": os.environ.get("CODEX_HOME"),
                          "model": args[args.index("-m") + 1], "resume": resume, "prompt": prompt}) + "\n")


def emit(event: dict) -> None:
    print(json.dumps(event), flush=True)


emit({"type": "thread.started", "thread_id": resume or "00000000-0000-4000-8000-0000000000aa"})
if os.environ.get("FAKE_CODEX_WARNING") == "1":
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "error",
                                             "message": "Codex could not update marketplace `story-skills`"}})
if os.environ.get("FAKE_CODEX_CRASH") == "1":
    emit({"type": "turn.failed", "error": {"message": "stream disconnected before completion"}})
    sys.exit(1)
if not api and os.environ.get("FAKE_CODEX_PLAN_LIMIT") == "1":
    message = "You've hit your usage limit. Upgrade to Pro, or try again in 2 hours 5 minutes."
    emit({"type": "error", "message": message})
    emit({"type": "turn.failed", "error": {"message": message}})
    sys.exit(1)
if api and os.environ.get("FAKE_CODEX_API_QUOTA") == "1":
    message = "Quota exceeded. Check your plan and billing details."
    emit({"type": "error", "message": message})
    emit({"type": "turn.failed", "error": {"message": message}})
    sys.exit(1)
emit({"type": "item.completed", "item": {"type": "agent_message", "text": f"codex {'api' if api else 'plan'} answered"}})
emit({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
