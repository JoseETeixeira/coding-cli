"""Add an Anthropic API key to the hub key store, with hidden input.

    cd ~/coding-cli
    ~/.local/share/agentscope/venv/bin/python -m agentscope_hub.add_api_key --label NAME
    ~/.local/share/agentscope/venv/bin/python -m agentscope_hub.add_api_key --replace ID
    ~/.local/share/agentscope/venv/bin/python -m agentscope_hub.add_api_key --list

The key is read with ``getpass`` (or from a pipe on stdin), never from
argv. It goes to the same store as the "Add API key" form of
``/claude-accounts`` (``claude_accounts.add_api_key``). The command prints
the id, the label and the last 4 characters, never the key. A running hub
with the key store uses the new key at its next turn; no restart.
"""
from __future__ import annotations

import argparse
import getpass
import sys

from agentscope_hub import claude_accounts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--label", default="", help="the name of the key on the page")
    parser.add_argument("--replace", metavar="ID", help="give a new key to this key id")
    parser.add_argument("--list", action="store_true", help="show the keys (id, label, state, last 4 characters)")
    args = parser.parse_args(argv)
    if args.list:
        rows = [r for r in claude_accounts.listing()["accounts"] if r["kind"] == "api"]
        for row in rows:
            print(f"{row['id']}\t{row['label']}\t{row['status']}\t…{row.get('last4') or ''}")
        if not rows:
            print("No API key is in the store.")
        return 0
    if sys.stdin.isatty():
        key = getpass.getpass("Anthropic API key (the input is hidden): ")
    else:
        key = sys.stdin.readline()
    try:
        account = claude_accounts.add_api_key(args.label, key, args.replace)
    except KeyError as exc:
        print(f"error: no API key with the id {exc.args[0]!r}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"error: {claude_accounts.redact(str(exc))}", file=sys.stderr)
        return 1
    finally:
        key = ""
    print(f"Stored {account.id} ({account.label}), key …{_last4(account.id)}, "
          f"in {claude_accounts.api_keys_dir()}.")
    return 0


def _last4(account_id: str) -> str:
    return next((str(r.get("last4") or "") for r in claude_accounts._api_rows() if r["id"] == account_id), "")


if __name__ == "__main__":
    sys.exit(main())
