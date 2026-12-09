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


def body_key(text: str) -> str:
    text = normalize("NFC", text)
    # The base quote comparison drops addresses and Markdown punctuation. Keep
    # link destinations and numeric signs, which can change the send's meaning.
    literals = re.findall(r"https?://[^\s)<>\"']+|(?<!\w)[-−+]\d+", text)
    return "\x1f".join(["".join(normalize_line(line) for line in text.splitlines()), *literals])


def restored_body_keys(body: str, signature: str = "") -> frozenset[str]:
    """Body keys of a restored copy: the whole body and, if it ends with one, the body without its signature.

    Different mail programs quote one send with or without the sender's signature, so two restored
    copies of the same send agree when any of their keys agree. Keys without letters or digits are not
    evidence.
    """
    body = body.replace("\r\n", "\n").strip()
    signature = signature.replace("\r\n", "\n").strip()
    texts = [body]
    if signature and body.endswith(signature):
        texts.append(body[: -len(signature)])
    return frozenset(key for key in map(body_key, texts) if any(c.isalnum() for c in key))


def same_restorations(send: Send, signature: str, candidates: Iterable[tuple[int, Send, str]]) -> list[int]:
    """Restored copies of one send: same time and normalized title, a shared body key, an agreeing sender.

    Unlike `unique_send`, the quote header time must be equal, because both copies were read from quote
    headers of the same send. Every compatible copy is returned so that the caller can pick its
    representative.
    """
    title, keys = normalize_subject(send.subject), restored_body_keys(send.body, signature)
    if not keys:
        return []
    compatible = [
        (ident, other)
        for ident, other, other_signature in candidates
        if other.sent_at == send.sent_at
        and normalize_subject(other.subject) == title
        and keys & restored_body_keys(other.body, other_signature)
    ]
    others = [other for _, other in compatible]
    return [ident for ident, other in compatible if sender_agrees(send, other, others)]


def unique_send(send: Send, candidates: Iterable[tuple[int, Send]]) -> int | None:
    """Match title and full body within the time limit, with a unique compatible identity."""
    title, body = normalize_subject(send.subject), body_key(send.body)
    if not title or sum(c.isalnum() for c in body) < 12:
        return None
    compatible = [
        (ident, other)
        for ident, other in candidates
        if abs((send.sent_at - other.sent_at).total_seconds()) <= SAME_SEND_SECONDS
        and normalize_subject(other.subject) == title
        and body_key(other.body) == body
    ]
    matches = [
        ident
        for ident, other in compatible
        if sender_agrees(send, other, [candidate for _, candidate in compatible])
    ]
    return matches[0] if len(matches) == 1 else None


def sender_agrees(send: Send, other: Send, candidates: Sequence[Send]) -> bool:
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
