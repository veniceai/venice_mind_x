"""Small helpers — URL extraction, etc."""
import re
from typing import Iterable, List, Optional

_URL_RE = re.compile(r"https?://[^\s)]+", re.IGNORECASE)


def extract_urls_from_entities(entities: Optional[dict]) -> List[str]:
    if not entities:
        return []
    urls = []
    for u in entities.get("urls", []):
        expanded = u.get("unwound_url") or u.get("expanded_url") or u.get("url")
        if expanded and isinstance(expanded, str):
            urls.append(expanded)
    return list(dict.fromkeys(urls))


def extract_urls_from_text(text: Optional[str]) -> List[str]:
    if not text:
        return []
    return list(dict.fromkeys(_URL_RE.findall(text)))


_GAP = "\n[…]\n"


def keep_both_ends(text: str, limit: int, needles: Iterable[str] = ()) -> str:
    """`text` within about `limit` characters: its start and its end, and between them
    the passages around any of `needles` (handles, post ids, search terms) that a
    plain cut would drop."""
    if len(text) <= limit:
        return text
    head, tail = limit // 4, limit // 2
    middle = text[head:len(text) - tail]
    spans = [
        middle[max(0, m.start() - 300):m.end() + 300]
        for needle in needles if needle
        for m in re.finditer(re.escape(needle), middle, re.IGNORECASE)
    ]
    found = _GAP.join(dict.fromkeys(spans))[:limit - head - tail]
    if not found:
        head = limit // 3
        tail = limit - head
    return _GAP.join(part for part in (text[:head], found, text[len(text) - tail:]) if part)
