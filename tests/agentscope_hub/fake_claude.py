#!/usr/bin/env python3
"""A stand-in for the ``claude`` CLI in the hub account tests.

- ``setup-token``: prints a sign-in URL, reads a code from the terminal and
  prints a token for ``good-code`` (an error for any other code).
- ``-p --input-format stream-json``: one session; each user line gets an
  answer. The account is the ``CLAUDE_CODE_OAUTH_TOKEN`` (``default`` without
  one). An account named in ``FAKE_CLAUDE_LIMITED`` gets Claude Code's limit
  refusal, and one in ``FAKE_CLAUDE_BADAUTH`` its login refusal. An account
  named in ``FAKE_CLAUDE_CREDITS`` refuses the first request with the plan
  limit while usage credits can pay, then answers. ``FAKE_CLAUDE_CREDITS_STAY_LIMITED``
  keeps that refusal on every request. A model named in
  ``FAKE_CLAUDE_MODEL_LIMITED`` (``--model``) gets the refusal of a limit of
  that model only (the Fable limit) on every account.
- ``--replay-user-messages``: each stdin message is echoed first (``isReplay``),
  as the real CLI does. ``FAKE_CLAUDE_STALE_TASK=1`` with ``--resume``: the
  CLI first reports a stale background task as its own turn with an empty
  ``result`` (the 2026-12-03 manager hang).
- ``-p PROMPT``: one answer, the same way (the account test turn).
- ``auth status --json``: a signed-in identity.
- With ``ANTHROPIC_API_KEY`` (and no OAuth token) the account is ``api``.
  A test key that ends with ``_<name>`` (not ``_test``) is the account
  ``api_<name>``, so tests can tell several keys apart. ``FAKE_CLAUDE_API_BILLING``
  gives the API billing refusal ("Credit balance is too low"): ``1`` for
  every key, or a comma list of these account names. The key itself is
  never logged.

Each start is logged to ``FAKE_CLAUDE_LOG`` as one JSON line.
"""
import json
import os
import sys
import time
import uuid

TOKEN = "sk-ant-oat01-" + "A" * 40 + "_fake-" + "b" * 20


def log(entry: dict) -> None:
    path = os.environ.get("FAKE_CLAUDE_LOG")
    if path:
        with open(path, "a") as fh:
            fh.write(json.dumps(entry) + "\n")


def emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


_credit_tries: dict[str, int] = {}
MODEL = ""  # the --model of this process


def _model_limit(session: str) -> None:
    message = ("You've hit your Fable limit · resets Nov 21, 9pm (America/Sao_Paulo). Switch to another model, "
               "or manage usage credits at https://claude.ai/settings/usage?from=cc_cli_limit_message, to continue.")
    resets = int(time.time()) + 4 * 86400
    emit({"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "resetsAt": resets, "rateLimitType": "seven_day_overage_included",
        "overageStatus": "rejected", "isUsingOverage": False, "unifiedWindows": {
            "seven_day": {"utilization": 0.73, "resetsAt": resets, "status": "allowed"},
            "seven_day_overage_included": {"utilization": 1, "resetsAt": resets, "status": "rejected"}}}})
    emit({"type": "assistant", "error": "rate_limit", "session_id": session,
          "message": {"id": "m-" + uuid.uuid4().hex, "content": [{"type": "text", "text": message}]}})
    emit({"type": "result", "subtype": "success", "is_error": True, "result": message, "session_id": session})


def _plan_limit(session: str, *, overage: str) -> None:
    message = "You've hit your weekly limit · resets Nov 9, 11pm (America/Sao_Paulo)"
    emit({"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "resetsAt": int(time.time()) + 7 * 86400, "rateLimitType": "seven_day",
        "utilization": 1.0, "overageStatus": overage, "isUsingOverage": False,
        "overageDisabledReason": None if overage == "allowed" else "org_level_disabled"}})
    emit({"type": "assistant", "error": "rate_limit", "session_id": session,
          "message": {"id": "m-" + uuid.uuid4().hex, "content": [{"type": "text", "text": message}]}})
    emit({"type": "result", "subtype": "success", "is_error": True, "result": message, "session_id": session})


def answer(account: str, session: str, text: str) -> None:
    emit({"type": "system", "subtype": "init", "session_id": session, "model": "fake"})
    limited = set(filter(None, os.environ.get("FAKE_CLAUDE_LIMITED", "").split(",")))
    badauth = set(filter(None, os.environ.get("FAKE_CLAUDE_BADAUTH", "").split(",")))
    credits = set(filter(None, os.environ.get("FAKE_CLAUDE_CREDITS", "").split(",")))
    if MODEL in set(filter(None, os.environ.get("FAKE_CLAUDE_MODEL_LIMITED", "").split(","))):
        _model_limit(session)
        return
    if account in credits:
        seen = _credit_tries.get(account, 0)
        _credit_tries[account] = seen + 1
        if seen == 0 or os.environ.get("FAKE_CLAUDE_CREDITS_STAY_LIMITED") == "1":
            _plan_limit(session, overage="allowed")
            return
        emit({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "resetsAt": int(time.time()) + 86400, "rateLimitType": "seven_day",
            "overageStatus": "allowed", "isUsingOverage": True}})
    if account in limited:
        emit({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": int(time.time()) + 3600, "rateLimitType": "five_hour",
            "utilization": 1.0, "overageStatus": "rejected", "overageDisabledReason": "org_level_disabled"}})
        message = "You've hit your session limit · resets 6pm (America/Sao_Paulo)"
        emit({"type": "assistant", "error": "rate_limit", "session_id": session,
              "message": {"id": "m-" + uuid.uuid4().hex, "content": [{"type": "text", "text": message}]}})
        emit({"type": "result", "subtype": "success", "is_error": True, "result": message, "session_id": session})
        return
    billing = os.environ.get("FAKE_CLAUDE_API_BILLING", "")
    if account.startswith("api") and (billing == "1" or account in billing.split(",")):
        message = "Credit balance is too low"
        emit({"type": "assistant", "error": "billing_error", "session_id": session,
              "message": {"id": "m-" + uuid.uuid4().hex, "content": [{"type": "text", "text": message}]}})
        emit({"type": "result", "subtype": "success", "is_error": True, "result": message, "session_id": session})
        return
    if account in badauth:
        message = "Invalid API key · Please run /login"
        emit({"type": "assistant", "error": "authentication_failed", "session_id": session,
              "message": {"id": "m-" + uuid.uuid4().hex, "content": [{"type": "text", "text": message}]}})
        emit({"type": "result", "subtype": "success", "is_error": True, "result": message, "session_id": session})
        return
    emit({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "resetsAt": int(time.time()) + 3600, "rateLimitType": "five_hour",
        "unifiedWindows": {"five_hour": {"utilization": 0.25, "status": "allowed"}}}})
    reply = f"hello from {account}"
    emit({"type": "assistant", "session_id": session,
          "message": {"id": "m-" + uuid.uuid4().hex, "content": [{"type": "text", "text": reply}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": reply, "session_id": session,
          "usage": {"input_tokens": 3, "output_tokens": 4}})


def _api_account() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY") or ""
    if not key:
        return ""
    name = key.rsplit("_", 1)[-1]
    return "api" if name == "test" else f"api_{name}"


def main() -> None:
    global MODEL
    args = sys.argv[1:]
    MODEL = args[args.index("--model") + 1] if "--model" in args else ""
    account = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or _api_account() or "default"
    if args[:1] == ["setup-token"]:
        log({"argv": args, "config": os.environ.get("CLAUDE_CONFIG_DIR"), "display": os.environ.get("DISPLAY")})
        sys.stdout.write("Welcome\r\n\x1b[1C\x1b[1COpening browser to sign in\r\n")
        sys.stdout.write("\x1b]8;;https://claude.com/cai/oauth/authorize?code=true&client_id=x&state=s1\x07"
                         "https://claude.com/cai/oauth/authorize?code=true&client_id=x&state=s1\x1b]8;;\x07\r\n")
        sys.stdout.write("Paste code here if prompted > ")
        sys.stdout.flush()
        code = sys.stdin.readline().strip()
        if code == "good-code":
            sys.stdout.write(f"\r\nYour OAuth token (valid for 1 year):\r\n\r\n\x1b[1m{TOKEN}\x1b[22m\r\n")
            sys.stdout.flush()
            time.sleep(30)  # the real CLI waits for a key; the flow stops it
            return
        sys.stdout.write("\r\nOAuth error: Invalid code\r\n")
        sys.stdout.flush()
        sys.exit(1)
    if args[:2] == ["auth", "status"]:
        print(json.dumps({"loggedIn": True, "email": "owner@example.com", "subscriptionType": "max"}))
        return
    resume = args[args.index("--resume") + 1] if "--resume" in args else None
    session = resume or str(uuid.uuid4())
    log({"argv": args, "account": account, "resume": resume, "model": MODEL})
    if "--input-format" in args:
        if resume and os.environ.get("FAKE_CLAUDE_STALE_TASK") == "1":
            # The real CLI (2.1.334) on --resume: a background task of the old
            # process that did not finish becomes its own turn, with an empty
            # result, before the CLI reads stdin.
            emit({"type": "system", "subtype": "task_notification", "session_id": session,
                  "task_id": "b-stale", "status": "stopped"})
            emit({"type": "system", "subtype": "init", "session_id": session, "model": "fake"})
            emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 0, "result": "",
                  "session_id": session})
        for line in sys.stdin:
            message = json.loads(line)
            if "--replay-user-messages" in args:
                emit({"type": "user", "message": message["message"], "session_id": session,
                      "isReplay": True, "uuid": str(uuid.uuid4())})
            text = " ".join(b.get("text", "") for b in message["message"]["content"] if b.get("type") == "text")
            log({"account": account, "input": text})
            answer(account, session, text)
        return
    answer(account, session, args[-1])


if __name__ == "__main__":
    main()
