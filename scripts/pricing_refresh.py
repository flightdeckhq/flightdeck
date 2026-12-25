#!/usr/bin/env python3
"""Regenerate the pricing catalogue the API embeds.

Flightdeck prices LLM calls from a pruned copy of litellm's
``model_prices_and_context_window.json`` (ARCHITECTURE.md, Cost
estimation > Pricing table). This script downloads the current file
(or reads a local copy), keeps the models and fields the cost model
uses, and writes ``api/internal/store/pricing_catalogue.json``:

    python3 scripts/pricing_refresh.py               # download from litellm main
    python3 scripts/pricing_refresh.py --source path/to/file.json

``make pricing-refresh`` runs it. The result ships as an ordinary pull
request; the API itself never fetches prices.

Kept: chat, responses and embedding models served by the providers the
cost model knows (Anthropic, OpenAI, Google, xAI, Mistral, DeepSeek,
Meta) on their own APIs, Amazon Bedrock, Google Vertex AI, Azure OpenAI
and Microsoft Foundry. Every other provider, mode and field is dropped,
which also keeps the embedded file small.

A model litellm no longer lists is carried over from the catalogue being
replaced, marked retired: cost is computed when it is read, so dropping
the entry would leave the calls stored on that model without a price.
For the same reason a model keeps its fast-mode multiplier when litellm
stops listing one. Every other field follows litellm.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "api" / "internal" / "store" / "pricing_catalogue.json"
SOURCE_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
# A download of a few megabytes; generous enough for a slow link, short
# enough that a hung connection fails the refresh instead of stalling it.
DOWNLOAD_TIMEOUT_S = 60

# A full litellm file prunes to well over a thousand models; far fewer
# means a partial or changed upstream file, which must not replace the
# vendored catalogue unnoticed.
MIN_MODELS = 500

MODES = {"chat", "responses", "embedding"}

# litellm provider names kept, as exact names or prefixes (the Vertex AI
# entries are split across vertex_ai-* families).
PROVIDERS = {
    "anthropic",
    "openai",
    "azure",
    "azure_ai",
    "bedrock",
    "bedrock_converse",
    "gemini",
    "xai",
    "mistral",
    "deepseek",
    "meta_llama",
}
PROVIDER_PREFIXES = ("vertex_ai",)

# Fields the API reads: base rates, cache rates, the one-hour cache write,
# reasoning, priority, context tiers, the per-model fast-mode multiplier
# and the deprecation date.
FIELDS = {
    "litellm_provider",
    "mode",
    "deprecation_date",
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
    "cache_creation_input_token_cost_above_1hr",
    "output_cost_per_reasoning_token",
    "input_cost_per_token_priority",
    "provider_specific_entry",
}
TIER_FIELD = re.compile(
    r"^(input_cost_per_token|output_cost_per_token|cache_read_input_token_cost"
    r"|cache_creation_input_token_cost|cache_creation_input_token_cost_above_1hr)"
    r"_above_\d+k_tokens$"
)


def kept_provider(provider: Any) -> bool:
    if not isinstance(provider, str):
        return False
    return provider in PROVIDERS or provider.startswith(PROVIDER_PREFIXES)


def prune(catalogue: dict[str, Any]) -> dict[str, Any]:
    """The catalogue entries and fields the cost model uses."""
    out: dict[str, Any] = {}
    for model_id, entry in catalogue.items():
        if not isinstance(entry, dict):
            continue  # litellm's "sample_spec" documentation entry
        if entry.get("mode") not in MODES or not kept_provider(entry.get("litellm_provider")):
            continue
        if not isinstance(entry.get("input_cost_per_token"), int | float):
            continue
        kept = {k: v for k, v in entry.items() if k in FIELDS or TIER_FIELD.match(k)}
        specific = kept.get("provider_specific_entry")
        if isinstance(specific, dict):
            fast = specific.get("fast")
            if isinstance(fast, int | float):
                kept["provider_specific_entry"] = {"fast": fast}
            else:
                kept.pop("provider_specific_entry")
        else:
            kept.pop("provider_specific_entry", None)
        out[model_id] = kept
    return dict(sorted(out.items()))


def retire_dropped(
    models: dict[str, Any], previous: dict[str, Any], today: str
) -> tuple[dict[str, Any], list[str]]:
    """``models`` plus the entries only ``previous`` has, marked retired,
    and the ids retired by this refresh.

    A retired entry's deprecation date is never in the future, because a
    token policy may degrade to a model until that date.
    """
    out = dict(models)
    newly_retired = []
    for model_id, entry in previous.items():
        if model_id in models:
            continue
        kept = {**entry, "retired": True}
        kept["deprecation_date"] = min(entry.get("deprecation_date") or today, today)
        out[model_id] = dict(sorted(kept.items()))
        if not entry.get("retired"):
            newly_retired.append(model_id)
    return dict(sorted(out.items())), sorted(newly_retired)


def keep_fast_multipliers(
    models: dict[str, Any], previous: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """``models`` with the fast-mode multiplier of ``previous`` where the
    refreshed entry has none, and the ids that kept theirs.

    A multiplier disappears when the provider withdraws fast mode for a
    model; the calls stored from before were billed at the premium.
    """
    out = dict(models)
    kept = []
    for model_id, entry in models.items():
        # prune leaves this field only when it holds a fast multiplier.
        fast = previous.get(model_id, {}).get("provider_specific_entry")
        if fast and "provider_specific_entry" not in entry:
            out[model_id] = {**entry, "provider_specific_entry": fast}
            kept.append(model_id)
    return out, sorted(kept)


def load(source: str | None) -> dict[str, Any]:
    if source:
        return json.loads(Path(source).read_text(encoding="utf-8"))
    with urllib.request.urlopen(SOURCE_URL, timeout=DOWNLOAD_TIMEOUT_S) as resp:
        return json.loads(resp.read())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", help="read this local JSON file instead of downloading")
    parser.add_argument("--output", default=str(OUTPUT), help="where to write the catalogue")
    parser.add_argument(
        "--min-models",
        type=int,
        default=MIN_MODELS,
        help="refuse to write a catalogue with fewer models (default %(default)s)",
    )
    args = parser.parse_args(argv)

    models = prune(load(args.source))
    if len(models) < max(args.min_models, 1):
        print(
            f"pricing_refresh: only {len(models)} models kept (minimum {args.min_models}); "
            "refusing to replace the catalogue"
        )
        return 1
    today = datetime.date.today().isoformat()
    output = Path(args.output)
    previous: dict[str, Any] = {}
    if output.exists():
        previous = json.loads(output.read_text(encoding="utf-8"))["models"]
    models, kept_fast = keep_fast_multipliers(models, previous)
    models, newly_retired = retire_dropped(models, previous, today)
    document = {
        "source": args.source or SOURCE_URL,
        "refreshed": today,
        "models": models,
    }
    # Written beside the target and renamed into place, so a failed run
    # never leaves a truncated catalogue.
    partial = output.with_suffix(output.suffix + ".tmp")
    partial.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
    partial.replace(output)
    print(f"pricing_refresh: wrote {len(models)} models to {args.output}")
    if newly_retired:
        print(
            f"pricing_refresh: {len(newly_retired)} models litellm no longer lists were kept "
            "as retired:"
        )
        for model_id in newly_retired:
            print(f"  {model_id}")
    if kept_fast:
        print(
            f"pricing_refresh: {len(kept_fast)} models kept a fast-mode multiplier litellm "
            "no longer lists:"
        )
        for model_id in kept_fast:
            print(f"  {model_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
