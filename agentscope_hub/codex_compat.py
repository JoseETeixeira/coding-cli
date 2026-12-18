#!/usr/bin/env python3
"""Start Codex for a hub process that still has the old resume command.

Set the hub's Codex credential executable to this file through its API.
This lets active turns finish without a service restart. The launcher moves
only misplaced directory options. It keeps the sandbox and all other options.
The corrected command builder also works with this launcher.
"""
from __future__ import annotations

import os
import sys


def normalize(args: list[str]) -> list[str]:
    if args[:2] != ["exec", "resume"]:
        return args
    directories, rest = [], []
    index = 2
    takes_value = {"-c", "--config", "-m", "--model", "-i", "--image", "-o",
                   "--output-last-message", "--output-schema", "--enable", "--disable",
                   "--thread-source", "--cyber-access-program"}
    while index < len(args):
        arg = args[index]
        if arg == "--" or not arg.startswith("-") or arg == "-":
            rest.extend(args[index:])
            break
        if arg == "--add-dir" and index + 1 < len(args):
            directories.extend(args[index:index + 2])
            index += 2
        elif arg.startswith("--add-dir="):
            directories.append(arg)
            index += 1
        elif arg in takes_value and index + 1 < len(args):
            rest.extend(args[index:index + 2])
            index += 2
        else:
            rest.append(arg)
            index += 1
    return ["exec", *directories, "resume", *rest]


if __name__ == "__main__":
    os.execvp("codex", ["codex", *normalize(sys.argv[1:])])
