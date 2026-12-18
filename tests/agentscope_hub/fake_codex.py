#!/usr/bin/env python3
"""A Codex fixture that uses the installed CLI to validate its arguments."""
import json
import os
import subprocess
import sys

args = sys.argv[1:]
parsed = subprocess.run([os.environ["REAL_CODEX"], *args, "--help"], capture_output=True)
if parsed.returncode:
    sys.stderr.buffer.write(parsed.stderr)
    sys.exit(parsed.returncode)
prompt = sys.stdin.read()
with open(os.environ["FAKE_CODEX_LOG"], "a") as out:
    out.write(json.dumps({"args": args, "prompt": prompt}) + "\n")
print(json.dumps({"type": "thread.started", "thread_id": "00000000-0000-4000-8000-000000000001"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "codex accepted"}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))
