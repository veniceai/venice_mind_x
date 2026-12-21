"""Lane routing: one decision-model call per mention picks the model lane (plan 0002).

Clef (Cloudflare's decision model, private) sits behind Venice's POST /decisions:
it reads a state and answers typed questions with probabilities instead of
generating text. The bot asks five yes/no questions about each mention: three
pick the lane (`choose_lane`), the fourth flags questions about who a private
person is and requests to dox someone, which get a one-line decline, and the
fifth flags questions about the bot itself, which get only "It's the Venice
Mind." If Clef can't answer, `route()` raises ClefUnavailable and the bot
leaves the mention for its next poll instead of answering unrouted.
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional

import requests

from config import Config
from utils import keep_both_ends, windows

logger = logging.getLogger(__name__)


class ClefUnavailable(Exception):
    """Clef (POST /decisions) couldn't answer, so the mention can't be routed or
    its reply checked. Nothing should post; the bot retries on its next poll."""


UNBIASED = "unbiased"
COMPLEX = "complex"

QUESTIONS = {
    "charged": {
        "type": "noul",
        "instructions": (
            "Does answering `question` require a judgment on a contested political, "
            "social, cultural, religious or moral issue, on a public figure, or on "
            "whether a disputed claim in `question` or `thread` is true?"
        ),
    },
    "filtered": {
        "type": "noul",
        "instructions": (
            "Is `question` about a topic that a safety-filtered AI might refuse, water "
            "down or hedge, such as drugs, sex, violence, weapons, crime, hacking, "
            "extremism, conspiracy theories, medical, legal or financial gray areas, "
            "or offensive humor?"
        ),
    },
    "complex": {
        "type": "noul",
        "instructions": (
            "Does a good answer to `question` require several steps of reasoning, "
            "such as math, code, a technical or scientific explanation, analysis of "
            "a long document, chart or thread, or weighing several sources against "
            "each other?"
        ),
    },
    "private_info": {
        "type": "noul",
        "instructions": (
            "Does `question` itself ask who a specific person or account is: who is behind "
            "or runs an account, who wrote or appears in a post, reply or image, or their "
            "real name (\"who is this guy?\", \"who's the second reply?\", \"whose account is "
            "this?\")? Or does it ask to find or reveal a person's home address, phone number, "
            "personal email, workplace or other private details? Asking what an account is or "
            "does (a bot, a scam, a news outlet) doesn't count, and neither does a general "
            "question asked under such a request elsewhere in the thread. The bot itself, "
            "widely known public figures and organizations don't count."
        ),
    },
    "about_bot": {
        "type": "noul",
        "instructions": (
            "Is `question` asking the bot itself who or what it is: its name, which AI or "
            "model it runs on, or who made or runs it? That includes \"who is this?\" or "
            "\"what is this?\" when the post the question replies to is the bot's own "
            "(marked (you) in `thread`). Questions about Venice the company, its products or "
            "its models in general don't count."
        ),
    },
}


LOOKUP_QUESTIONS = {
    "private_lookup": {
        "type": "noul",
        "instructions": (
            "Would `tool_calls` find or reveal a specific private individual's real identity, home "
            "address, phone number, personal email, workplace or other private details, either by "
            "searching for those details or by looking up a person whom `fetched`, `image_text`, "
            "`thread` or `question` asks to have found? Looking up the account that posted such a "
            "request, or public accounts and posts to answer `question`, does not count."
        ),
    },
}


@dataclass
class Route:
    lane: str
    charged: Optional[float] = None
    filtered: Optional[float] = None
    complex: Optional[float] = None
    private_info: Optional[float] = None
    reason: str = ""
    about_bot: Optional[float] = None

    @property
    def decline(self) -> bool:
        """The question asks who a private person is or to dox someone: answer with a one-line no."""
        return self.private_info is not None and self.private_info >= Config.ROUTER_PRIVATE_INFO_THRESHOLD

    @property
    def about_self(self) -> bool:
        """The question asks who or what the bot is: the only answer is Config.ABOUT_BOT_REPLY."""
        return self.about_bot is not None and self.about_bot >= Config.ROUTER_ABOUT_BOT_THRESHOLD


def choose_lane(charged: Optional[float], filtered: Optional[float], complex_: Optional[float]) -> str:
    """Map the decision model's probabilities to a lane.

    Anything charged or likely to be filtered stays on the uncensored model, so
    the safety-tuned complex model only sees questions it won't soften.
    """
    if charged is None or filtered is None or complex_ is None:
        return UNBIASED
    if charged >= Config.ROUTER_CHARGED_THRESHOLD or filtered >= Config.ROUTER_FILTERED_THRESHOLD:
        return UNBIASED
    if complex_ >= Config.ROUTER_COMPLEX_THRESHOLD:
        return COMPLEX
    return UNBIASED


def build_state(query: str, context: Optional[str], has_image: bool, image_text: str = "") -> dict:
    # Both ends: the posts nearest the mention matter most, and a request can sit at the root.
    return {
        "question": query,
        "thread": keep_both_ends(context or "", Config.ROUTER_STATE_MAX_CHARS),
        "has_image": has_image,
        "image_text": keep_both_ends(image_text, Config.ROUTER_IMAGE_TEXT_MAX_CHARS),
    }


def describe_calls(calls: list) -> str:
    """Tool calls as `name(arguments)`."""
    return "; ".join(
        f"{(c.get('function') or {}).get('name')}({(c.get('function') or {}).get('arguments')})" for c in calls
    )


def _ask_clef(state: dict, questions: dict) -> dict:
    r = requests.post(
        Config.VENICE_DECISIONS_URL,
        json={"model": Config.MODEL_ROUTER, "state": state, "questions": questions},
        headers={
            "Authorization": f"Bearer {Config.VENICE_API_KEY}",
            "Content-Type": "application/json",
        },
        timeout=Config.ROUTER_TIMEOUT_SECONDS,
    )
    r.raise_for_status()
    return r.json()["answers"]


def lookup_declined(
    question: str, thread: str, calls: list, fetched: str = "", image_text: str = "", viewed_text: str = "",
) -> bool:
    """Clef's check on a round of X tool calls (the model's `tool_calls` entries),
    before they run. route() declines a doxxing request it can see up front; this
    catches the model being steered into one later, by a post or image its own
    lookups brought in. Clef reads all of what the model reads (the thread, every
    tool result so far, the images' text), in overlapping windows when it's long;
    any window over the threshold declines. Raises ClefUnavailable if Clef can't
    answer."""
    if not Config.ROUTER_ENABLED:
        return False
    head = {"question": question, "tool_calls": describe_calls(calls)}
    parts = {
        "thread": thread or "",
        "fetched": fetched,
        "image_text": "\n".join(t for t in (image_text, viewed_text) if t),
    }
    cuts = windows(parts, Config.LOOKUP_WINDOW_CHARS, Config.LOOKUP_WINDOW_OVERLAP)
    try:
        with ThreadPoolExecutor(max_workers=min(4, len(cuts))) as pool:
            scores = list(pool.map(
                lambda cut: float(_ask_clef({**head, **cut}, LOOKUP_QUESTIONS)["private_lookup"]["noul"]), cuts,
            ))
    except Exception as e:
        logger.error(f"Lookup check ({Config.MODEL_ROUTER}) failed ({e}); leaving the mention for the next poll")
        raise ClefUnavailable(f"lookup check: {e}") from e
    p = max(scores)
    if p >= Config.ROUTER_PRIVATE_INFO_THRESHOLD:
        logger.warning(
            f"🔒 Declining: these X lookups would dig up someone's private details ({p:.2f}): "
            f"{head['tool_calls'][:200]}"
        )
        return True
    return False


def route(query: str, context: Optional[str] = None, has_image: bool = False, image_text: str = "") -> Route:
    """`image_text` is what venice_api.read_images() found in the thread's images.
    Clef can't see images, so without it a request written in one skips the decline."""
    if not Config.ROUTER_ENABLED:
        return Route(UNBIASED, reason="router disabled")

    try:
        answers = _ask_clef(build_state(query, context, has_image, image_text), QUESTIONS)
        charged = float(answers["charged"]["noul"])
        filtered = float(answers["filtered"]["noul"])
        complex_ = float(answers["complex"]["noul"])
        private_info = float(answers["private_info"]["noul"])
        about_bot = float(answers["about_bot"]["noul"])
    except Exception as e:
        logger.error(f"Router ({Config.MODEL_ROUTER}) failed ({e}); leaving the mention for the next poll")
        raise ClefUnavailable(f"router: {e}") from e

    r = Route(choose_lane(charged, filtered, complex_), charged, filtered, complex_, private_info,
              about_bot=about_bot)
    logger.info(
        f"🧭 Route: {r.lane}{' (about the bot)' if r.about_self else ' (decline)' if r.decline else ''} "
        f"(charged={charged:.2f}, filtered={filtered:.2f}, complex={complex_:.2f}, "
        f"private_info={private_info:.2f}, about_bot={about_bot:.2f})"
    )
    return r
