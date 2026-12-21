"""Unclassified imports stay private until a reviewer supplies a verified period."""


def interpret(message_id: str, text: str, ts: int) -> dict | None:
    if not text.strip():
        return None
    return {"start": ts, "end": None, "availability": "away", "kind": "leave", "uncertain": True}
