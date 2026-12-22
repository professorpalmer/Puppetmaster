"""Live model discovery: family parse, registry additions, router order.

No test reads the network or the real ``~/.puppetmaster``. Each source is a
fake fetcher, and each registry is a file in a temporary directory.
unittest only.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.live_catalog import (
    DISCOVERY_ENV,
    LiveCatalog,
    LiveModel,
    apply_discovery,
    load_catalog,
    parse_codex_models,
    plan_additions,
    reduce_models_dev,
    refresh_registry_file,
)
from puppetmaster.model_family import parse_family
from puppetmaster.model_registry import ModelSpec, load_registry, save_registry
from puppetmaster.pareto_recommend import filter_prior_generation

TODAY = date(2026, 12, 21)
NOW = 1_800_000_000.0


def _spec(**kwargs) -> ModelSpec:
    defaults = dict(
        capability_score=90,
        input_per_mtok_usd=1.0,
        output_per_mtok_usd=5.0,
        tags=["tools"],
        billing="plan",
    )
    defaults.update(kwargs)
    defaults.setdefault("adapter", defaults["id"].split("/", 1)[0])
    return ModelSpec(**defaults)


def _opus55(**kwargs) -> ModelSpec:
    values = dict(
        id="claude-code/opus-5-5",
        adapter_model_name="claude-opus-5-5",
        capability_score=100,
        input_per_mtok_usd=4.0,
        output_per_mtok_usd=20.0,
        payload_defaults={"extra_args": ["--effort", "medium"]},
        role_scorecards={"implement": {"score": 0.9}},
    )
    values.update(kwargs)
    return _spec(**values)


def _catalog(**vendors) -> LiveCatalog:
    catalog = LiveCatalog()
    for vendor, models in vendors.items():
        if vendor == "codex":
            catalog.codex = list(models)
            continue
        catalog.vendors[vendor] = {
            name: LiveModel(name=name, **fields) for name, fields in models.items()
        }
    return catalog


ANTHROPIC = {
    "claude-opus-5-5": dict(input_per_mtok_usd=4.0, output_per_mtok_usd=20.0,
                            context_window=1_000_000, release_date="2026-09-22"),
    "claude-opus-5-6": dict(input_per_mtok_usd=4.0, output_per_mtok_usd=20.0,
                            context_window=1_000_000, release_date="2026-12-21"),
    "claude-sonnet-5-6": dict(input_per_mtok_usd=2.0, output_per_mtok_usd=10.0,
                              context_window=1_000_000, release_date="2026-12-21"),
}


OPUS_ONLY = {name: fields for name, fields in ANTHROPIC.items() if "opus" in name}


class FamilyParseTests(unittest.TestCase):
    def test_vendor_shapes(self) -> None:
        cases = {
            "claude-opus-5-6": ("anthropic", "claude-opus", (5, 6)),
            "claude-opus-5": ("anthropic", "claude-opus", (5, 0)),
            "claude-fable-5-2": ("anthropic", "claude-fable", (5, 2)),
            "gpt-6.1-sol": ("openai", "gpt-sol", (6, 1)),
            "gpt-6-luna": ("openai", "gpt-luna", (6, 0)),
            "gpt-5.5": ("openai", "gpt", (5, 5)),
            "gemini-4-neon": ("google", "gemini-neon", (4, 0)),
            "gemini-3.8-flash": ("google", "gemini-flash", (3, 8)),
            "gemini-helium": ("google", "gemini-helium", ()),
        }
        for name, (vendor, family, version) in cases.items():
            parsed = parse_family(name)
            self.assertIsNotNone(parsed, name)
            self.assertEqual((parsed.vendor, parsed.family, parsed.version), (vendor, family, version), name)

    def test_a_two_word_tier_is_its_own_family(self) -> None:
        self.assertEqual(parse_family("gemini-3.5-flash-lite").family, "gemini-flash-lite")
        self.assertFalse(parse_family("gemini-3.5-flash-lite").simple_tier)

    def test_variants_and_snapshots_have_no_family(self) -> None:
        for name in (
            "claude-opus-5-5@default",
            "claude-haiku-4-5-20251001",
            "gemini-flash-latest",
            "gemini-3.5-live-translate-preview",
            "gpt-6.2-sol-healthcare",
            "deepseek-v4-flash",
            "",
        ):
            self.assertIsNone(parse_family(name), name)


class SourceParseTests(unittest.TestCase):
    def test_codex_list_keeps_only_picker_models(self) -> None:
        text = json.dumps({"models": [
            {"slug": "gpt-6.1-sol", "visibility": "list"},
            {"slug": "gpt-reserve", "visibility": "hide"},
            {"slug": "gpt-6-luna", "visibility": "list"},
        ]})
        self.assertEqual(parse_codex_models(text), ["gpt-6.1-sol", "gpt-6-luna"])

    def test_models_dev_keeps_tool_models_of_known_families(self) -> None:
        raw = {
            "anthropic": {"models": {
                "claude-opus-5-6": {"tool_call": True, "cost": {"input": 4, "output": 20},
                                    "limit": {"context": 1000000}, "release_date": "2026-12-21"},
                "claude-opus-5-6-20261221": {"tool_call": True, "cost": {"input": 4, "output": 20}},
                "claude-embed": {"tool_call": False},
            }},
            "mistral": {"models": {"mistral-large": {"tool_call": True}}},
        }
        reduced = reduce_models_dev(raw)
        self.assertEqual(list(reduced["anthropic"]), ["claude-opus-5-6"])
        self.assertEqual(reduced["anthropic"]["claude-opus-5-6"]["output"], 20.0)
        self.assertNotIn("mistral", reduced)


class PlanAdditionTests(unittest.TestCase):
    def test_successor_copies_the_predecessor_settings(self) -> None:
        additions = plan_additions([_opus55()], _catalog(anthropic=OPUS_ONLY), today=TODAY)
        self.assertEqual([item.spec.id for item in additions], ["claude-code/opus-5-6"])
        spec = additions[0].spec
        self.assertEqual(spec.adapter_model_name, "claude-opus-5-6")
        self.assertEqual(spec.capability_score, 100)
        self.assertEqual(spec.payload_defaults, {"extra_args": ["--effort", "medium"]})
        self.assertEqual(spec.role_scorecards, {"implement": {"score": 0.9}})
        self.assertEqual(spec.billing, "plan")
        self.assertEqual(spec.context_window, 1_000_000)
        self.assertIn("discovered", spec.tags)
        self.assertEqual(spec.score_provenance["from"], "claude-code/opus-5-5")

    def test_only_the_newest_version_of_a_family_comes_in(self) -> None:
        models = dict(OPUS_ONLY)
        models["claude-opus-5-7"] = dict(ANTHROPIC["claude-opus-5-6"])
        additions = plan_additions([_opus55()], _catalog(anthropic=models), today=TODAY)
        self.assertEqual([item.spec.adapter_model_name for item in additions], ["claude-opus-5-7"])

    def test_disabled_template_gives_a_disabled_successor(self) -> None:
        fable = _spec(
            id="claude-code/fable-5-1", adapter_model_name="claude-fable-5-1",
            capability_score=100, enabled=False, disabled_reason="owner switch",
            disabled_authority="user",
        )
        catalog = _catalog(anthropic={"claude-fable-5-2": dict(
            input_per_mtok_usd=8.0, output_per_mtok_usd=40.0, release_date="2026-11-09")})
        additions = plan_additions([fable], catalog, today=TODAY)
        self.assertEqual(len(additions), 1)
        self.assertFalse(additions[0].spec.is_routable)

    def test_a_present_or_older_version_adds_nothing(self) -> None:
        opus56 = _opus55(id="claude-code/opus-5-6", adapter_model_name="claude-opus-5-6")
        self.assertEqual(plan_additions([opus56], _catalog(anthropic=OPUS_ONLY), today=TODAY), [])

    def test_existing_rows_do_not_change(self) -> None:
        registry = [_opus55()]
        merged, report = apply_discovery(registry, _catalog(anthropic=ANTHROPIC), today=TODAY)
        self.assertEqual(merged[0], registry[0])
        self.assertEqual(report["added"][0]["rule"], "successor")

    def test_codex_lane_reads_the_codex_list_not_models_dev(self) -> None:
        terra = _spec(id="codex/gpt-5-6-terra", adapter_model_name="gpt-5.6-terra", capability_score=98)
        catalog = _catalog(
            openai={"gpt-6.2-terra": dict(output_per_mtok_usd=5.0, release_date="2026-12-01")},
            codex=["gpt-6.1-terra"],
        )
        additions = plan_additions([terra], catalog, today=TODAY)
        self.assertEqual([item.spec.id for item in additions], ["codex/gpt-6-1-terra"])

    def test_agentic_lane_uses_its_provider_vendor(self) -> None:
        gemini = _spec(
            id="agentic/gemini-3-7-flash", adapter="agentic", adapter_model_name="gemini-3.7-flash",
            payload_defaults={"provider": "gemini"}, billing="api",
        )
        catalog = _catalog(google={"gemini-3.8-flash": dict(
            output_per_mtok_usd=7.5, release_date="2026-09-02")})
        additions = plan_additions([gemini], catalog, today=TODAY)
        self.assertEqual(len(additions), 1)
        self.assertEqual(additions[0].spec.payload_defaults, {"provider": "gemini"})


class NewFamilyTests(unittest.TestCase):
    GOOGLE = {
        "gemini-3.7-flash": dict(output_per_mtok_usd=7.5, release_date="2026-08-13"),
        "gemini-4-argon": dict(input_per_mtok_usd=4.0, output_per_mtok_usd=20.0,
                               context_window=1_048_576, release_date="2026-10-13"),
        "gemini-4-neon": dict(input_per_mtok_usd=3.0, output_per_mtok_usd=15.0,
                              release_date="2026-11-18"),
        "gemini-2-ultra": dict(output_per_mtok_usd=30.0, release_date="2026-01-05"),
        "gemini-4-flash-lite": dict(output_per_mtok_usd=2.0, release_date="2026-12-01"),
    }

    def _registry(self) -> list[ModelSpec]:
        return [
            _opus55(),
            _spec(id="claude-code/sonnet-5-5", adapter_model_name="claude-sonnet-5-5",
                  capability_score=99, output_per_mtok_usd=10.0),
            _spec(id="antigravity/gemini-3-7-flash", adapter_model_name="gemini-3.7-flash",
                  capability_score=92, output_per_mtok_usd=2.0, tags=["tools", "antigravity"]),
        ]

    def _catalog(self) -> LiveCatalog:
        anthropic = dict(ANTHROPIC)
        anthropic["claude-sonnet-5-5"] = dict(output_per_mtok_usd=10.0, release_date="2026-09-28")
        return _catalog(anthropic={k: v for k, v in anthropic.items() if k.endswith("5-5")},
                        google=self.GOOGLE)

    def test_new_family_rank_follows_its_price(self) -> None:
        additions = {
            item.spec.adapter_model_name: item
            for item in plan_additions(self._registry(), self._catalog(), today=TODAY)
        }
        self.assertEqual(sorted(additions), ["gemini-4-argon", "gemini-4-neon"])
        argon = additions["gemini-4-argon"].spec
        self.assertEqual(argon.id, "antigravity/gemini-4-argon")
        self.assertEqual(argon.capability_score, 99)  # priced like Opus 5.5
        self.assertEqual(additions["gemini-4-neon"].spec.capability_score, 98)  # like Sonnet 5.5
        self.assertEqual(argon.tags, sorted({"tools", "antigravity", "discovered", "new-family"}))
        self.assertEqual(argon.output_per_mtok_usd, 20.0)
        self.assertEqual(argon.score_provenance["settings_from"], "antigravity/gemini-3-7-flash")

    def test_a_discovered_family_is_not_an_anchor(self) -> None:
        registry = self._registry()
        guessed = _spec(
            id="antigravity/gemini-4-hydrogen", adapter_model_name="gemini-4-hydrogen",
            capability_score=99,
            score_provenance={"source": "discovered_new_family", "guessed_capability": 99},
        )
        catalog = self._catalog()
        catalog.vendors["google"]["gemini-4-hydrogen"] = LiveModel(
            name="gemini-4-hydrogen", output_per_mtok_usd=1.0, release_date="2026-11-12")
        catalog.vendors["google"]["gemini-helium"] = LiveModel(
            name="gemini-helium", input_per_mtok_usd=0.2, output_per_mtok_usd=1.0,
            release_date="2026-12-18")
        additions = {
            item.spec.adapter_model_name: item.spec
            for item in plan_additions(registry + [guessed], catalog, today=TODAY)
        }
        # The cheapest proven model (Flash, 92) anchors it, not the 99 guess.
        self.assertEqual(additions["gemini-helium"].capability_score, 91)


    def test_a_successor_of_a_guess_stays_a_guess(self) -> None:
        from puppetmaster.live_catalog import rank_is_guess

        guessed = _spec(
            id="antigravity/gemini-4-neon", adapter_model_name="gemini-4-neon", capability_score=98,
            score_provenance={"source": "discovered_new_family", "ranked_below": "x",
                              "settings_from": "y", "guessed_capability": 98},
        )
        catalog = _catalog(google={"gemini-4.1-neon": dict(output_per_mtok_usd=15.0,
                                                           release_date="2026-12-20")})
        successor = plan_additions([guessed], catalog, today=TODAY)[0].spec
        self.assertTrue(rank_is_guess(successor))
        self.assertNotIn("ranked_below", successor.score_provenance)
        # A score that the owner sets with `models set` ends the guess.
        self.assertFalse(rank_is_guess(replace(successor, capability_score=97)))


class EdgeTests(unittest.TestCase):
    def test_provider_qualified_id_keeps_its_provider_part(self) -> None:
        sol = _spec(id="agentic/openai-api/gpt-5-6-sol", adapter="agentic",
                    adapter_model_name="gpt-5.6-sol", payload_defaults={"provider": "openai-api"})
        catalog = _catalog(openai={"gpt-6.2-sol": dict(output_per_mtok_usd=30.0,
                                                       release_date="2026-12-01")})
        additions = plan_additions([sol], catalog, today=TODAY)
        self.assertEqual([item.spec.id for item in additions], ["agentic/openai-api/gpt-6-2-sol"])

    def test_provider_case_does_not_hide_a_lane(self) -> None:
        sol = _spec(id="agentic/gpt-5-6-sol", adapter="agentic", adapter_model_name="gpt-5.6-sol",
                    payload_defaults={"provider": "OpenAI"})
        catalog = _catalog(openai={"gpt-6.2-sol": dict(output_per_mtok_usd=30.0,
                                                       release_date="2026-12-01")})
        self.assertEqual(len(plan_additions([sol], catalog, today=TODAY)), 1)

    def test_a_future_release_date_is_not_a_new_family(self) -> None:
        catalog = _catalog(anthropic={
            "claude-opus-5-5": dict(output_per_mtok_usd=20.0, release_date="2026-09-22"),
            "claude-sonnet-5-6": dict(output_per_mtok_usd=10.0, release_date="2027-03-01"),
        })
        self.assertEqual(plan_additions([_opus55()], catalog, today=TODAY), [])

    def test_bad_numbers_from_the_source_are_unknown(self) -> None:
        reduced = reduce_models_dev({"anthropic": {"models": {"claude-opus-5-6": {
            "tool_call": True, "cost": {"input": 10 ** 400, "output": float("nan")},
            "limit": {"context": True}}}}})
        entry = reduced["anthropic"]["claude-opus-5-6"]
        self.assertEqual((entry["input"], entry["output"], entry["context"]), (None, None, 0))

    def test_recommend_keeps_a_protected_score_and_its_provenance(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["gpt-5.6-luna"], "recommended_capability": 70}],
                    "prior_generation": []}
        for source in ("manual", "community_baseline", "local_audit"):
            spec = _spec(id="cursor/gpt-5-6-luna", adapter_model_name="gpt-5.6-luna",
                         capability_score=90, score_provenance={"source": source})
            updated, _ = apply_pareto_recommendations(
                [spec], available_ids=["cursor/gpt-5-6-luna"], snapshot=snapshot,
                overwrite_scores=True,
            )
            self.assertEqual(updated[0].capability_score, 90, source)
            self.assertEqual(updated[0].score_provenance, {"source": source}, source)


def load_catalog_vendors(models: dict) -> dict:
    """Vendors as the cache gives them, read through the cache reader."""
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "cache.json"
        path.write_text(json.dumps({"version": 1, "attempted_at": NOW, "sources": {
            "models.dev": {"fetched_at": NOW, "data": {"anthropic": models}}}}), encoding="utf-8")
        return load_catalog(now=NOW, fetch=False, path=path).vendors


class FixAuditTests(unittest.TestCase):
    def test_a_new_family_needs_both_live_prices(self) -> None:
        catalog = _catalog(anthropic={
            "claude-opus-5-5": dict(output_per_mtok_usd=20.0, release_date="2026-09-22"),
            "claude-sonnet-5-6": dict(output_per_mtok_usd=10.0, release_date="2026-12-21"),
        })
        self.assertEqual(plan_additions([_opus55()], catalog, today=TODAY), [])

    def test_a_month_only_date_is_as_new_as_day_one(self) -> None:
        catalog = LiveCatalog()
        catalog.vendors = load_catalog_vendors({
            "claude-opus-5-5": {"input": 4, "output": 20, "release": "2026-12-01"},
            "claude-sonnet-5-6": {"input": 2, "output": 10, "release": "2026-12"},
        })
        names = [item.spec.adapter_model_name for item in plan_additions([_opus55()], catalog, today=TODAY)]
        self.assertEqual(names, ["claude-sonnet-5-6"])

    def test_recommend_does_not_disable_for_a_disabled_successor(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [], "prior_generation": [
            {"identities": ["gpt-5"], "successors": ["gpt-5.6-luna"], "reason": "old"}]}
        gpt5 = _spec(id="cursor/gpt-5", adapter_model_name="gpt-5")
        luna = _spec(id="cursor/gpt-5-6-luna", adapter_model_name="gpt-5.6-luna", enabled=False,
                     disabled_reason="off", disabled_authority="user")
        updated, _ = apply_pareto_recommendations(
            [gpt5, luna], available_ids=["cursor/gpt-5", "cursor/gpt-5-6-luna"], snapshot=snapshot)
        self.assertTrue(updated[0].enabled)

    def test_recommend_workhorse_is_a_routable_model(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [
            {"identities": ["gpt-5.6-luna"], "cost_per_task_usd": 0.1, "net_improvement_pct": 5,
             "pareto_optimal": True},
            {"identities": ["gpt-5.6-sol"], "cost_per_task_usd": 0.5, "net_improvement_pct": 5,
             "pareto_optimal": True},
        ], "prior_generation": []}
        luna = _spec(id="cursor/gpt-5-6-luna", adapter_model_name="gpt-5.6-luna", enabled=False,
                     disabled_reason="off", disabled_authority="user")
        sol = _spec(id="cursor/gpt-5-6-sol", adapter_model_name="gpt-5.6-sol")
        updated, report = apply_pareto_recommendations(
            [luna, sol], available_ids=[luna.id, sol.id], snapshot=snapshot)
        self.assertNotIn("pareto-workhorse", updated[0].tags)
        self.assertIn("pareto-workhorse", updated[1].tags)

    def test_recommend_without_overwrite_keeps_the_score_provenance(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["gpt-5.6-sol"], "recommended_capability": 90,
                              "pareto_optimal": True}], "prior_generation": []}
        spec = _spec(id="cursor/gpt-5-6-sol", adapter_model_name="gpt-5.6-sol")
        updated, _ = apply_pareto_recommendations(
            [spec], available_ids=[spec.id], snapshot=snapshot, overwrite_scores=False)
        self.assertEqual(updated[0].score_provenance, spec.score_provenance)

    def test_recommend_reads_an_iterator_allowlist_once(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["gpt-5.6-sol"], "cost_per_task_usd": 0.5,
                              "net_improvement_pct": 5, "pareto_optimal": True}],
                    "prior_generation": []}
        spec = _spec(id="cursor/gpt-5-6-sol", adapter_model_name="gpt-5.6-sol")
        updated, _ = apply_pareto_recommendations(
            [spec], available_ids=iter([spec.id]), snapshot=snapshot)
        self.assertIn("pareto-workhorse", updated[0].tags)

    def test_recommend_effort_stamp_keeps_other_cli_flags(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["claude-opus-5-5"], "effort": "high",
                              "pareto_optimal": True}], "prior_generation": []}
        spec = _opus55(payload_defaults={"extra_args": ["--foo", "--effort", "medium"]})
        updated, _ = apply_pareto_recommendations([spec], available_ids=[spec.id], snapshot=snapshot)
        self.assertEqual(updated[0].payload_defaults["extra_args"], ["--foo", "--effort", "high"])

    def test_recommend_keeps_the_reason_of_an_already_disabled_row(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [], "prior_generation": [
            {"identities": ["gpt-5"], "successors": ["gpt-5.6-luna"], "reason": "old"}]}
        gpt5 = _spec(id="cursor/gpt-5", adapter_model_name="gpt-5", enabled=False,
                     disabled_reason="synced off", disabled_authority="models_sync")
        luna = _spec(id="cursor/gpt-5-6-luna", adapter_model_name="gpt-5.6-luna")
        updated, report = apply_pareto_recommendations(
            [gpt5, luna], available_ids=[gpt5.id, luna.id], snapshot=snapshot)
        self.assertEqual(updated[0].disabled_authority, "models_sync")
        self.assertNotIn(gpt5.id, report.get("disabled") or [])

    def test_a_twin_not_in_the_allowlist_gets_no_pareto_tags(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["gpt-5.6-sol"], "cost_per_task_usd": 0.5,
                              "net_improvement_pct": 5, "pareto_optimal": True}],
                    "prior_generation": []}
        sol_a = _spec(id="cursor/sol-a", adapter_model_name="gpt-5.6-sol")
        sol_b = _spec(id="cursor/sol-b", adapter_model_name="gpt-5.6-sol")
        updated, report = apply_pareto_recommendations(
            [sol_a, sol_b], available_ids=[sol_a.id], snapshot=snapshot)
        self.assertIn("pareto-workhorse", updated[0].tags)
        self.assertEqual(updated[1].tags, sol_b.tags)

    def test_a_disabled_twin_of_the_workhorse_is_not_a_workhorse(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["gpt-5.6-sol"], "cost_per_task_usd": 0.5,
                              "net_improvement_pct": 5, "pareto_optimal": True}],
                    "prior_generation": []}
        sol = _spec(id="cursor/gpt-5-6-sol", adapter_model_name="gpt-5.6-sol")
        twin = _spec(id="cursor/gpt-5-6-sol-high", adapter_model_name="gpt-5.6-sol", enabled=False,
                     disabled_reason="off", disabled_authority="user",
                     payload_defaults={"reasoning_effort": "high"})
        updated, report = apply_pareto_recommendations(
            [sol, twin], available_ids=[sol.id, twin.id], snapshot=snapshot)
        self.assertIn("pareto-workhorse", updated[0].tags)
        self.assertNotIn("pareto-workhorse", updated[1].tags)

    def test_release_dates_with_extra_text_and_other_vendor_names_are_dropped(self) -> None:
        reduced = reduce_models_dev({"openai": {"models": {
            "gpt-6.2-sol": {"tool_call": True, "release_date": "2026-12-1567"},
            "claude-opus-5-6": {"tool_call": True},
        }}})
        self.assertEqual(list(reduced["openai"]), ["gpt-6.2-sol"])
        self.assertEqual(reduced["openai"]["gpt-6.2-sol"]["release"], "")

    def test_a_successor_of_a_retired_row_is_not_retired(self) -> None:
        retired = _opus55(retired=True, retirement_reason="broken build", retirement_authority="user",
                          enabled=False, disabled_reason="retired", disabled_authority="user")
        additions = plan_additions([retired], _catalog(anthropic=OPUS_ONLY), today=TODAY)
        self.assertFalse(additions[0].spec.retired)
        self.assertEqual(additions[0].spec.retirement_reason, "")
        # The owner turned the line off: the new version stays off until asked.
        self.assertFalse(additions[0].spec.enabled)

    def test_a_cache_with_bad_sources_is_read_as_empty(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "cache.json"
            path.write_text(json.dumps({"version": 1, "attempted_at": NOW, "sources": ["x"],
                                        "errors": "y"}), encoding="utf-8")
            catalog = load_catalog(now=NOW + 7200, fetch=False, path=path)
        self.assertEqual((catalog.vendors, catalog.codex), ({}, None))

    def test_recommend_keeps_pareto_tags_when_it_stamps_effort(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["gpt-5.6-luna"], "effort": "high",
                              "pareto_optimal": True}], "prior_generation": []}
        spec = _spec(id="codex/gpt-5-6-luna", adapter_model_name="gpt-5.6-luna", tags=["tools"])
        updated, _ = apply_pareto_recommendations(
            [spec], available_ids=["codex/gpt-5-6-luna"], snapshot=snapshot)
        self.assertIn("pareto", updated[0].tags)
        self.assertIn("pareto-frontier", updated[0].tags)
        self.assertTrue(any(tag.startswith("effort:") for tag in updated[0].tags))


class GateRepairTests(unittest.TestCase):
    def test_a_successor_of_an_older_guessed_row_stays_a_guess(self) -> None:
        from puppetmaster.live_catalog import _price_anchors, _successor, rank_is_guess

        guess = _spec(id="agentic/gemini-4-neon", adapter="agentic", adapter_model_name="gemini-4-neon",
                      capability_score=50, score_provenance={"source": "discovered_new_family"})
        succ = _successor(guess, None, "gemini-4.1-neon", "agentic/gemini-4-1-neon", TODAY)
        self.assertTrue(rank_is_guess(succ))
        self.assertEqual(succ.score_provenance["source"], "discovered_new_family")
        catalog = LiveCatalog(vendors={"google": {
            "gemini-4.1-neon": LiveModel(name="gemini-4.1-neon", output_per_mtok_usd=2.0)}})
        self.assertEqual(_price_anchors([succ], catalog), [])

    def test_a_new_family_with_no_input_price_keeps_the_settings_price(self) -> None:
        from puppetmaster.live_catalog import _new_family

        settings = _opus55(input_per_mtok_usd=1.0)
        live = LiveModel(name="claude-sonnet-5-6", input_per_mtok_usd=None, output_per_mtok_usd=10.0,
                         release_date="2026-12-01")
        row = _new_family(settings, settings, live, "claude-sonnet-5-6", "claude-code/sonnet-5-6", TODAY)
        self.assertEqual(row.input_per_mtok_usd, 1.0)

    def test_source_age_reads_bad_sources_as_never_read(self) -> None:
        from puppetmaster.live_catalog import _source_age

        self.assertEqual(_source_age({"version": 1, "sources": ["bad"]}, "codex", 1000.0), float("inf"))

    def test_plan_additions_reads_a_month_only_date_as_day_one(self) -> None:
        catalog = LiveCatalog()
        catalog.vendors["anthropic"] = {
            "claude-opus-5-5": LiveModel("claude-opus-5-5", 4.0, 20.0, 1000, "2026-12-01"),
            "claude-sonnet-5-6": LiveModel("claude-sonnet-5-6", 2.0, 10.0, 1000, "2026-12"),
        }
        names = [a.spec.adapter_model_name for a in plan_additions([_opus55()], catalog, today=TODAY)]
        self.assertEqual(names, ["claude-sonnet-5-6"])


class ReleaseAuditTests(unittest.TestCase):
    def test_refresh_with_no_list_read_is_an_error(self) -> None:
        import contextlib
        import io

        from puppetmaster.cli import main

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "models.json"
            save_registry([_opus55()], path)
            failing = {"models.dev": lambda: (_ for _ in ()).throw(OSError("offline")),
                       "codex": lambda: None}
            report = refresh_registry_file(path, force=True, fetchers=failing,
                                           now=NOW)
            self.assertEqual(report["action"], "no_lists")
            err = io.StringIO()
            with patch("puppetmaster.live_catalog._default_fetchers", return_value=failing), \
                    patch("puppetmaster.live_catalog.cache_path", return_value=Path(root) / "c.json"), \
                    contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = main(["models", "refresh", "--registry-path", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("no live model list", err.getvalue())

    def test_a_successor_of_a_proven_row_drops_the_old_guess_key(self) -> None:
        from puppetmaster.live_catalog import _successor, rank_is_guess

        proven = _opus55(capability_score=95, score_provenance={
            "source": "manual", "guessed_capability": 90})
        succ = _successor(proven, None, "claude-opus-5-6", "claude-code/opus-5-6", TODAY)
        self.assertNotIn("guessed_capability", succ.score_provenance)
        self.assertFalse(rank_is_guess(replace(succ, capability_score=90)))
        self.assertFalse(rank_is_guess(replace(proven, capability_score=90)))

    def test_codex_sign_in_lane_reads_the_codex_list(self) -> None:
        from puppetmaster.live_catalog import _lane_names, lane_vendor

        catalog = LiveCatalog(codex=["gpt-6.2-sol"])
        self.assertEqual(lane_vendor(("agentic", "openai-codex")), "openai")
        self.assertEqual(_lane_names(("agentic", "openai-codex"), catalog), ["gpt-6.2-sol"])

    def test_a_multiplier_that_is_not_finite_is_refused(self) -> None:
        for value in (float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _opus55(output_token_multiplier=value)

    def test_effort_strip_keeps_a_flag_after_a_bare_effort(self) -> None:
        from puppetmaster.cli.commands_models import _strip_effort_extra_args

        self.assertEqual(_strip_effort_extra_args(["--effort", "--verbose"]), ["--verbose"])
        self.assertEqual(_strip_effort_extra_args(["--effort", "high", "--x"]), ["--x"])

    def test_a_price_that_is_not_finite_or_a_negative_window_is_refused(self) -> None:
        for change in ({"input_per_mtok_usd": float("nan")}, {"output_per_mtok_usd": float("inf")},
                       {"context_window": -1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                _opus55(**change)

    def test_the_agy_nickname_is_a_reviewer_platform(self) -> None:
        from puppetmaster.cli._parser import build_parser

        parser = build_parser()
        self.assertEqual(parser.parse_args(["platform", "reviewer", "agy"]).reviewer_adapter, "antigravity")
        self.assertEqual(parser.parse_args(["review", "x", "--adapter", "agy"]).adapter, "antigravity")

    def test_empty_vendor_lists_are_no_lists(self) -> None:
        from puppetmaster.live_catalog import _report

        self.assertFalse(_report([], LiveCatalog(vendors={"anthropic": {}}))["lists_read"])
        self.assertFalse(_report([], LiveCatalog(codex=[]))["lists_read"])

    def test_spec_fields_have_their_types(self) -> None:
        for change in ({"capability_score": True}, {"context_window": 1.5},
                       {"input_per_mtok_usd": True}, {"input_per_mtok_usd": 10**400},
                       {"output_token_multiplier": 10**400}, {"tags": "tools"}, {"notes": None},
                       {"enabled": False, "disabled_reason": " ", "disabled_authority": "user"},
                       {"enabled": False, "disabled_reason": " ", "disabled_authority": " "}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                _opus55(**change)

    def test_keys_options_before_the_subcommand_are_kept(self) -> None:
        from puppetmaster.cli._parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["keys", "--target", "/tmp/m.json", "set", "openai"])
        self.assertEqual(args.target, "/tmp/m.json")
        self.assertTrue(parser.parse_args(["keys", "--workspace", "status"]).workspace)
        self.assertIsNone(parser.parse_args(["keys", "status"]).target)


class LaunchKeyParseTests(unittest.TestCase):
    def test_a_top_level_launch_key_reaches_swarm_and_review(self) -> None:
        from puppetmaster.cli._parser import build_parser

        parser = build_parser()
        for command in (["swarm", "goal"], ["review", "x"]):
            with self.subTest(command=command[0]):
                args = parser.parse_args(["--launch-key", "k1", *command])
                self.assertEqual(args.launch_key, "k1")
        self.assertIsNone(parser.parse_args(["swarm", "goal"]).launch_key)

    def test_adapter_commands_refuse_a_timeout_of_zero(self) -> None:
        import contextlib
        import io

        from puppetmaster.cli._parser import build_parser

        parser = build_parser()
        for command in ("claude", "codex", "agentic", "edit", "browser"):
            with self.subTest(command=command), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parser.parse_args([command, "--timeout-seconds", "0", "goal"])
        for argv in (["prewalk", "--verify-timeout-seconds", "0", "goal"],
                     ["repair-codegraph", "--rebuild-timeout-seconds", "0"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parser.parse_args(argv)
                parser.parse_args([*argv[:-2 if argv[0] == "prewalk" else -1], "5",
                                   *(["goal"] if argv[0] == "prewalk" else [])])


class RegistryFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.path = root / "models.json"
        save_registry([_opus55()], self.path)
        document = json.loads(self.path.read_text(encoding="utf-8"))
        document["models"][0]["future_field"] = {"kept": True}
        self.path.write_text(json.dumps(document), encoding="utf-8")
        self.calls = {"models.dev": 0, "codex": 0}
        env = {"PUPPETMASTER_APP_STATE_ROOT": str(root / "state"), DISCOVERY_ENV: "1",
               "PUPPETMASTER_AUTODISCOVER": "1"}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _fetchers(self, fail: bool = False):
        def models_dev():
            self.calls["models.dev"] += 1
            if fail:
                raise OSError("offline")
            return {"anthropic": {name: {"input": f.get("input_per_mtok_usd"),
                                         "output": f.get("output_per_mtok_usd"),
                                         "context": f.get("context_window", 0),
                                         "release": f.get("release_date", "")}
                                  for name, f in ANTHROPIC.items()}}

        def codex():
            self.calls["codex"] += 1
            return None

        return {"models.dev": models_dev, "codex": codex}

    def test_refresh_appends_and_keeps_unknown_fields(self) -> None:
        report = refresh_registry_file(self.path, fetchers=self._fetchers(), now=NOW)
        self.assertEqual(report["action"], "added")
        rows = json.loads(self.path.read_text(encoding="utf-8"))["models"]
        self.assertEqual(rows[0]["future_field"], {"kept": True})
        self.assertEqual([row["id"] for row in rows],
                         ["claude-code/opus-5-5", "claude-code/opus-5-6", "claude-code/sonnet-5-6"])
        self.assertIn("claude-code/opus-5-6", {spec.id for spec in load_registry(self.path)})
        again = refresh_registry_file(self.path, fetchers=self._fetchers(), now=NOW + 60)
        self.assertEqual(again["action"], "current")
        self.assertEqual(self.calls["models.dev"], 1)  # cache, not a second read

    def test_dry_run_writes_nothing(self) -> None:
        before = self.path.read_bytes()
        report = refresh_registry_file(self.path, apply=False, fetchers=self._fetchers(), now=NOW)
        self.assertEqual(report["action"], "planned")
        self.assertEqual(self.path.read_bytes(), before)

    def test_off_switch(self) -> None:
        before = self.path.read_bytes()
        with patch.dict(os.environ, {DISCOVERY_ENV: "0"}):
            report = refresh_registry_file(self.path, fetchers=self._fetchers(), now=NOW)
        self.assertEqual(report["action"], "off")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.calls["models.dev"], 0)

    def test_failed_source_keeps_old_data_and_waits_to_retry(self) -> None:
        load_catalog(now=NOW, fetchers=self._fetchers())
        stale = NOW + 7 * 3600
        catalog = load_catalog(now=stale, fetchers=self._fetchers(fail=True))
        self.assertIn("claude-opus-5-6", catalog.vendors["anthropic"])
        self.assertIn("models.dev", catalog.errors)
        load_catalog(now=stale + 60, fetchers=self._fetchers(fail=True))
        self.assertEqual(self.calls["models.dev"], 2)  # no retry within the hour
        load_catalog(now=stale + 60, force=True, fetchers=self._fetchers())
        self.assertEqual(self.calls["models.dev"], 3)

    def test_a_future_stamp_after_the_clock_moved_back_is_stale(self) -> None:
        load_catalog(now=NOW, fetchers=self._fetchers())
        load_catalog(now=NOW - 3 * 3600, fetchers=self._fetchers())
        self.assertEqual(self.calls["models.dev"], 2)

    def test_only_the_stale_source_is_read_again(self) -> None:
        fetchers = self._fetchers()
        load_catalog(now=NOW, fetchers=fetchers)
        cache_file = Path(os.environ["PUPPETMASTER_APP_STATE_ROOT"]) / "model-discovery" / "live_catalog.json"
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
        cache["sources"]["codex"]["fetched_at"] = NOW - 8 * 3600
        cache_file.write_text(json.dumps(cache), encoding="utf-8")
        load_catalog(now=NOW + 7200, fetchers=fetchers)
        self.assertEqual((self.calls["models.dev"], self.calls["codex"]), (1, 2))

    def test_cli_refresh_dry_run(self) -> None:
        from puppetmaster.cli._dispatch import main

        out = io.StringIO()
        with patch("puppetmaster.live_catalog._default_fetchers", return_value=self._fetchers()), \
                redirect_stdout(out):
            code = main(["models", "refresh", "--registry-path", str(self.path), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("claude-code/opus-5-6", out.getvalue())


class NewerVersionRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.old = _opus55()
        self.new = _opus55(id="claude-code/opus-5-6", adapter_model_name="claude-opus-5-6")

    def test_newer_version_skips_the_older_one(self) -> None:
        kept, rejected = filter_prior_generation([self.old, self.new])
        self.assertEqual([spec.id for spec in kept], [self.new.id])
        self.assertIn("newer version claude-opus-5-6", rejected[0][1])

    def test_route_picks_the_newer_version_on_a_tie(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        decision = route_task(
            TaskSignals(instruction="refactor the auth module", role="implement"),
            [self.old, self.new],
            policy="quality",
        )
        self.assertEqual(decision.model.id, self.new.id)

    def test_newer_version_keeps_the_tie_place_of_the_version_it_replaces(self) -> None:
        # Registry order decides ties between families. A discovered row is
        # appended to the file, so without the move another family that sat
        # between the two Opus rows (here Fable) won the tie.
        from puppetmaster.router import TaskSignals, route_task

        fable = _spec(id="claude-code/fable-5", adapter_model_name="claude-fable-5",
                      capability_score=100, input_per_mtok_usd=4.0, output_per_mtok_usd=20.0)
        kept, _ = filter_prior_generation([self.old, fable, self.new])
        self.assertEqual([spec.id for spec in kept], [self.new.id, fable.id])
        decision = route_task(
            TaskSignals(instruction="refactor the auth module", role="implement"),
            [self.old, fable, self.new],
            policy="quality",
        )
        self.assertEqual(decision.model.id, self.new.id)

    def test_older_version_stays_when_the_newer_one_is_not_a_candidate(self) -> None:
        # An allowlist or a fallback that removed opus-5-6 must not empty the set.
        kept, _ = filter_prior_generation([self.old], presence=[self.old, self.new])
        self.assertEqual([spec.id for spec in kept], [self.old.id])

    def test_a_lower_scored_newer_version_does_not_win(self) -> None:
        weak = _opus55(id="claude-code/opus-5-6", adapter_model_name="claude-opus-5-6",
                       capability_score=0)
        kept, _ = filter_prior_generation([self.old, weak])
        self.assertEqual({spec.id for spec in kept}, {self.old.id, weak.id})

    def test_other_lanes_and_families_are_not_touched(self) -> None:
        cursor_old = _spec(id="cursor/claude-opus-5-5", adapter_model_name="claude-opus-5-5",
                           capability_score=100)
        sonnet = _spec(id="claude-code/sonnet-5-5", adapter_model_name="claude-sonnet-5-5",
                       capability_score=99)
        kept, _ = filter_prior_generation([cursor_old, sonnet, self.new])
        self.assertEqual({spec.id for spec in kept}, {cursor_old.id, sonnet.id, self.new.id})

    def test_a_newer_successor_does_not_bring_back_a_prior_generation_row(self) -> None:
        gpt5 = _spec(id="cursor/gpt-5", adapter_model_name="gpt-5")
        luna56 = _spec(id="cursor/gpt-5.6-luna", adapter_model_name="gpt-5.6-luna")
        luna57 = _spec(id="cursor/gpt-5.7-luna", adapter_model_name="gpt-5.7-luna")
        kept, _ = filter_prior_generation([gpt5, luna56, luna57])
        self.assertEqual([spec.id for spec in kept], [luna57.id])

    def test_generation_filter_switch_turns_it_off(self) -> None:
        with patch.dict(os.environ, {"PUPPETMASTER_GENERATION_FILTER": "0"}):
            kept, _ = filter_prior_generation([self.old, self.new])
        self.assertEqual(len(kept), 2)


if __name__ == "__main__":
    unittest.main()
