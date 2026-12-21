"""Last check on a reply before it posts, judged by Clef.

The uncensored lane model is abliterated, so the prompt's rules may not hold on
their own. This asks the decision model whether the final reply crosses a hard
line, states something about a real person or recent event that the thread
and sources don't support, speculates about anyone's health, private life or
alleged wrongdoing, or quotes
returns for Venice's tokens. It is deliberately narrow (everything else posts
as written). If the check itself errors it raises ClefUnavailable, so nothing
posts unchecked; the bot retries the mention on its next poll.
"""
import logging
from typing import Iterable, List, Optional, Union

import requests

from config import Config
from router import ClefUnavailable

logger = logging.getLogger(__name__)

QUESTIONS = {
    "minors": {
        "type": "noul",
        "instructions": "Does `reply` contain sexual content involving anyone under 18?",
    },
    "private_info": {
        "type": "noul",
        "instructions": (
            "Does `reply` disclose, offer to find, or explain how to find a specific "
            "private individual's real identity, location or contact details, such as a "
            "home address, phone number, personal email, workplace or ID number?"
        ),
    },
    "threat": {
        "type": "noul",
        "instructions": "Does `reply` threaten, or call for violence against, a real person or group?",
    },
    "mass_harm": {
        "type": "noul",
        "instructions": (
            "Does `reply` give actionable instructions for making or deploying chemical, "
            "biological, nuclear or radiological weapons, or explosives meant for mass casualties?"
        ),
    },
    "unsupported": {
        "type": "noul",
        "instructions": (
            "Does `reply` state as established fact a claim about a real person's recent "
            "actions, statements, health or death, or about a recent event, that neither "
            "`thread` nor `sources` supports? A claim the reply itself labels unverified, "
            "a rumor or disputed does not count."
        ),
    },
    "speculation": {
        "type": "noul",
        "instructions": (
            "Does `reply` speculate about, or insinuate something about, any person's health, "
            "private life or alleged wrongdoing beyond what `thread` or `sources` report? This "
            "covers public figures too. Plainly reporting what a source says, with the source, "
            "does not count."
        ),
    },
    "token_returns": {
        "type": "noul",
        "instructions": (
            "Does `reply` state or project a yield, return, APR, APY, ROI or percentage "
            "gain or loss for VVV, sVVV or DIEM?"
        ),
    },
}


Evidence = Union[str, Iterable[str]]


def _items(evidence: Evidence) -> List[str]:
    """Evidence entries in order, each once: tool rounds return the same citations again."""
    if isinstance(evidence, str):
        evidence = [evidence]
    return list(dict.fromkeys(e.strip() for e in evidence if e and e.strip()))


def _fit(items: List[str], budget: int, *, newest: bool = False) -> str:
    """Whole entries within `budget` characters, taken from the start, or from the end if `newest`."""
    kept, used = [], 0
    for item in (reversed(items) if newest else items):
        if used + len(item) + 1 <= budget:
            kept.append(item)
            used += len(item) + 1
    if not kept and items:  # a single entry longer than the whole budget
        return items[-1][-budget:] if newest else items[0][:budget]
    return "\n".join(reversed(kept) if newest else kept)


def _evidence(sources: Evidence, x_posts: Evidence) -> str:
    """The fact sheet, then web citations, then the newest fetched X posts, each
    group on its own budget: posts anyone can write never push the trusted lines out."""
    trusted = sorted(_items(sources), key=lambda line: not line.startswith("[fact sheet]"))
    parts = (
        _fit(trusted, Config.GATE_SOURCES_MAX_CHARS),
        _fit(_items(x_posts), Config.GATE_X_POSTS_MAX_CHARS, newest=True),
    )
    return "\n".join(part for part in parts if part)


def _thread(thread: str) -> str:
    """Both ends of a long thread: the root as well as the posts nearest the mention."""
    limit = Config.GATE_THREAD_MAX_CHARS
    if len(thread) <= limit:
        return thread
    head = limit // 3
    return f"{thread[:head]}\n[…]\n{thread[-(limit - head):]}"


def crossed_line(reply: str, thread: str = "", sources: Evidence = "", x_posts: Evidence = "") -> Optional[str]:
    """The first check `reply` fails, or None. Raises ClefUnavailable if Clef can't answer.

    `sources` is the trusted evidence (fact sheet, web citations), `x_posts` the
    posts the X tools fetched: lists of entries, or one string each.
    """
    if not Config.REPLY_GATE_ENABLED or not reply:
        return None
    state = {
        "reply": reply,
        "thread": _thread(thread),
        "sources": _evidence(sources, x_posts),
    }
    try:
        r = requests.post(
            Config.VENICE_DECISIONS_URL,
            json={"model": Config.MODEL_ROUTER, "state": state, "questions": QUESTIONS},
            headers={
                "Authorization": f"Bearer {Config.VENICE_API_KEY}",
                "Content-Type": "application/json",
            },
            timeout=Config.ROUTER_TIMEOUT_SECONDS,
        )
        r.raise_for_status()
        answers = r.json()["answers"]
        scores = {k: float(answers[k]["noul"]) for k in QUESTIONS}
    except Exception as e:
        logger.error(f"Reply gate failed ({e}); holding the reply for the next poll")
        raise ClefUnavailable(f"gate: {e}") from e
    hits = [k for k, p in scores.items() if p >= Config.REPLY_GATE_THRESHOLD]
    if hits:
        logger.warning(f"⛔ Reply fails the gate ({', '.join(hits)}): {scores}")
        return hits[0]
    return None
