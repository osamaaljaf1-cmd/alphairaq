"""On the staging copy (STAGING=1) nothing is announced to anyone: new bell events, smart alerts and chat /
WhatsApp message rows are dropped before they are written, so testing never notifies a rep."""
from __future__ import annotations

import os

from sqlalchemy import event
from sqlalchemy.orm import Session

_installed = False


def _quiet_types() -> tuple:
    from models.chat_messages import Chat_messages
    from models.messages import Messages
    from models.order_deliveries import OrderEvents
    from models.smart_alerts import SmartAlerts

    return (OrderEvents, SmartAlerts, Chat_messages, Messages)


def _before_flush(session: Session, _ctx, _instances) -> None:
    if os.environ.get("STAGING") != "1":
        return
    quiet = _quiet_types()
    for obj in list(session.new):
        if isinstance(obj, quiet):
            session.expunge(obj)


def install() -> None:
    global _installed
    if _installed:
        return
    event.listen(Session, "before_flush", _before_flush)
    _installed = True
