"""Talk to a coding-cli agent of the AgentScope service from any terminal.

    agents                          # list the agents
    agents ask [-a AGENT] "text"    # one task; starts a new session
    agents chat [-a AGENT]          # the same task, in the terminal
    agents ask --continue ...       # keep the session for this folder

``ask`` starts a new session. That is the ``/clear`` between tasks.
``chat`` continues the same task. ``--continue`` keeps the ask session.
The session is the same one as in the web UI (http://localhost:3001/agents).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agentscope_hub import client, session_policy  # noqa: E402

SESSIONS = client.STATE / "ask-sessions.json"
DIM, RESET, BOLD = ("\033[2m", "\033[0m", "\033[1m") if sys.stdout.isatty() else ("", "", "")


def load() -> dict:
    try:
        return json.loads(SESSIONS.read_text())
    except (OSError, ValueError):
        return {}


def save(data: dict) -> None:
    SESSIONS.parent.mkdir(parents=True, exist_ok=True)
    SESSIONS.write_text(json.dumps(data, indent=1))


def printer(verbose: bool):
    state = {"thinking": False}

    def on_event(event: dict) -> None:
        kind = event.get("type", "")
        if kind == "TEXT_BLOCK_DELTA":
            if state["thinking"]:
                sys.stdout.write(RESET + "\n")
                state["thinking"] = False
            sys.stdout.write(event.get("delta", ""))
        elif kind == "THINKING_BLOCK_DELTA" and verbose:
            if not state["thinking"]:
                sys.stdout.write(DIM)
                state["thinking"] = True
            sys.stdout.write(event.get("delta", ""))
        elif kind == "TOOL_CALL_START":
            sys.stdout.write(f"\n{DIM}▸ {event.get('tool_call_name') or event.get('name') or 'tool'}{RESET}\n")
        elif kind == "REQUIRE_USER_CONFIRM":
            sys.stdout.write(f"\n{BOLD}A tool call waits for your approval in the web UI.{RESET}\n")
        elif kind in ("TEXT_BLOCK_END",):
            sys.stdout.write("\n")
        sys.stdout.flush()

    return on_event


def session_for(args: argparse.Namespace, agent: dict) -> str:
    folder = os.path.abspath(args.dir)
    key = f"{agent['data']['name']}|{folder}|{args.model}"
    if args.provider or args.effort:
        key += f"|{args.provider}|{args.effort}"
    sessions = load()
    if session_policy.fresh_terminal(command=args.command, force_new=args.new,
                                     continue_session=args.continue_session, has_session=key in sessions):
        sessions[key] = client.new_session(agent["id"], f"{os.path.basename(folder)} (terminal)",
                                           args.model, workdir=folder, effort=args.effort, provider=args.provider)
        save(sessions)
    return sessions[key]


def main() -> None:
    parser = argparse.ArgumentParser(prog="agents", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="list", choices=("list", "ask", "chat", "models"))
    parser.add_argument("text", nargs="*")
    parser.add_argument("-a", "--agent", default=os.environ.get("AGENTSCOPE_HUB_AGENT", "batman"))
    parser.add_argument("-m", "--model", default=client.DEFAULT_MODEL)
    parser.add_argument("-e", "--effort", default="")
    parser.add_argument("--provider", default="", help="provider type; empty: infer from model")
    parser.add_argument("-C", "--dir", default=os.getcwd(), help="the folder the agent works in")
    parser.add_argument("--new", action="store_true", help="start a new session")
    parser.add_argument("--continue", dest="continue_session", action="store_true",
                        help="ask: keep the session for this folder (the same task)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show thinking and CLI activity")
    args = parser.parse_args()
    try:
        if args.command == "list":
            for name, record in sorted(client.agents().items()):
                if record["data"].get("hidden"):
                    continue
                data = record["data"]
                nested = (data.get("chat_config") or {}).get("invite_config") or {}
                legacy = data.get("invite_config") or {}
                invite = nested.get("invite_description") or legacy.get("invite_description") or ""
                print(f"{BOLD}{name}{RESET}  {DIM}{invite[:110]}{RESET}")
            return
        if args.command == "models":
            for name, (kind, _, _) in sorted(client.models().items()):
                print(f"{name}  {DIM}{kind}{RESET}")
            return
        agents = client.agents()
        if args.agent not in agents:
            raise client.ServiceError(f"Unknown agent {args.agent!r}. Known: {', '.join(sorted(agents))}")
        agent = agents[args.agent]
        session = session_for(args, agent)
        print(f"{DIM}{args.agent} · {args.model} · {os.path.abspath(args.dir)}\n"
              f"{client.session_url(agent['id'], session)}{RESET}", file=sys.stderr)
        texts = [" ".join(args.text)] if args.command == "ask" else []
        if args.command == "ask" and not texts[0]:
            texts = [sys.stdin.read()]
        while True:
            if not texts:
                try:
                    line = input(f"\n{BOLD}you>{RESET} ")
                except EOFError:
                    return
                if not line.strip():
                    continue
                texts = [line]
            result = client.run(agent["id"], session, texts.pop(0), printer(args.verbose))
            if result["error"]:
                print(f"\n{BOLD}error:{RESET} {result['error']}", file=sys.stderr)
            if args.command == "ask":
                return
    except client.ServiceError as exc:
        print(f"agents: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n(stopped; the agent turn continues in the service)", file=sys.stderr)


if __name__ == "__main__":
    main()
