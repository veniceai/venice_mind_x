"""Small helpers — URL extraction, etc."""
import re
from typing import Dict, List, Optional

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


def keep_both_ends(text: str, limit: int) -> str:
    """`text` within about `limit` characters: its first third and the rest from its end."""
    if len(text) <= limit:
        return text
    head = limit // 3
    return f"{text[:head]}\n[…]\n{text[len(text) - (limit - head):]}"


def windows(parts: Dict[str, str], size: int, overlap: int) -> List[Dict[str, str]]:
    """The texts in `parts` (field → text), taken in order as one stream and cut into
    windows of at most `size` characters that overlap by `overlap`; each window keeps
    its slices under their fields. Every character lands in at least one window."""
    total = sum(len(v) for v in parts.values())
    if total <= size:
        return [dict(parts)]
    out, start = [], 0
    while True:
        end = min(total, start + size)
        window, offset = {}, 0
        for field, text in parts.items():
            a, b = max(start, offset), min(end, offset + len(text))
            window[field] = text[a - offset:b - offset] if a < b else ""
            offset += len(text)
        out.append(window)
        if end == total:
            return out
        start = end - overlap
