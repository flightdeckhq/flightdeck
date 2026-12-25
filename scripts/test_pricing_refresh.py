"""Tests for scripts/pricing_refresh.py.

python3 -m unittest scripts/test_pricing_refresh.py
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pricing_refresh

SAMPLE = {
    "sample_spec": {"litellm_provider": "doc", "mode": "chat"},
    "claude-sonnet-4-5": {
        "litellm_provider": "anthropic",
        "mode": "chat",
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost_above_1hr": 6e-06,
        "input_cost_per_token_above_200k_tokens": 6e-06,
        "max_tokens": 64000,
        "supports_vision": True,
        "provider_specific_entry": {"us": 1.1, "fast": 2},
    },
    "vertex_ai/claude-sonnet-4-5@20250929": {
        "litellm_provider": "vertex_ai-anthropic_models",
        "mode": "chat",
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
    },
    "dall-e-3": {"litellm_provider": "openai", "mode": "image_generation", "input_cost_per_token": 0},
    "together_ai/llama": {
        "litellm_provider": "together_ai",
        "mode": "chat",
        "input_cost_per_token": 1e-07,
    },
    "no-rate": {"litellm_provider": "openai", "mode": "chat"},
}


class PruneTest(unittest.TestCase):
    def test_keeps_supported_providers_and_modes_only(self) -> None:
        pruned = pricing_refresh.prune(SAMPLE)
        self.assertEqual(
            sorted(pruned), ["claude-sonnet-4-5", "vertex_ai/claude-sonnet-4-5@20250929"]
        )

    def test_keeps_only_the_fields_the_cost_model_reads(self) -> None:
        entry = pricing_refresh.prune(SAMPLE)["claude-sonnet-4-5"]
        self.assertNotIn("max_tokens", entry)
        self.assertNotIn("supports_vision", entry)
        self.assertEqual(entry["input_cost_per_token_above_200k_tokens"], 6e-06)
        self.assertEqual(entry["cache_creation_input_token_cost_above_1hr"], 6e-06)
        self.assertEqual(entry["provider_specific_entry"], {"fast": 2})

    def test_main_writes_the_catalogue_and_refuses_an_empty_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.json"
            output = Path(tmp) / "catalogue.json"
            source.write_text(json.dumps(SAMPLE))
            args = ["--source", str(source), "--output", str(output)]
            self.assertEqual(pricing_refresh.main(args), 1, "two models are below the minimum")
            self.assertFalse(output.exists())
            self.assertEqual(pricing_refresh.main([*args, "--min-models", "2"]), 0)
            document = json.loads(output.read_text())
            self.assertEqual(len(document["models"]), 2)
            self.assertIn("refreshed", document)

            source.write_text(json.dumps({"dall-e-3": SAMPLE["dall-e-3"]}))
            self.assertEqual(pricing_refresh.main([*args, "--min-models", "1"]), 1)
            self.assertEqual(len(json.loads(output.read_text())["models"]), 2, "kept the old file")

    def test_a_model_litellm_drops_is_kept_as_retired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.json"
            output = Path(tmp) / "catalogue.json"
            args = ["--source", str(source), "--output", str(output), "--min-models", "1"]
            today = datetime.date.today().isoformat()

            def entry(rate: float, **extra: str) -> dict[str, object]:
                return {
                    "litellm_provider": "openai",
                    "mode": "chat",
                    "input_cost_per_token": rate,
                    "output_cost_per_token": rate,
                    **extra,
                }

            def refresh(catalogue: dict[str, object]) -> dict[str, dict[str, object]]:
                source.write_text(json.dumps(catalogue))
                self.assertEqual(pricing_refresh.main(args), 0)
                return json.loads(output.read_text())["models"]

            current = {"current": entry(1e-06)}
            refresh(
                {
                    **current,
                    "undated": entry(2e-06),
                    "past": entry(3e-06, deprecation_date="2025-06-06"),
                    "future": entry(4e-06, deprecation_date="2999-01-01"),
                }
            )
            dropped = refresh(current)
            self.assertEqual(sorted(dropped), ["current", "future", "past", "undated"])
            self.assertNotIn("retired", dropped["current"])
            self.assertEqual(
                dropped["undated"], entry(2e-06, deprecation_date=today) | {"retired": True}
            )
            self.assertEqual(dropped["past"]["deprecation_date"], "2025-06-06")
            self.assertEqual(dropped["future"]["deprecation_date"], today)
            self.assertEqual(refresh(current), dropped, "a second refresh changes nothing")

            relisted = refresh({**current, "undated": entry(5e-06)})
            self.assertEqual(relisted["undated"], entry(5e-06), "litellm's entry replaces it")

    def test_a_fast_multiplier_litellm_drops_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.json"
            output = Path(tmp) / "catalogue.json"
            args = ["--source", str(source), "--output", str(output), "--min-models", "1"]

            def refresh(rate: float, **extra: object) -> tuple[dict[str, object], str]:
                entry = {
                    "litellm_provider": "anthropic",
                    "mode": "chat",
                    "input_cost_per_token": rate,
                    **extra,
                }
                plain = {**SAMPLE["vertex_ai/claude-sonnet-4-5@20250929"]}
                source.write_text(json.dumps({"fast-model": entry, "plain-model": plain}))
                printed = io.StringIO()
                with contextlib.redirect_stdout(printed):
                    self.assertEqual(pricing_refresh.main(args), 0)
                models = json.loads(output.read_text())["models"]
                self.assertNotIn("provider_specific_entry", models["plain-model"])
                return models["fast-model"], printed.getvalue()

            _, printed = refresh(
                5e-06, input_cost_per_token_priority=1e-05, provider_specific_entry={"fast": 2}
            )
            self.assertNotIn("fast-model", printed)

            kept, printed = refresh(4e-06, provider_specific_entry={"us": 1.1})
            self.assertEqual(kept["provider_specific_entry"], {"fast": 2})
            self.assertEqual(kept["input_cost_per_token"], 4e-06, "the other rates are litellm's")
            self.assertNotIn("input_cost_per_token_priority", kept)
            self.assertNotIn("retired", kept)
            self.assertIn("fast-model", printed)
            self.assertEqual(refresh(4e-06)[0], kept, "a later refresh keeps it too")

            relisted, printed = refresh(4e-06, provider_specific_entry={"fast": 3})
            self.assertEqual(relisted["provider_specific_entry"], {"fast": 3})
            self.assertNotIn("fast-model", printed)


if __name__ == "__main__":
    unittest.main()
