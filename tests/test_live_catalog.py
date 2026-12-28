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
    load_catalog,
    parse_codex_models,
    plan_additions,
    reduce_models_dev,
    refresh_registry_file,
)
from puppetmaster.model_registry import ModelSpec, load_registry, save_registry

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

    def test_codex_lane_reads_the_codex_list_not_models_dev(self) -> None:
        terra = _spec(id="codex/gpt-5-6-terra", adapter_model_name="gpt-5.6-terra", capability_score=98)
        catalog = _catalog(
            openai={"gpt-6.2-terra": dict(output_per_mtok_usd=5.0, release_date="2026-12-01")},
            codex=["gpt-6.1-terra"],
        )
        additions = plan_additions([terra], catalog, today=TODAY)
        self.assertEqual([item.spec.id for item in additions], ["codex/gpt-6-1-terra"])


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



class FixAuditTests(unittest.TestCase):

    def test_recommend_without_overwrite_keeps_the_score_provenance(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["gpt-5.6-sol"], "recommended_capability": 90,
                              "pareto_optimal": True}], "prior_generation": []}
        spec = _spec(id="cursor/gpt-5-6-sol", adapter_model_name="gpt-5.6-sol")
        updated, _ = apply_pareto_recommendations(
            [spec], available_ids=[spec.id], snapshot=snapshot, overwrite_scores=False)
        self.assertEqual(updated[0].score_provenance, spec.score_provenance)

    def test_recommend_effort_stamp_keeps_other_cli_flags(self) -> None:
        from puppetmaster.pareto_recommend import apply_pareto_recommendations

        snapshot = {"rows": [{"identities": ["claude-opus-5-5"], "effort": "high",
                              "pareto_optimal": True}], "prior_generation": []}
        spec = _opus55(payload_defaults={"extra_args": ["--foo", "--effort", "medium"]})
        updated, _ = apply_pareto_recommendations([spec], available_ids=[spec.id], snapshot=snapshot)
        self.assertEqual(updated[0].payload_defaults["extra_args"], ["--foo", "--effort", "high"])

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

    def test_release_dates_with_extra_text_and_other_vendor_names_are_dropped(self) -> None:
        reduced = reduce_models_dev({"openai": {"models": {
            "gpt-6.2-sol": {"tool_call": True, "release_date": "2026-12-1567"},
            "claude-opus-5-6": {"tool_call": True},
        }}})
        self.assertEqual(list(reduced["openai"]), ["gpt-6.2-sol"])
        self.assertEqual(reduced["openai"]["gpt-6.2-sol"]["release"], "")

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

    def test_spec_fields_have_their_types(self) -> None:
        for change in ({"capability_score": True}, {"context_window": 1.5},
                       {"input_per_mtok_usd": True}, {"input_per_mtok_usd": 10**400},
                       {"output_token_multiplier": 10**400}, {"tags": "tools"}, {"notes": None},
                       {"enabled": False, "disabled_reason": " ", "disabled_authority": "user"},
                       {"enabled": False, "disabled_reason": " ", "disabled_authority": " "}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                _opus55(**change)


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

    def test_route_picks_the_newer_version_on_a_tie(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        decision = route_task(
            TaskSignals(instruction="refactor the auth module", role="implement"),
            [self.old, self.new],
            policy="quality",
        )
        self.assertEqual(decision.model.id, self.new.id)


if __name__ == "__main__":
    unittest.main()
