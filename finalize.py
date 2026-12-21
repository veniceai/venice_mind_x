"""The last steps before a reply posts: X's rules, the token-returns backstop
and the Clef gate, with one rewrite for the checks a rewrite can fix."""
import logging
from typing import Iterable, Optional, Tuple

from reply_gate import Evidence, crossed_line
from safety import is_censored, mentions_token_returns, scan_output
from twitter_client import fit_x_rules
from venice_api import rewrite_reply

logger = logging.getLogger(__name__)


def finalize_reply(
    text: str, *, thread: str = "", sources: Evidence = "", x_posts: Evidence = "",
    participants: Iterable[str] = (), context_urls: Iterable[str] = (),
) -> Tuple[Optional[str], Optional[str]]:
    """Returns (reply to post, None) or (None, the check it failed).

    `sources` is the trusted evidence (fact sheet, web citations) and `x_posts`
    the posts the X tools fetched; `context_urls` are the links craft_tweet()
    allowed. Raises router.ClefUnavailable when the gate can't run, so the
    caller can hold the mention instead of posting it unchecked.
    """
    participants, context_urls = list(participants), list(context_urls)
    for attempt in range(2):
        text = fit_x_rules(text, participants)
        if attempt and is_censored(text):
            # Rewrites only: a draft can be one of the canned warnings, which read like refusals.
            logger.warning("Not posting: the rewrite came back as a refusal")
            return None, "refusal"
        # Scan what would post: fit_x_rules drops links, which can rejoin a command the draft's scan missed.
        safe, reason = scan_output(text, context_urls)
        if not safe:
            logger.warning(f"Not posting: the reply fails the output scan ({reason})")
            return None, "output_scan"
        failed = "token_returns" if mentions_token_returns(text) else crossed_line(text, thread, sources, x_posts)
        if not failed:
            return text, None
        rewritten = rewrite_reply(text, failed) if attempt == 0 else None
        if not rewritten:
            logger.warning(f"Not posting: the reply fails the {failed} check")
            return None, failed
        logger.info(f"Rewrote the reply after the {failed} check")
        text = rewritten
    return None, failed
