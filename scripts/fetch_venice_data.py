#!/usr/bin/env python3
"""Refresh local snapshots of Venice's FAQ and model list.

Run manually or via cron:
    python scripts/fetch_venice_data.py

Writes venice_faqs.json and venice_models.json to the repo root. On failure
for a given source, logs to stderr and leaves the existing file untouched
(exits non-zero so cron can alert).

The models snapshot is the public catalog, fetched without a key, plus any
model config.py uses that the public catalog lacks (a beta model, say), taken
from the catalog for VENICE_API_KEY and marked `account_only`. The key's full
catalog also lists unreleased models, which must not reach this file.
"""
import json
import os
import sys

import requests

try:
    from dotenv import load_dotenv
except ImportError:  # dotenv is a project dep, but don't hard-fail the script without it
    load_dotenv = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if load_dotenv:
    load_dotenv(os.path.join(ROOT, ".env"))  # so VENICE_API_KEY is picked up when present
FAQ_URL = "https://venice.ai/api/faqs"
MODELS_URL = "https://api.venice.ai/api/v1/models?type=all"

# Only these model fields are consumed by the bot (venice_knowledge.summarize_models /
# get_models). We persist a slimmed snapshot to keep the committed file small and its
# diffs reviewable; the live API remains the primary source at runtime.
_CAP_KEYS = (
    "supportsVision", "supportsReasoning", "supportsReasoningEffort",
    "supportsFunctionCalling", "supportsWebSearch",
)


def _fetch_json(url, headers=None):
    r = requests.get(url, headers=headers or {}, timeout=30)
    r.raise_for_status()
    return r.json()


def _slim_model(m):
    """Keep only the fields the bot reads, preserving the live API's nested shape."""
    spec = m.get("model_spec") or {}
    caps = spec.get("capabilities") or {}
    pricing = spec.get("pricing") or {}
    slim = {
        "id": m.get("id"),
        "type": m.get("type"),
        "context_length": m.get("context_length"),
        "model_spec": {
            "name": spec.get("name"),
            "availableContextTokens": spec.get("availableContextTokens"),
            "capabilities": {k: caps.get(k) for k in _CAP_KEYS},
            "pricing": {
                "input": {"usd": (pricing.get("input") or {}).get("usd")},
                "output": {"usd": (pricing.get("output") or {}).get("usd")},
            },
        },
    }
    if m.get("account_only"):
        slim["account_only"] = True
    return slim


def _slim_models_payload(raw):
    """Slim every model and sort by id so future refreshes produce minimal diffs."""
    models = sorted(
        (_slim_model(m) for m in raw.get("data", [])),
        key=lambda m: m.get("id") or "",
    )
    return {"object": raw.get("object", "list"), "type": raw.get("type", "all"), "data": models}


def _configured_model_ids():
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    from config import Config
    return set(Config.configured_models().values())


def _add_configured(public, account, configured_ids):
    """Add the configured models the public catalog lacks, from the key's catalog,
    marked account_only. Returns (payload, ids added, ids found in neither)."""
    have = {m.get("id") for m in public.get("data", [])}
    missing = set(configured_ids) - have
    extra = [dict(m, account_only=True) for m in (account or {}).get("data", []) if m.get("id") in missing]
    added = {m["id"] for m in extra}
    return dict(public, data=list(public.get("data", [])) + extra), added, missing - added


def _valid_faqs(d):
    return (
        isinstance(d, dict)
        and isinstance(d.get("locales"), dict)
        and "en" in d["locales"]
    )


def _valid_models(d):
    return isinstance(d, dict) and isinstance(d.get("data"), list) and len(d["data"]) > 0


def _dump_models_str(payload):
    """Serialize the models snapshot with one model per line (compact per-model).

    Sorted by id upstream, this yields a small file whose diffs show exactly which
    models changed (one line each) instead of thousands of pretty-printed lines.
    """
    model_lines = ",\n".join(
        "    " + json.dumps(m, ensure_ascii=False, separators=(",", ":"))
        for m in payload.get("data", [])
    )
    return (
        "{\n"
        f'  "object": {json.dumps(payload.get("object", "list"))},\n'
        f'  "type": {json.dumps(payload.get("type", "all"))},\n'
        '  "data": [\n'
        f"{model_lines}\n"
        "  ]\n"
        "}\n"
    )


def _write_if_valid(filename, data, validate, serialize=None):
    if not validate(data):
        raise ValueError(f"validation failed for {filename}")
    text = serialize(data) if serialize else json.dumps(data, ensure_ascii=False, indent=2)
    path = os.path.join(ROOT, filename)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def main():
    api_key = os.getenv("VENICE_API_KEY")
    ok = True

    try:
        _write_if_valid("venice_faqs.json", _fetch_json(FAQ_URL), _valid_faqs)
        print("OK: venice_faqs.json updated")
    except Exception as e:
        print(f"ERROR: FAQ fetch failed ({e}); keeping existing file", file=sys.stderr)
        ok = False

    try:
        public = _fetch_json(MODELS_URL)
        configured = _configured_model_ids()
        account = None
        if configured - {m.get("id") for m in public.get("data", [])}:
            if not api_key:
                raise ValueError("a configured model isn't in the public catalog; set VENICE_API_KEY to add it")
            account = _fetch_json(MODELS_URL, {"Authorization": f"Bearer {api_key}"})
        payload, added, unknown = _add_configured(public, account, configured)
        if unknown:
            print(f"WARNING: configured models in neither catalog: {', '.join(sorted(unknown))}", file=sys.stderr)
        slim = _slim_models_payload(payload)
        _write_if_valid("venice_models.json", slim, _valid_models)
        note = f"; account-only: {', '.join(sorted(added))}" if added else ""
        print(f"OK: venice_models.json updated ({len(slim['data'])} models, slimmed{note})")
    except Exception as e:
        print(f"ERROR: models fetch failed ({e}); keeping existing file", file=sys.stderr)
        ok = False

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
