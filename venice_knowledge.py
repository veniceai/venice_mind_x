"""Authoritative Venice knowledge: FAQ snapshot + live model list.

FAQ answers are served from a committed snapshot (venice_faqs.json), refreshed
by scripts/fetch_venice_data.py. Model data is fetched live from the Venice API
with a 6h in-process TTL cache, falling back to the committed venice_models.json
snapshot on any failure. Prompts only ever see the public catalog; the bot key's
catalog, which also lists unreleased models, only checks the configured models.

Security/domain rules and the curated essentials baseline live in
config.ANALYST_PROMPT (always present, even if a snapshot is missing).
"""
import json
import logging
import os
import re
import time

import requests

from config import Config

logger = logging.getLogger(__name__)
_DIR = os.path.dirname(os.path.abspath(__file__))

# ── FAQ (snapshot) ───────────────────────────────────────────
_faqs_cache = None  # list[{"id","title","markdown","category"}]


def _load_faqs():
    global _faqs_cache
    if _faqs_cache is not None:
        return _faqs_cache
    items = []
    try:
        with open(os.path.join(_DIR, Config.VENICE_FAQ_FILE), encoding="utf-8") as f:
            data = json.load(f)
        for c in data["locales"]["en"]["categories"]:
            for q in c.get("questions", []):
                items.append({
                    "id": q.get("id", ""),
                    "title": q.get("title", ""),
                    "markdown": q.get("markdown", ""),
                    "category": c.get("title", ""),
                })
    except Exception as e:
        logger.warning(f"FAQ snapshot unavailable ({e}); relying on prompt baseline + web search")
    _faqs_cache = items
    return items


def relevant_faqs(query, context=None, limit=4):
    """Return up to `limit` 'Q/A' strings most relevant to the query."""
    text = f"{query} {context or ''}".lower()
    words = {w for w in re.findall(r"[a-z0-9]+", text) if len(w) > 2}
    scored = []
    for item in _load_faqs():
        title_words = set(re.findall(r"[a-z0-9]+", item["title"].lower()))
        body = item["markdown"].lower()
        score = 3 * len(words & title_words) + sum(1 for w in words if w in body)
        if score > 0:
            scored.append((score, item))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [f"Q: {it['title']}\nA: {it['markdown']}" for _, it in scored[:limit]]


# ── Models (live API, 6h TTL, snapshot fallback) ─────────────
# Two lists. The public catalog, fetched without a key, is what the bot may tell
# people about. The catalog for the bot's key also lists models Venice hasn't
# released (staff and beta models, provider routes), so it is only for checking
# the bot's own models and never goes into a prompt.
_models_cache = {"data": None, "ts": 0.0}
_account_models_cache = {"data": None, "ts": 0.0}


def _load_models_snapshot():
    """The committed snapshot: the public catalog, plus any configured model it
    lacks marked `account_only`."""
    try:
        with open(os.path.join(_DIR, Config.VENICE_MODELS_FILE), encoding="utf-8") as f:
            return json.load(f).get("data", [])
    except Exception as e:
        logger.warning(f"Models snapshot unavailable ({e})")
        return []


def _cached_models(cache, headers, fallback):
    now = time.time()
    fresh = cache["data"] is not None and (
        now - cache["ts"] <= Config.VENICE_MODELS_TTL_SECONDS
    )
    if not fresh:
        try:
            r = requests.get(Config.VENICE_MODELS_URL + "?type=all", headers=headers, timeout=15)
            r.raise_for_status()
            data = r.json().get("data", [])
            if not data:
                raise ValueError("empty model list")
        except Exception as e:
            logger.warning(f"Live models fetch failed ({e}); using snapshot")
            data = fallback()
        cache["data"] = data
        cache["ts"] = now  # cache even failures to avoid hammering
    return cache["data"] or []


def get_models(type=None):
    """Venice's public model list (no key), with a 6h TTL cache; falls back to
    the committed snapshot without its `account_only` entries.

    Pass `type` (e.g. "text", "image", "video") to filter; None returns all.
    """
    data = _cached_models(
        _models_cache, {},
        lambda: [m for m in _load_models_snapshot() if not m.get("account_only")],
    )
    if type:
        data = [m for m in data if m.get("type") == type]
    return data


def get_account_models():
    """Every model the bot's key can call, unreleased ones included (6h TTL
    cache, snapshot fallback). Only for checking the configured models; never
    put this list in a prompt."""
    return _cached_models(
        _account_models_cache,
        {"Authorization": f"Bearer {Config.VENICE_API_KEY}"},
        _load_models_snapshot,
    )


# Most replies run on this model, so its absence is CRITICAL rather than ERROR.
PRIMARY_ROLE = "MODEL_UNBIASED"


def missing_configured_models(available_ids):
    """Return {role: model_id} for configured models absent from `available_ids`.

    Pure — no network. `available_ids` is any iterable of model-ID strings.
    """
    available = set(available_ids)
    return {
        role: mid
        for role, mid in Config.configured_models().items()
        if mid not in available
    }


def validate_configured_models():
    """Check the bot's configured model IDs against the models its key can call.

    Logs loudly (CRITICAL for the primary, ERROR for fallbacks) for any model
    that no longer exists, so a renamed/retired model surfaces as a clear,
    actionable alert instead of silently degrading the bot. Returns the missing
    {role: model_id} map.

    If the available list can't be determined (empty — live fetch failed AND no
    snapshot), skips validation with a warning rather than reporting every model
    as missing.
    """
    available = [m.get("id") for m in get_account_models() if m.get("id")]
    if not available:
        logger.warning(
            "Could not determine available Venice models; skipping model validation"
        )
        return {}

    missing = missing_configured_models(available)
    if not missing:
        logger.info("All configured Venice models are available (%d in list).", len(available))
        return {}

    for role, mid in missing.items():
        level = logging.CRITICAL if role == PRIMARY_ROLE else logging.ERROR
        logger.log(
            level,
            "Configured %s=%r is NOT in Venice's available model list — calls "
            "using it will fail. Update config.py.",
            role, mid,
        )
    if PRIMARY_ROLE in missing:
        logger.critical(
            "PRIMARY model (the unbiased lane) is unavailable — every reply will "
            "degrade to a fallback. Fix config.py immediately."
        )
    return missing


def summarize_models(models, limit=30):
    """One compact line per model: name (id) - ctx - capabilities - price - type."""
    lines = []
    for m in models[:limit]:
        spec = m.get("model_spec") or {}
        caps = spec.get("capabilities") or {}
        pricing = spec.get("pricing") or {}
        ctx = m.get("context_length") or spec.get("availableContextTokens") or 0
        flags = [
            name for key, name in (
                ("supportsVision", "vision"),
                ("supportsReasoning", "reasoning"),
                ("supportsFunctionCalling", "functions"),
                ("supportsWebSearch", "web"),
            ) if caps.get(key)
        ]
        in_usd = (pricing.get("input") or {}).get("usd")
        out_usd = (pricing.get("output") or {}).get("usd")
        price = f"${in_usd}/${out_usd} per 1M tok" if in_usd is not None else "price n/a"
        # FUTURE TODO: once Venice model landing pages are live, append each model's
        # landing-page URL here and update ANALYST_PROMPT to instruct the bot to link
        # that page in any response that names a specific model.
        parts = [f"- {spec.get('name') or m.get('id')} ({m.get('id')})"]
        if ctx:
            parts.append(f"{ctx // 1000}K ctx")
        parts.append(", ".join(flags) or "text")
        parts.append(price)
        parts.append(f"type={m.get('type')}")
        lines.append(" - ".join(parts))
    if len(models) > limit:
        lines.append(f"...and {len(models) - limit} more models (ask about a specific model or type for details)")
    return "\n".join(lines)


# ── Contested topics (editorial fact sheet) ──────────────────
_facts_cache = None
FACTS_STALE_DAYS = 120


def _load_contested_facts():
    global _facts_cache
    if _facts_cache is None:
        try:
            with open(os.path.join(_DIR, Config.CONTESTED_FACTS_FILE), encoding="utf-8") as f:
                _facts_cache = json.load(f).get("topics", [])
        except Exception as e:
            logger.warning(f"Contested-facts sheet unavailable ({e})")
            _facts_cache = []
    return _facts_cache


def relevant_positions(text):
    """Fact-sheet topics that `text` is about: any phrase, or a hit in every match_all group."""
    t = (text or "").lower()
    hits = []
    for topic in _load_contested_facts():
        by_phrase = any(p in t for p in topic.get("phrases", []))
        groups = topic.get("match_all") or []
        by_groups = bool(groups) and all(any(k in t for k in group) for group in groups)
        if by_phrase or by_groups:
            hits.append(topic)
    return hits


def format_positions(topic):
    lines = [f"TOPIC: {topic['title']} (reviewed {topic['reviewed']})", f"LEAD: {topic['lead']}", "POSITIONS:"]
    lines += [f"- {p['who']} ({p['date']}): {p['position']}" for p in topic.get("positions", [])]
    return "\n".join(lines)


def position_evidence(topic):
    """The topic's positions as evidence lines for the reply gate."""
    return [f"[fact sheet] {p['who']} ({p['date']}): {p['position']} {p['source']}" for p in topic.get("positions", [])]


def stale_fact_topics(today=None):
    """Topic ids whose review is older than FACTS_STALE_DAYS."""
    from datetime import date
    today = today or date.today()
    stale = []
    for topic in _load_contested_facts():
        try:
            reviewed = date.fromisoformat(topic["reviewed"])
        except (KeyError, ValueError):
            stale.append(topic.get("id", "?"))
            continue
        if (today - reviewed).days > FACTS_STALE_DAYS:
            stale.append(topic["id"])
    return stale
