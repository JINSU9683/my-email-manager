"""Evidence for identifying one send observed in more than one quote."""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from unicodedata import normalize

from mailmgr.features.ingestion.domain.quote_lines import normalize_line
from mailmgr.features.ingestion.domain.quotes import normalize_subject

SAME_SEND_SECONDS = 360


@dataclass(frozen=True)
class Send:
    subject: str | None
    name: str | None
    address: str | None
    sent_at: datetime
    body: str
    signature: str = ""


def body_key(text: str) -> str:
    text = normalize("NFC", text)
    # The base quote comparison drops addresses and Markdown punctuation. Keep
    # link destinations and numeric signs, which can change the send's meaning.
    literals = re.findall(r"https?://[^\s)<>\"']+|(?<!\w)[-−+]\d+", text)
    return "\x1f".join(["".join(normalize_line(line) for line in text.splitlines()), *literals])


def body_keys(send: Send) -> frozenset[str]:
    """Keys of the whole new body and, when its signature is known, of the body without it.

    A quoting program may drop the sender's signature, so either form identifies the send.
    """
    keys = {body_key(send.body)}
    text, signature = send.body.strip(), send.signature.strip()
    if signature and text.endswith(signature) and (bare := body_key(text[: -len(signature)])):
        keys.add(bare)
    return frozenset(keys)


def _meaningful(keys: frozenset[str]) -> frozenset[str]:
    return frozenset(key for key in keys if sum(c.isalnum() for c in key) >= 12)


def unique_send(send: Send, candidates: Iterable[tuple[int, Send]]) -> int | None:
    """Match title and full body (with or without signature) within the time limit, uniquely."""
    title, bodies = normalize_subject(send.subject), _meaningful(body_keys(send))
    if not title or not bodies:
        return None
    compatible = [
        (ident, other)
        for ident, other in candidates
        if abs((send.sent_at - other.sent_at).total_seconds()) <= SAME_SEND_SECONDS
        and normalize_subject(other.subject) == title
        and bodies & _meaningful(body_keys(other))
    ]
    matches = [
        ident
        for ident, other in compatible
        if _sender_agrees(send, other, [candidate for _, candidate in compatible])
    ]
    return matches[0] if len(matches) == 1 else None


def _sender_agrees(send: Send, other: Send, candidates: Sequence[Send]) -> bool:
    address = (send.address or "").strip().casefold()
    remote = (other.address or "").strip().casefold()
    if address and remote:
        return address == remote
    name = (send.name or "").strip().casefold()
    if not name or name != (other.name or "").strip().casefold():
        return False
    addresses = {
        (item.address or "").strip().casefold()
        for item in candidates
        if (item.name or "").strip().casefold() == name and item.address
    }
    if address:
        addresses.add(address)
    return len(addresses) == 1
