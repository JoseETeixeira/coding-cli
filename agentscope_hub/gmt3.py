"""Times that a person reads: GMT-3 (America/Sao_Paulo, fixed offset -03:00).

Stored times, logs and machine-read JSON stay UTC or ISO. Use ``stamp`` only
in text that the owner or an agent reads.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

ZONE = timezone(timedelta(hours=-3), "GMT-3")
LABEL = "GMT-3"


def stamp(epoch: float | None = None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """``epoch`` (now if None) as text in GMT-3, with the label GMT-3 after it."""
    moment = datetime.fromtimestamp(time.time() if epoch is None else epoch, ZONE)
    return f"{moment.strftime(fmt)} {LABEL}"
