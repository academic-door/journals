from __future__ import annotations

import copy
import json
import unittest
from unittest import mock

from scripts.update_journals import (
    SourceLagError,
    apply_translation_cache,
    archive_issue,
    archived_issues,
    collect_one,
    clean_abstract_label,
    collector_for,
    fallback_collector_for,
    is_archivable_snapshot,
    is_detected_snapshot,
    detected_roster_gate_failures,
    is_publishable_snapshot,
    issue_is_newer,
    issue_content_status,
    issue_publication_state,
    issue_source_status,
    merge_issue_audit_metadata,
    order_verification_status,
    prefer_ready_archive,
    preserve_existing_content,
    publication_hold_reason,
    write_detected_snapshot,
    select_display_issue,
    write_archive_index,
    write_search_indexes,
)
from scripts.rebuild_public_snapshot import snapshot_requires_normalization


COMPLETE_ISSUE = {
    "expected_article_count": 2,
    "research_article_count": 2,
    "articles": [
        {"doi": "10.1/a", "article_type": "research-article", "abstract_en": "A."},
        {"doi": "10.1/b", "article_type": "research-article", "abstract_en": "B."},
    ],
    "quality": {
        "roster_match": True,
        "order_preserved": True,
        "doi_complete": 2,
        "authors_complete": 2,
        "abstract_en_complete": 2,
        "duplicate_count": 0,
        "flags": [],
    },
}


def archive_fixture(issue_id: str, volume: str) -> dict:
    return {
        "schema_version": "1.0",
        "issue_id": issue_id,
        "journal_id": "demo",
        "journal_name": "Demo Journal",
        "volume": volume,
        "issue": "1",
        "source_url": "https://example.org/current",
        "retrieved_at": f"2026-0{volume}-01T00:00:00+00:00",
        "expected_article_count": 1,
        "research_article_count": 1,
        "status": "ready",
        "articles": [
            {
                "doi": f"10.1/{volume}",
                "article_type": "research-article",
                "abstract_en": "A complete abstract.",
            }
        ],
        "quality": {
            "roster_match": True,
            "order_preserved": True,
            "doi_complete": 1,
            "authors_complete": 1,
            "abstract_en_complete": 1,
            "translation_complete": 1,
            "duplicate_count": 0,
            "flags": [],
        },
    }


class LUP172ReleaseHoldTests(unittest.TestCase):
    def setUp(self):
        self.previous = archive_fixture("lup-171-c", "171")
        self.previous.update({"journal_id": "lup", "issue": "C"})
        self.candidate = archive_fixture("lup-172-c", "172")
        self.candidate.update({"journal_id": "lup", "issue": "C"})
        self.candidate["quality"]["roster_authority"] = "repec-publisher-supplied"
        self.config = {"id": "lup", "current_issue_url": "https://example.org/current"}

    def test_hold_exact_issue_and_not_other_volume_or_journal(self):
        self.assertTrue(publication_hold_reason(self.candidate))
        self.assertEqual("", publication_hold_reason(self.previous))
        self.assertEqual("", publication_hold_reason({**self.candidate, "journal_id": "energy"}))
        self.assertTrue(publication_hold_reason({"journal_id": "lup", "issue_id": "lup-172-c"}))
        self.assertEqual("blocked", issue_publication_state(self.candidate))
        self.assertFalse(is_archivable_snapshot(self.candidate))
        self.assertTrue(is_archivable_snapshot(self.previous))

    def test_explicit_volume_hold_stops_before_collection_or_translation(self):
        with (
            mock.patch("scripts.update_journals.read_json", return_value=self.previous),
            mock.patch("scripts.update_journals.collector_for") as collector,
            mock.patch("scripts.update_journals.translate_missing") as translate,
            mock.patch("scripts.update_journals.write_json") as write,
        ):
            result, report = collect_one("LUP", self.config, translate=True, expected_volume="172")
        self.assertEqual(self.previous, result)
        self.assertEqual("preserved_previous", report["result"])
        self.assertIn("LUP_172_SOURCE_AND_REUSE_RIGHTS_REVIEW_REQUIRED", report["error"])
        collector.assert_not_called()
        translate.assert_not_called()
        write.assert_not_called()

    def test_unpinned_collection_cannot_stage_held_candidate(self):
        with (
            mock.patch("scripts.update_journals.read_json", return_value=self.previous),
            mock.patch("scripts.update_journals.collector_for", return_value=lambda: self.candidate),
            mock.patch("scripts.update_journals.apply_configured_current_roster", side_effect=lambda issue, *_a, **_kw: issue),
            mock.patch("scripts.update_journals.preserve_existing_content", side_effect=lambda issue, *_a: issue),
            mock.patch("scripts.update_journals.apply_translation_cache") as cache,
            mock.patch("scripts.update_journals.write_json") as write,
        ):
            result, report = collect_one("LUP", self.config, translate=True)
        self.assertEqual(self.previous, result)
        self.assertIn("LUP_172_SOURCE_AND_REUSE_RIGHTS_REVIEW_REQUIRED", report["error"])
        cache.assert_not_called()
        write.assert_not_called()

    def test_existing_detected_self_heal_cannot_stage_held_candidate(self):
        with (
            mock.patch("scripts.update_journals.read_json", side_effect=[self.previous, self.candidate, self.candidate]),
            mock.patch("scripts.update_journals.enrich_detected_issue") as enrich,
            mock.patch("scripts.update_journals.translate_missing") as translate,
        ):
            result, report = collect_one("LUP", self.config, translate=True, enrich_detected=True)
        self.assertEqual(self.previous, result)
        self.assertIn("LUP_172_SOURCE_AND_REUSE_RIGHTS_REVIEW_REQUIRED", report["error"])
        enrich.assert_not_called()
        translate.assert_not_called()

    def test_direct_detected_and_archive_writers_cannot_release_held_issue(self):
        with mock.patch("scripts.update_journals.write_json") as write:
            with self.assertRaisesRegex(ValueError, "LUP_172_SOURCE_AND_REUSE_RIGHTS_REVIEW_REQUIRED"):
                write_detected_snapshot(self.candidate)
            self.assertIsNone(archive_issue(self.candidate))
        write.assert_not_called()


class RFS391112ReleaseHoldTests(unittest.TestCase):
    def test_exact_issue_identity_hold(self):
        for issue in ("11", "12"):
            self.assertTrue(publication_hold_reason({"journal_id": "rfs", "volume": "39", "issue": issue}))
            self.assertTrue(publication_hold_reason({"journal_id": "rfs", "issue_id": f"rfs-39-{issue}"}))
        self.assertEqual("", publication_hold_reason({"journal_id": "rfs", "volume": "39", "issue": "10"}))
        self.assertEqual("", publication_hold_reason({"journal_id": "other", "volume": "39", "issue": "12"}))

    def test_explicit_target_stops_before_collection_and_translation(self):
        previous = archive_fixture("rfs-39-10", "39")
        previous.update({"journal_id": "rfs", "issue": "10"})
        config = {"id": "rfs", "current_issue_url": "https://example.org/current"}
        with (
            mock.patch("scripts.update_journals.read_json", return_value=previous),
            mock.patch("scripts.update_journals.collector_for") as collector,
            mock.patch("scripts.update_journals.translate_missing") as translate,
            mock.patch("scripts.update_journals.write_json") as write,
        ):
            result, report = collect_one("RFS", config, translate=True, expected_volume="39", expected_issue="12")
        self.assertEqual(previous, result)
        self.assertEqual("preserved_previous", report["result"])
        self.assertIn("RFS_39_11_12_SOURCE_AND_REUSE_RIGHTS_REVIEW_REQUIRED", report["error"])
        collector.assert_not_called()
        translate.assert_not_called()
        write.assert_not_called()


class PublicationGateTests(unittest.TestCase):
    def test_placeholder_is_not_a_complete_abstract(self) -> None:
        self.assertEqual("", clean_abstract_label("Please provide abstract."))

    def test_crossref_provisional_roster_cannot_be_promoted(self) -> None:
        issue = copy.deepcopy(COMPLETE_ISSUE)
        issue["quality"]["flags"] = ["crossref_provisional_roster"]
        self.assertFalse(is_detected_snapshot(issue))
        # A previously published last-known-good snapshot must remain usable
        # in public indexes; collect_one blocks new provisional promotion.
        self.assertTrue(is_publishable_snapshot(issue))

    def test_content_and_source_readiness_are_independent(self) -> None:
        official = archive_fixture("demo-1-1", "1")
        official["source_url"] = "https://www.aeaweb.org/journals/aer/issue/1"
        self.assertEqual("complete", issue_content_status(official))
        self.assertEqual("official_verified", issue_source_status(official))
        self.assertEqual("ready", issue_publication_state(official))

        publisher = copy.deepcopy(official)
        publisher["quality"].update(
            {
                "roster_authority": "publisher-rss",
                "roster_transport": "publisher-rss",
            }
        )
        self.assertEqual("publisher_verified", issue_source_status(publisher))
        self.assertEqual("ready", issue_publication_state(publisher))

        provisional = copy.deepcopy(publisher)
        provisional["quality"].update(
            {
                "roster_authority": "crossref-provisional",
                "roster_transport": "crossref",
                "flags": ["crossref_provisional_roster"],
            }
        )
        self.assertEqual("complete", issue_content_status(provisional))
        self.assertEqual("source_pending", issue_source_status(provisional))
        self.assertEqual("source_pending", issue_publication_state(provisional))

    def test_static_fallback_allows_one_time_additive_readiness_migration(self) -> None:
        original = archive_fixture("demo-1-1", "1")
        normalized = {
            **copy.deepcopy(original),
            "content_status": "complete",
            "source_status": "source_pending",
            "publication_state": "source_pending",
        }
        self.assertFalse(snapshot_requires_normalization(original, normalized))
        original.update(
            {
                "content_status": "complete",
                "source_status": "official_verified",
                "publication_state": "ready",
            }
        )
        self.assertTrue(snapshot_requires_normalization(original, normalized))

    def test_new_crossref_provisional_roster_preserves_previous(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        previous = archive_fixture("demo-1-1", "1")
        provisional = archive_fixture("demo-2-1", "2")
        provisional["quality"]["flags"] = ["crossref_provisional_roster"]
        config = {
            "id": "demo",
            "current_issue_url": "https://example.org/current",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "scripts.update_journals.public_issue_path",
                return_value=Path(directory) / "current.json",
            ),
            patch("scripts.update_journals.read_json", return_value=previous),
            patch(
                "scripts.update_journals.collector_for",
                return_value=lambda: copy.deepcopy(provisional),
            ),
            patch("scripts.update_journals.is_detected_snapshot", return_value=True),
        ):
            issue, report = collect_one("DEMO", config, translate=False)
        self.assertEqual(previous, issue)
        self.assertEqual("preserved_previous", report["result"])
        self.assertIn("requires official confirmation", report["error"])

    def test_newer_detected_issue_wins_over_stale_candidate(self) -> None:
        newer = archive_fixture("demo-260-c", "260")
        newer["publication_date"] = "August 2026"
        older = archive_fixture("demo-259-c", "259")
        older["publication_date"] = "July 2026"
        self.assertTrue(issue_is_newer(newer, older))
        self.assertFalse(issue_is_newer(older, newer))
    def test_seasonal_ready_issue_wins_over_lower_same_month_detected_issue(self) -> None:
        ready = archive_fixture("rand-57-3", "57")
        ready["issue"] = "3"
        ready["publication_date"] = "Fall 2026"
        detected = archive_fixture("rand-57-2", "57")
        detected["issue"] = "2"
        detected["publication_date"] = "September 2026"
        self.assertFalse(issue_is_newer(detected, ready))
        self.assertEqual("ready", select_display_issue(detected, ready))

    def test_same_issue_ready_archive_is_authority_floor(self) -> None:
        current = archive_fixture("landecon-102-3", "102")
        current["issue"] = "3"
        current["quality"].update(
            roster_authority="crossref-provisional",
            roster_transport="crossref",
            flags=["crossref_provisional_roster"],
        )
        current["articles"][0].update(
            title_en="A complete paper",
            title_cn="完整论文",
            abstract_cn="这是一个完整且语义一致的中文摘要，用于验证同一期的权威来源不得被低权威刷新降级。",
            translation={"status": "complete"},
        )
        archived = copy.deepcopy(current)
        archived["quality"].update(
            roster_authority="official-issue-page",
            roster_transport="official-page-read",
            flags=[],
        )
        self.assertEqual("source_pending", issue_publication_state(current))
        self.assertEqual("ready", issue_publication_state(archived))
        chosen = prefer_ready_archive(current, archived)
        self.assertEqual("ready", chosen["publication_state"])
        self.assertEqual(
            "official-issue-page", chosen["quality"]["roster_authority"]
        )
        self.assertEqual(
            current["articles"][0]["abstract_cn"],
            chosen["articles"][0]["abstract_cn"],
        )

    def test_same_content_ready_archive_survives_stricter_translation_semantics(self) -> None:
        current = archive_fixture("landecon-102-3", "102")
        current["issue"] = "3"
        current["quality"].update(
            roster_authority="crossref-provisional",
            roster_transport="crossref",
            flags=["crossref_provisional_roster"],
        )
        current["articles"][0].update(
            title_en="Exact content",
            title_cn="完全相同",
            abstract_cn="简短译文",
            translation={"status": "complete"},
        )
        archived = copy.deepcopy(current)
        archived["quality"].update(
            roster_authority="official-issue-page",
            roster_transport="official-page-read",
            flags=[],
        )
        with mock.patch(
            "scripts.update_journals.issue_translation_semantics_valid",
            return_value=False,
        ):
            chosen = prefer_ready_archive(current, archived)
            self.assertEqual("ready", chosen["publication_state"])
            self.assertEqual(
                current["articles"][0]["abstract_cn"],
                chosen["articles"][0]["abstract_cn"],
            )

    def test_rfs_collector_preserves_exact_expected_issue(self) -> None:
        config = {"id": "rfs", "collector": "oup",
                  "current_issue_url": "https://academic.oup.com/rfs/issue"}
        with mock.patch("collectors.oup.fetch_current_issue", return_value={}) as fetch:
            collector_for(config, expected_volume="39", expected_issue="11")()
            fetch.assert_called_once_with("rfs", config["current_issue_url"],
                                          expected_volume="39", expected_issue="11")
        with mock.patch("collectors.oup.fetch_current_issue", return_value={}) as fetch:
            collector_for(config)()
            fetch.assert_called_once_with("rfs", config["current_issue_url"])

    def test_official_issue_collector_precedes_rss_metadata_fallback(self) -> None:
        from unittest.mock import patch

        config = {
            "id": "jpe",
            "name": "Journal of Political Economy",
            "collector": "chicago",
            "issn": "0022-3808",
            "current_issue_url": "https://www.journals.uchicago.edu/toc/jpe/current",
            "rss_url": "https://www.journals.uchicago.edu/feed",
            "fallback": "crossref-repec",
        }
        with patch(
            "collectors.chicago.fetch_current_issue",
            return_value={"source": "official-issue-page"},
        ) as official:
            result = collector_for(config)()
        self.assertEqual("official-issue-page", result["source"])
        official.assert_called_once()
        self.assertIsNotNone(fallback_collector_for(config))

    def test_failed_official_rss_can_reach_provisional_crossref_fallback(self) -> None:
        from unittest.mock import patch

        config = {
            "id": "ajae",
            "name": "American Journal of Agricultural Economics",
            "collector": "wiley",
            "issn": "1467-8276",
            "current_issue_url": "https://onlinelibrary.wiley.com/toc/14678276/current",
            "rss_url": "https://onlinelibrary.wiley.com/feed/14678276/most-recent",
            "fallback": "crossref",
        }
        provisional = {"quality": {"flags": ["crossref_provisional_roster"]}}
        with (
            patch(
                "collectors.metadata_fallback.fetch_official_rss_issue",
                side_effect=RuntimeError("official RSS blocked"),
            ) as official_rss,
            patch(
                "collectors.metadata_fallback.fetch_crossref_current_issue",
                return_value=provisional,
            ) as crossref,
        ):
            result = fallback_collector_for(config)()
        self.assertEqual(provisional, result)
        official_rss.assert_called_once()
        crossref.assert_called_once()

    def test_accepts_complete_snapshot(self) -> None:
        self.assertTrue(is_publishable_snapshot(COMPLETE_ISSUE))

    def test_rejects_self_declared_incomplete_roster(self) -> None:
        issue = copy.deepcopy(COMPLETE_ISSUE)
        issue["expected_article_count"] = 3
        self.assertFalse(is_publishable_snapshot(issue))

    def test_rejects_missing_metadata_and_duplicates(self) -> None:
        issue = copy.deepcopy(COMPLETE_ISSUE)
        issue["quality"]["abstract_en_complete"] = 1
        issue["quality"]["duplicate_count"] = 1
        self.assertFalse(is_publishable_snapshot(issue))

    def test_detected_gate_accepts_complete_roster_before_abstracts(self) -> None:
        issue = copy.deepcopy(COMPLETE_ISSUE)
        for article in issue["articles"]:
            article["abstract_en"] = ""
        issue["quality"]["abstract_en_complete"] = 0
        issue["quality"]["translation_complete"] = 0
        self.assertTrue(is_detected_snapshot(issue))
        self.assertFalse(is_publishable_snapshot(issue))

    def test_detected_gate_rejects_untrusted_roster(self) -> None:
        issue = copy.deepcopy(COMPLETE_ISSUE)
        issue["quality"]["order_preserved"] = False
        self.assertFalse(is_detected_snapshot(issue))

    def test_roster_gate_diagnoses_actual_failed_predicates_not_rss_warning(self):
        issue = copy.deepcopy(COMPLETE_ISSUE)
        issue["quality"]["flags"] = [
            "publisher_html_blocked_sciencedirect_rss_fallback",
            "publisher_rss_reverse_order_normalized",
            "official_order_unverified",
        ]
        self.assertEqual([], detected_roster_gate_failures(issue))
        self.assertTrue(is_detected_snapshot(issue))
        issue["quality"]["authors_complete"] = 1
        self.assertEqual(["authors_incomplete"], detected_roster_gate_failures(issue))
        self.assertFalse(is_detected_snapshot(issue))
        issue["quality"]["doi_complete"] = 1
        issue["quality"]["duplicate_count"] = 1
        self.assertEqual(
            ["doi_incomplete", "authors_incomplete", "duplicate_doi"],
            detected_roster_gate_failures(issue),
        )

    def test_roster_gate_reports_exact_count_order_and_provisional_failures(self):
        issue = copy.deepcopy(COMPLETE_ISSUE)
        issue["expected_article_count"] = 3
        issue["quality"]["roster_match"] = False
        issue["quality"]["order_preserved"] = False
        issue["quality"]["flags"] = [
            "crossref_provisional_roster",
            "collector_error:private diagnostic payload",
        ]
        self.assertEqual(
            ["expected_count_mismatch", "roster_match_false", "order_preserved_false",
             "crossref_provisional_roster", "collector_error"],
            detected_roster_gate_failures(issue),
        )
        self.assertFalse(is_detected_snapshot(issue))
        self.assertNotIn("private diagnostic payload", str(detected_roster_gate_failures(issue)))

    def test_collect_one_reports_real_rss_roster_rejection(self):
        previous = archive_fixture("demo-1-1", "1")
        candidate = copy.deepcopy(COMPLETE_ISSUE)
        candidate["quality"]["flags"] = ["publisher_rss_reverse_order_normalized"]
        candidate["quality"]["authors_complete"] = 1
        config = {"id": "demo", "current_issue_url": "https://example.org/current"}
        with (
            mock.patch("scripts.update_journals.read_json", return_value=previous),
            mock.patch("scripts.update_journals.collector_for", return_value=lambda: candidate),
            mock.patch("scripts.update_journals.fallback_collector_for", return_value=None),
            mock.patch("scripts.update_journals.write_json") as write,
        ):
            result, report = collect_one("DEMO", config, translate=False)
        self.assertEqual(previous, result)
        self.assertIn("primary collector failed roster gate: authors_incomplete", report["error"])
        self.assertNotIn("publisher_rss_reverse_order_normalized", report["error"])
        write.assert_not_called()

    def test_detected_gate_diagnostics_preserve_parent94_hold(self):
        for journal, volume in (("jeem", "141"), ("eer", "191")):
            with self.subTest(journal=journal):
                issue = copy.deepcopy(COMPLETE_ISSUE)
                issue.update({"journal_id": journal, "volume": volume, "issue": "C",
                              "issue_id": f"{journal}-{volume}-c"})
                self.assertEqual(["issue_rights_hold"], detected_roster_gate_failures(issue))
                self.assertFalse(is_detected_snapshot(issue))

    def test_exposes_reader_facing_order_verification_level(self) -> None:
        issue = copy.deepcopy(COMPLETE_ISSUE)
        self.assertEqual("official_verified", order_verification_status(issue))
        issue["quality"]["flags"] = ["official_order_override_applied"]
        self.assertEqual("official_verified", order_verification_status(issue))
        issue["quality"]["flags"] = ["official_order_unverified"]
        self.assertEqual("pending_official", order_verification_status(issue))
        issue["quality"]["flags"] = ["crossref_provisional_roster"]
        self.assertEqual("pending_official", order_verification_status(issue))

    def test_source_lag_does_not_replace_previous_snapshot(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        previous = {"issue_id": "demo-10", "articles": []}
        config = {
            "id": "demo",
            "current_issue_url": "https://example.org/current",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("scripts.update_journals.public_issue_path", return_value=Path(directory) / "current.json"),
            patch("scripts.update_journals.read_json", return_value=previous),
            patch(
                "scripts.update_journals.collector_for",
                return_value=lambda: {"volume": "10", "issue": "1"},
            ),
            patch("scripts.update_journals.is_detected_snapshot", return_value=True),
            patch("scripts.update_journals.is_publishable_snapshot", return_value=True),
        ):
            issue, report = collect_one(
                "DEMO",
                config,
                translate=False,
                expected_volume="11",
            )
        self.assertEqual(previous, issue)
        self.assertEqual("preserved_previous", report["result"])
        self.assertIn(SourceLagError.__name__, report["error"])

    def test_partial_translation_does_not_replace_previous_snapshot(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        previous = {"issue_id": "demo-1-1", "articles": []}
        candidate = archive_fixture("demo-2-1", "2")
        candidate["research_article_count"] = 2
        candidate["expected_article_count"] = 2
        candidate["articles"].append(
            {
                "doi": "10.1/second",
                "article_type": "research-article",
            }
        )
        candidate["quality"].update(
            {
                "doi_complete": 2,
                "authors_complete": 2,
                "abstract_en_complete": 2,
                "translation_complete": 1,
            }
        )
        config = {
            "id": "demo",
            "current_issue_url": "https://example.org/current",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "scripts.update_journals.public_issue_path",
                return_value=Path(directory) / "current.json",
            ),
            patch("scripts.update_journals.read_json", return_value=previous),
            patch(
                "scripts.update_journals.collector_for",
                return_value=lambda: copy.deepcopy(candidate),
            ),
            patch("scripts.update_journals.apply_translation_cache", side_effect=lambda issue: issue),
            patch("scripts.update_journals.normalize_issue_content", side_effect=lambda issue: issue),
            patch("scripts.update_journals.validate_issue"),
            patch("scripts.update_journals.is_publishable_snapshot", return_value=True),
            patch("scripts.update_journals.write_detected_snapshot") as write_detected,
            patch("scripts.update_journals.write_json") as write_json,
        ):
            issue, report = collect_one("DEMO", config, translate=False)
        self.assertEqual(previous, issue)
        self.assertEqual("preserved_previous", report["result"])
        self.assertIn("translation incomplete: 1/2", report["error"])
        write_json.assert_not_called()
        self.assertEqual(2, write_detected.call_count)

    def test_incomplete_primary_abstract_is_detected_without_fallback(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        previous = {"issue_id": "demo-1-1", "articles": []}
        candidate = archive_fixture("demo-2-1", "2")
        candidate["articles"][0]["abstract_en"] = ""
        candidate["quality"]["abstract_en_complete"] = 0
        candidate["quality"]["translation_complete"] = 0
        config = {
            "id": "demo",
            "current_issue_url": "https://example.org/current",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "scripts.update_journals.public_issue_path",
                return_value=Path(directory) / "current.json",
            ),
            patch("scripts.update_journals.read_json", return_value=previous),
            patch(
                "scripts.update_journals.collector_for",
                return_value=lambda: copy.deepcopy(candidate),
            ),
            patch("scripts.update_journals.fallback_collector_for") as fallback,
            patch(
                "scripts.update_journals.apply_translation_cache",
                side_effect=lambda issue: issue,
            ),
            patch(
                "scripts.update_journals.normalize_issue_content",
                side_effect=lambda issue: issue,
            ),
            patch("scripts.update_journals.validate_issue"),
            patch("scripts.update_journals.write_detected_snapshot") as detected,
        ):
            issue, report = collect_one("DEMO", config, translate=False)
        self.assertEqual(previous, issue)
        self.assertEqual("preserved_previous", report["result"])
        self.assertIn("publication gate", report["error"])
        fallback.assert_not_called()
        self.assertEqual(2, detected.call_count)

    def test_self_heal_keeps_current_without_false_progress(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        previous = {"issue_id": "demo-1-1", "articles": []}
        detected = archive_fixture("demo-2-1", "2")
        detected["publication_state"] = "enriching"
        detected["articles"][0]["abstract_en"] = ""
        detected["quality"]["abstract_en_complete"] = 0
        detected["quality"]["translation_complete"] = 0
        config = {
            "id": "demo",
            "name": "Demo Journal",
            "collector": "elsevier",
            "issn": "0000-0000",
            "current_issue_url": "https://example.org/issues",
            "issue_url_template": "https://example.org/vol/{volume}/suppl/{issue}",
        }
        with tempfile.TemporaryDirectory() as directory:
            current_path = Path(directory) / "current.json"
            detected_path = Path(directory) / "detected.json"

            def read(path: Path):
                return copy.deepcopy(detected if path == detected_path else previous)

            with (
                patch(
                    "scripts.update_journals.public_issue_path",
                    return_value=current_path,
                ),
                patch(
                    "scripts.update_journals.detected_issue_path",
                    return_value=detected_path,
                ),
                patch("scripts.update_journals.read_json", side_effect=read),
                patch(
                    "scripts.update_journals.enrich_detected_issue",
                    return_value=copy.deepcopy(detected),
                ) as enrich,
                patch(
                    "scripts.update_journals.apply_translation_cache",
                    side_effect=lambda issue: issue,
                ),
                patch(
                    "scripts.update_journals.normalize_issue_content",
                    side_effect=lambda issue: issue,
                ),
                patch("scripts.update_journals.validate_issue"),
                patch("scripts.update_journals.write_detected_snapshot"),
            ):
                issue, report = collect_one(
                    "DEMO",
                    config,
                    translate=False,
                    enrich_detected=True,
                )
        self.assertEqual(previous, issue)
        self.assertEqual("self_heal_no_change", report["result"])
        self.assertEqual(0, report["abstracts"])
        enrich.assert_called_once()

    def test_translation_only_self_heal_skips_publisher_enrichment(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        previous = {"issue_id": "demo-1-1", "articles": []}
        detected = archive_fixture("demo-2-1", "2")
        detected["publication_state"] = "enriching"
        detected["quality"]["translation_complete"] = 0
        detected["articles"][0]["title_cn"] = ""
        detected["articles"][0]["abstract_cn"] = ""
        config = {
            "id": "demo",
            "name": "Demo Journal",
            "collector": "elsevier",
            "issn": "0000-0000",
            "current_issue_url": "https://example.org/issues",
        }
        with tempfile.TemporaryDirectory() as directory:
            current_path = Path(directory) / "current.json"
            detected_path = Path(directory) / "detected.json"

            def read(path: Path):
                return copy.deepcopy(detected if path == detected_path else previous)

            with (
                patch("scripts.update_journals.public_issue_path", return_value=current_path),
                patch("scripts.update_journals.detected_issue_path", return_value=detected_path),
                patch("scripts.update_journals.read_json", side_effect=read),
                patch("scripts.update_journals.enrich_detected_issue") as enrich,
                patch("scripts.update_journals.apply_translation_cache", side_effect=lambda issue: issue),
                patch("scripts.update_journals.normalize_issue_content", side_effect=lambda issue: issue),
                patch("scripts.update_journals.validate_issue"),
                patch("scripts.update_journals.write_detected_snapshot"),
            ):
                _issue, report = collect_one(
                    "DEMO", config, translate=False, enrich_detected=True
                )
        enrich.assert_not_called()
        self.assertEqual("translation-only", report["transport"])

    def test_self_heal_reports_newly_recovered_abstract(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        previous = {"issue_id": "demo-1-1", "articles": []}
        detected = archive_fixture("demo-2-1", "2")
        detected["publication_state"] = "enriching"
        detected["articles"][0]["abstract_en"] = ""
        detected["quality"]["abstract_en_complete"] = 0
        detected["quality"]["translation_complete"] = 0
        progressed = copy.deepcopy(detected)
        progressed["articles"][0]["abstract_en"] = "Recovered abstract."
        progressed["quality"]["abstract_en_complete"] = 1
        config = {
            "id": "demo",
            "name": "Demo Journal",
            "collector": "elsevier",
            "issn": "0000-0000",
            "current_issue_url": "https://example.org/issues",
            "issue_url_template": "https://example.org/vol/{volume}/suppl/{issue}",
        }
        with tempfile.TemporaryDirectory() as directory:
            current_path = Path(directory) / "current.json"
            detected_path = Path(directory) / "detected.json"

            def read(path: Path):
                return copy.deepcopy(detected if path == detected_path else previous)

            with (
                patch(
                    "scripts.update_journals.public_issue_path",
                    return_value=current_path,
                ),
                patch(
                    "scripts.update_journals.detected_issue_path",
                    return_value=detected_path,
                ),
                patch("scripts.update_journals.read_json", side_effect=read),
                patch(
                    "scripts.update_journals.enrich_detected_issue",
                    return_value=progressed,
                ),
                patch(
                    "scripts.update_journals.apply_translation_cache",
                    side_effect=lambda issue: issue,
                ),
                patch(
                    "scripts.update_journals.normalize_issue_content",
                    side_effect=lambda issue: issue,
                ),
                patch("scripts.update_journals.validate_issue"),
                patch("scripts.update_journals.write_detected_snapshot"),
            ):
                issue, report = collect_one(
                    "DEMO",
                    config,
                    translate=False,
                    enrich_detected=True,
                )
        self.assertEqual(previous, issue)
        self.assertEqual("detected_progress", report["result"])
        self.assertEqual(1, report["abstracts"])

    def test_archive_preserves_old_issue_and_builds_index(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        old_issue = archive_fixture("demo-1-1", "1")
        new_issue = archive_fixture("demo-2-1", "2")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old_path = archive_issue(old_issue, api_root=root)
            new_path = archive_issue(new_issue, api_root=root)
            self.assertTrue(old_path and old_path.exists())
            self.assertTrue(new_path and new_path.exists())
            write_archive_index(
                "demo",
                "Demo Journal",
                updated_at="2026-07-28T00:00:00+00:00",
                api_root=root,
            )
            index = json.loads(
                (root / "journals" / "demo" / "issues" / "index.json").read_text(
                    encoding="utf-8"
                )
            )
        self.assertEqual(2, index["issue_count"])
        self.assertEqual(["demo-2-1", "demo-1-1"], [item["issue_id"] for item in index["issues"]])

    def test_archive_index_rebuild_preserves_unchanged_timestamp(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive_issue(archive_fixture("demo-1-1", "1"), api_root=root)
            index_path = root / "journals" / "demo" / "issues" / "index.json"
            write_archive_index(
                "demo", "Demo Journal",
                updated_at="2026-10-21T00:00:00+00:00", api_root=root,
            )
            unchanged_bytes = index_path.read_bytes()

            write_archive_index(
                "demo", "Demo Journal",
                updated_at="2026-10-22T00:00:00+00:00", api_root=root,
            )
            self.assertEqual(unchanged_bytes, index_path.read_bytes())
            self.assertEqual(
                "2026-10-21T00:00:00+00:00",
                json.loads(index_path.read_text(encoding="utf-8"))["updated_at"],
            )

            archive_issue(archive_fixture("demo-2-1", "2"), api_root=root)
            write_archive_index(
                "demo", "Demo Journal",
                updated_at="2026-10-23T00:00:00+00:00", api_root=root,
            )
            changed = json.loads(index_path.read_text(encoding="utf-8"))
            self.assertEqual(2, changed["issue_count"])
            self.assertEqual("2026-10-23T00:00:00+00:00", changed["updated_at"])

    def test_archive_index_sorts_real_months_and_restores_issue_numbers(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        fixtures = []
        for issue_id, volume, number, publication_date in (
            ("demo-93-6", "93", "6", "November 2025"),
            ("demo-94-3", "94", "3", "May 2026"),
            ("demo-94-4", "94", "4", "July 2026"),
        ):
            issue = archive_fixture(issue_id, volume)
            issue["issue"] = number
            issue["publication_date"] = publication_date
            issue["issue_label"] = f"Vol. {volume}"
            fixtures.append(issue)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for issue in fixtures:
                archive_issue(issue, api_root=root)
            write_archive_index(
                "demo",
                "Demo Journal",
                updated_at="2026-07-31T00:00:00+00:00",
                api_root=root,
            )
            index = json.loads(
                (root / "journals" / "demo" / "issues" / "index.json").read_text(
                    encoding="utf-8"
                )
            )
        self.assertEqual(
            ["demo-94-4", "demo-94-3", "demo-93-6"],
            [item["issue_id"] for item in index["issues"]],
        )
        self.assertEqual(
            ["Vol. 94 · No. 4", "Vol. 94 · No. 3", "Vol. 93 · No. 6"],
            [item["issue_label"] for item in index["issues"]],
        )
    def test_archive_index_sorts_seasonal_labels_with_issue_number_tiebreak(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        fixtures = []
        for issue_id, number, publication_date in (
            ("demo-57-1", "1", "Spring 2026"),
            ("demo-57-2", "2", "March 2026"),
            ("demo-57-3", "3", "Fall 2026"),
        ):
            issue = archive_fixture(issue_id, "57")
            issue["issue"] = number
            issue["publication_date"] = publication_date
            issue["publication_state"] = "ready"
            issue["source_status"] = "official_verified"
            fixtures.append(issue)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for issue in fixtures:
                archive_issue(issue, api_root=root)
            write_archive_index(
                "demo",
                "Demo Journal",
                updated_at="2026-09-18T00:00:00+00:00",
                api_root=root,
            )
            index = json.loads(
                (root / "journals" / "demo" / "issues" / "index.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(
            ["demo-57-3", "demo-57-2", "demo-57-1"],
            [item["issue_id"] for item in index["issues"]],
        )

    def test_archive_is_immutable_and_rejects_unsafe_ids(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        issue = archive_fixture("demo-1-1", "1")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = archive_issue(issue, api_root=root)
            changed = copy.deepcopy(issue)
            changed["publication_date"] = "changed"
            archive_issue(changed, api_root=root)
            stored = json.loads(path.read_text(encoding="utf-8"))
            unsafe = copy.deepcopy(issue)
            unsafe["issue_id"] = "../escape"
            rejected = archive_issue(unsafe, api_root=root)
        self.assertNotIn("publication_date", stored)
        self.assertIsNone(rejected)

    def test_provisional_archive_can_only_upgrade_to_verified_ready(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        provisional = archive_fixture("demo-1-1", "1")
        provisional["quality"].update(
            roster_authority="crossref-provisional",
            roster_transport="crossref",
            flags=["crossref_provisional_roster"],
        )
        verified = copy.deepcopy(provisional)
        verified["quality"].update(
            roster_authority="official-issue-page",
            roster_transport="official-issue-page",
            flags=[],
        )
        verified["articles"][0]["abstract_en"] = "Official reconciled abstract."

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = archive_issue(provisional, api_root=root)
            archive_issue(verified, api_root=root, replace_non_ready=True)
            promoted = json.loads(path.read_text(encoding="utf-8"))

            attempted_downgrade = copy.deepcopy(provisional)
            attempted_downgrade["articles"][0]["abstract_en"] = "Downgraded."
            archive_issue(
                attempted_downgrade,
                api_root=root,
                replace_non_ready=True,
            )
            preserved = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual("official_verified", promoted["source_status"])
        self.assertEqual("ready", promoted["publication_state"])
        self.assertEqual("Official reconciled abstract.", preserved["articles"][0]["abstract_en"])
        self.assertEqual("ready", preserved["publication_state"])

    def test_untranslated_snapshot_is_not_archived(self) -> None:
        import tempfile
        from pathlib import Path

        issue = archive_fixture("demo-1-1", "1")
        issue["quality"]["translation_complete"] = 0
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(archive_issue(issue, api_root=Path(directory)))

    def test_search_indexes_cover_latest_and_history_without_page_embedding(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        old_issue = archive_fixture("demo-1-1", "1")
        new_issue = archive_fixture("demo-2-1", "2")
        for issue, title in (
            (old_issue, "Old China Study"),
            (new_issue, "New Study"),
        ):
            issue["publication_date"] = f"202{issue['volume']}-01"
            issue["quality"].update(
                roster_authority="official-issue-page",
                roster_transport="official-issue-page",
                flags=[],
            )
            issue["articles"][0].update(
                {
                    "paper_id": f"paper-{issue['volume']}",
                    "sequence": 1,
                    "title_en": title,
                    "title_cn": "测试论文",
                    "authors": ["Test Author"],
                    "abstract_en": "Evidence from China." if issue is old_issue else "Evidence from Chinese firms.",
                    "abstract_cn": "摘要",
                    "source_url": "https://example.org/paper",
                }
            )
        config = {
            "DEMO": {
                "id": "demo",
                "short_name": "DEMO",
                "name": "Demo Journal",
                "field": "general",
                "tier": "A",
                "enabled": True,
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive_issue(old_issue, api_root=root)
            archive_issue(new_issue, api_root=root)
            write_search_indexes(
                config,
                {"DEMO": new_issue},
                updated_at="2026-07-28T00:00:00+00:00",
                api_root=root,
            )
            latest = json.loads((root / "search" / "latest.json").read_text(encoding="utf-8"))
            history = json.loads((root / "search" / "all.json").read_text(encoding="utf-8"))
            manifest = json.loads((root / "search" / "index.json").read_text(encoding="utf-8"))
            china = json.loads((root / "search" / "china-latest.json").read_text(encoding="utf-8"))
            year_2021 = json.loads((root / "search" / "years" / "2021.json").read_text(encoding="utf-8"))
            year_2022 = json.loads((root / "search" / "years" / "2022.json").read_text(encoding="utf-8"))
        self.assertEqual(1, latest["record_count"])
        self.assertEqual(2, history["record_count"])
        self.assertEqual(2, manifest["issue_count"])
        old_record = next(record for record in history["records"] if record["issue_id"] == "demo-1-1")
        self.assertEqual("1", old_record["volume"])
        self.assertEqual("1", old_record["issue"])
        self.assertTrue(old_record["china_related"])
        self.assertEqual("complete", old_record["content_status"])
        self.assertEqual("official_verified", old_record["source_status"])
        self.assertEqual("ready", old_record["publication_state"])
        self.assertEqual(1, china["record_count"])
        self.assertEqual("demo-2-1", china["records"][0]["issue_id"])
        self.assertEqual(1, year_2021["record_count"])
        self.assertEqual(1, year_2022["record_count"])
        self.assertEqual("2021", str(year_2021["year"]))
        self.assertEqual(2, len(manifest["years"]))
        self.assertEqual(2022, manifest["years"][0]["year"])
        self.assertEqual(2021, manifest["years"][1]["year"])
        self.assertEqual(
            "/journals/api/v1/search/china-latest.json",
            manifest["china_latest_url"],
        )
        self.assertIn("years/2021.json", manifest["years"][1]["url"])


    def test_stale_translation_cache_is_not_applied_to_revised_source(self) -> None:
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from scripts.translate_issue import _source_hash

        old_article = {
            "title_en": "Policy effects in 2025",
            "abstract_en": "The original 2025 abstract reports one policy effect.",
        }
        stale_translation = {
            "title_cn": "2025年政策效应",
            "abstract_cn": "原始2025年摘要报告了一项政策效应，并完整说明研究背景与主要结论。",
            "source_hash": _source_hash(old_article),
            "translation": {"provider": "test"},
        }
        issue = {
            "journal_id": "demo",
            "research_article_count": 1,
            "articles": [
                {
                    "doi": "10.1/demo",
                    "article_type": "research-article",
                    "title_en": "Policy effects in 2026",
                    "title_cn": stale_translation["title_cn"],
                    "abstract_en": "The revised 2026 abstract reports two policy effects.",
                    "abstract_cn": stale_translation["abstract_cn"],
                    "quality_flags": [],
                    "translation": {"status": "complete"},
                }
            ],
            "quality": {"flags": [], "translation_complete": 1},
        }

        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "demo.json"
            cache_path.write_text(
                json.dumps({"10.1/demo": stale_translation}, ensure_ascii=False),
                encoding="utf-8",
            )
            with patch("scripts.update_journals.TRANSLATION_CACHE", Path(directory)):
                result = apply_translation_cache(issue)

        article = result["articles"][0]
        self.assertEqual("", article["title_cn"])
        self.assertEqual("", article["abstract_cn"])
        self.assertEqual("missing", article["translation"]["status"])
        self.assertEqual(0, result["quality"]["translation_complete"])
        self.assertIn("translation_incomplete", result["quality"]["flags"])

    def test_incomplete_refresh_updates_only_safe_issue_audit_metadata(self) -> None:
        previous = {
            "issue_id": "demo-1-c",
            "articles": [{"doi": "10.1/demo", "abstract_cn": "已审核译文"}],
            "content_counts": {"publishable_items": 1, "corrections": 0},
            "quality": {
                "content_counts": {"publishable_items": 1, "corrections": 0},
                "excluded_items": [],
                "official_item_count": 1,
            },
        }
        candidate = {
            "issue_id": "demo-1-c",
            "articles": [{"doi": "10.1/demo", "abstract_cn": ""}],
            "content_counts": {
                "publishable_items": 1,
                "corrections": 1,
                "editorial_material": 1,
            },
            "quality": {
                "content_counts": {
                    "publishable_items": 1,
                    "corrections": 1,
                    "editorial_material": 1,
                },
                "excluded_items": [
                    {"article_type": "correction", "title_en": "Corrigendum"},
                    {"article_type": "editorial", "title_en": "Editorial Board"},
                ],
                "official_item_count": 3,
            },
        }

        result = merge_issue_audit_metadata(previous, candidate)

        self.assertEqual("已审核译文", result["articles"][0]["abstract_cn"])
        self.assertEqual(1, result["content_counts"]["corrections"])
        self.assertEqual(1, result["quality"]["content_counts"]["corrections"])
        self.assertEqual(2, len(result["quality"]["excluded_items"]))
        self.assertEqual(3, result["quality"]["official_item_count"])


    def test_refresh_elsevier_abstracts_replaces_fallback_but_keeps_roster(self) -> None:
        from unittest.mock import patch

        from scripts.update_journals import refresh_elsevier_abstracts

        issue = {
            "issue_id": "demo-188-c",
            "articles": [
                {
                    "doi": "10.1016/j.demo.2026.010",
                    "title_en": "Existing paper",
                    "abstract_en": "OpenAlex fallback abstract.",
                    "source_url": "https://www.sciencedirect.com/science/article/pii/S0100000000000001",
                    "sources": {"abstract_en": "openalex"},
                }
            ],
            "quality": {"abstract_en_complete": 1, "flags": []},
        }
        config = {"collector": "elsevier", "id": "demo"}
        with patch(
            "collectors.metadata_fallback._elsevier_lookup"
        ) as lookup:
            lookup.return_value = {
                "abstract": "Publisher supplied abstract.",
                "teaser": "",
                "source": "elsevier-article-metadata",
                "status": "success_full_abstract",
                "attempts": [],
                "rate_limit": {"limit": 20000, "remaining": 19500},
            }
            result = refresh_elsevier_abstracts(issue, config)
        article = result["articles"][0]
        self.assertEqual("Publisher supplied abstract.", article["abstract_en"])
        self.assertEqual(
            "elsevier-article-metadata", article["sources"]["abstract_en"]
        )
        self.assertEqual(
            {"limit": 20000, "remaining": 19500},
            article["sources"]["abstract_lookup"]["rate_limit"],
        )
        self.assertEqual("demo-188-c", result["issue_id"])
        lookup.assert_called_once()

    def test_refresh_elsevier_abstracts_keeps_existing_on_failure(self) -> None:
        from unittest.mock import patch

        from scripts.update_journals import refresh_elsevier_abstracts

        issue = {
            "issue_id": "demo-188-c",
            "articles": [
                {
                    "doi": "10.1016/j.demo.2026.010",
                    "title_en": "Existing paper",
                    "abstract_en": "Previously recovered abstract.",
                    "source_url": "https://www.sciencedirect.com/science/article/pii/S0100000000000001",
                    "sources": {"abstract_en": "openalex"},
                }
            ],
            "quality": {"abstract_en_complete": 1, "flags": []},
        }
        config = {"collector": "elsevier", "id": "demo"}
        with patch(
            "collectors.metadata_fallback._elsevier_lookup"
        ) as lookup:
            lookup.return_value = {
                "abstract": "",
                "teaser": "A teaser must never pass as the abstract.",
                "source": "",
                "status": "success_teaser_only",
                "attempts": [],
            }
            result = refresh_elsevier_abstracts(issue, config)
        article = result["articles"][0]
        self.assertEqual("Previously recovered abstract.", article["abstract_en"])
        self.assertEqual("openalex", article["sources"]["abstract_en"])

    def test_refresh_elsevier_abstracts_ignores_non_elsevier(self) -> None:
        from unittest.mock import patch

        from scripts.update_journals import refresh_elsevier_abstracts

        issue = {
            "issue_id": "other-1-c",
            "articles": [
                {
                    "doi": "10.1111/j.other.2026.010",
                    "title_en": "Other",
                    "abstract_en": "Abstract.",
                    "source_url": "https://example.org/article/1",
                    "sources": {"abstract_en": "crossref"},
                }
            ],
            "quality": {"abstract_en_complete": 1, "flags": []},
        }
        config = {"collector": "wiley", "id": "other"}
        with patch("collectors.metadata_fallback._elsevier_lookup") as lookup:
            result = refresh_elsevier_abstracts(issue, config)
        self.assertEqual("Abstract.", result["articles"][0]["abstract_en"])
        lookup.assert_not_called()



class LatestIssuePreferenceTests(unittest.TestCase):
    def test_archive_newer_than_current_becomes_latest(self) -> None:
        import tempfile
        from pathlib import Path

        from scripts.update_journals import load_available_issues

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            issues_dir = root / "journals" / "jeea" / "issues"
            issues_dir.mkdir(parents=True)
            current = {
                "schema_version": "1.0",
                "journal_id": "jeea",
                "journal_name": "Journal of the European Economic Association",
                "issue_id": "jeea-24-3",
                "volume": "24",
                "issue": "3",
                "issue_label": "Vol. 24 No. 3",
                "publication_date": "June 2026",
                "publication_state": "ready",
                "status": "ready",
                "research_article_count": 1,
                "articles": [
                    {
                        "paper_id": "doi:10.1/x",
                        "sequence": 1,
                        "article_type": "research",
                        "title_en": "T",
                        "title_cn": "题",
                        "authors": ["A"],
                        "abstract_en": "Abstract text that is long enough to pass validation for the publication gate.",
                        "abstract_cn": "摘要文本足够长以通过发布门槛的校验。",
                        "doi": "10.1/x",
                        "source_url": "https://doi.org/10.1/x",
                        "sources": {"roster": "test"},
                    }
                ],
                "quality": {
                    "translation_complete": 1,
                    "content_counts": {"publishable_items": 1, "observed_items": 1, "official_items": 1},
                    "roster_authority": "official-issue-page",
                    "roster_transport": "official-issue-page",
                },
            }
            archived = dict(current)
            archived["issue_id"] = "jeea-24-4"
            archived["volume"] = "24"
            archived["issue"] = "4"
            archived["publication_date"] = "August 2026"
            (issues_dir / "current.json").write_text(
                json.dumps(current, ensure_ascii=False), encoding="utf-8"
            )
            (issues_dir / "jeea-24-4.json").write_text(
                json.dumps(archived, ensure_ascii=False), encoding="utf-8"
            )
            configs = {
                "JEEA": {
                    "id": "jeea",
                    "name": "Journal of the European Economic Association",
                    "enabled": True,
                }
            }
            with (
                mock.patch("scripts.update_journals.PUBLIC_API", root),
                mock.patch("scripts.update_journals.normalize_issue_content", side_effect=lambda x: x),
                mock.patch("scripts.update_journals.validate_issue", return_value=None),
                mock.patch("scripts.update_journals.is_publishable_snapshot", return_value=True),
            ):
                available = load_available_issues(configs, {})
            self.assertEqual("jeea-24-4", available["JEEA"]["issue_id"])
            # current.json is refreshed to the newest archive
            refreshed = json.loads(
                (issues_dir / "current.json").read_text(encoding="utf-8")
            )
            self.assertEqual("jeea-24-4", refreshed["issue_id"])

    def test_current_newer_than_archive_stays(self) -> None:
        import tempfile
        from pathlib import Path

        from scripts.update_journals import load_available_issues

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            issues_dir = root / "journals" / "jep" / "issues"
            issues_dir.mkdir(parents=True)
            current = {
                "schema_version": "1.0",
                "journal_id": "jep",
                "journal_name": "JEP",
                "issue_id": "jep-40-3",
                "volume": "40",
                "issue": "3",
                "issue_label": "Vol. 40 No. 3",
                "publication_date": "Summer 2026",
                "publication_state": "ready",
                "status": "ready",
                "research_article_count": 1,
                "articles": [
                    {
                        "paper_id": "doi:10.2/x",
                        "sequence": 1,
                        "article_type": "research",
                        "title_en": "T",
                        "title_cn": "题",
                        "authors": ["A"],
                        "abstract_en": "Abstract text that is long enough to pass validation for the publication gate.",
                        "abstract_cn": "摘要文本足够长以通过发布门槛的校验。",
                        "doi": "10.2/x",
                        "source_url": "https://doi.org/10.2/x",
                        "sources": {"roster": "test"},
                    }
                ],
                "quality": {
                    "translation_complete": 1,
                    "content_counts": {"publishable_items": 1, "observed_items": 1, "official_items": 1},
                    "roster_authority": "crossref",
                    "roster_transport": "crossref",
                },
            }
            older_archive = dict(current)
            older_archive["issue_id"] = "jep-40-2"
            older_archive["issue"] = "2"
            older_archive["publication_date"] = "May 2026"
            # Also ensure an unparseable current label ("Summer 2026") is not
            # outranked by an older parseable archive.
            current["publication_date"] = "Summer 2026"
            (issues_dir / "current.json").write_text(
                json.dumps(current, ensure_ascii=False), encoding="utf-8"
            )
            (issues_dir / "jep-40-2.json").write_text(
                json.dumps(older_archive, ensure_ascii=False), encoding="utf-8"
            )
            configs = {
                "JEP": {
                    "id": "jep",
                    "name": "JEP",
                    "enabled": True,
                }
            }
            with (
                mock.patch("scripts.update_journals.PUBLIC_API", root),
                mock.patch("scripts.update_journals.normalize_issue_content", side_effect=lambda x: x),
                mock.patch("scripts.update_journals.validate_issue", return_value=None),
            ):
                available = load_available_issues(configs, {})
            self.assertEqual("jep-40-3", available["JEP"]["issue_id"])

    def test_seasonal_newer_archive_replaces_stale_current(self) -> None:
        import tempfile
        from pathlib import Path

        from scripts.update_journals import load_available_issues

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            issues_dir = root / "journals" / "rand" / "issues"
            issues_dir.mkdir(parents=True)

            current = archive_fixture("rand-57-2", "57")
            current.update(
                {
                    "journal_id": "rand",
                    "journal_name": "RAND Journal of Economics",
                    "issue": "2",
                    "publication_date": "September 2026",
                    "publication_state": "ready",
                    "source_status": "publisher_verified",
                }
            )
            current["quality"].update(
                {
                    "roster_authority": "repec-publisher-supplied",
                    "roster_transport": "repec-serial-page",
                }
            )
            archived = copy.deepcopy(current)
            archived.update(
                {
                    "issue_id": "rand-57-3",
                    "issue": "3",
                    "publication_date": "Fall 2026",
                    "source_status": "publisher_verified",
                }
            )
            (issues_dir / "current.json").write_text(
                json.dumps(current, ensure_ascii=False), encoding="utf-8"
            )
            (issues_dir / "rand-57-3.json").write_text(
                json.dumps(archived, ensure_ascii=False), encoding="utf-8"
            )

            configs = {
                "RAND": {
                    "id": "rand",
                    "name": "RAND Journal of Economics",
                    "enabled": True,
                }
            }
            with (
                mock.patch("scripts.update_journals.PUBLIC_API", root),
                mock.patch("scripts.update_journals.normalize_issue_content", side_effect=lambda x: x),
                mock.patch("scripts.update_journals.validate_issue", return_value=None),
                mock.patch("scripts.update_journals.is_publishable_snapshot", return_value=True),
            ):
                available = load_available_issues(configs, {})

            self.assertEqual("rand-57-3", available["RAND"]["issue_id"])
            refreshed = json.loads(
                (issues_dir / "current.json").read_text(encoding="utf-8")
            )
            self.assertEqual("rand-57-3", refreshed["issue_id"])

    def test_new_journal_without_current_uses_newest_archive(self) -> None:
        import tempfile
        from pathlib import Path

        from scripts.update_journals import load_available_issues

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            issues_dir = root / "journals" / "jhe" / "issues"
            issues_dir.mkdir(parents=True)
            archive = {
                "schema_version": "1.0",
                "journal_id": "jhe",
                "journal_name": "JHE",
                "issue_id": "jhe-108-c",
                "volume": "108",
                "issue": "C",
                "issue_label": "Vol. 108",
                "publication_date": "July 2026",
                "publication_state": "ready",
                "status": "ready",
                "expected_article_count": 1,
                "research_article_count": 1,
                "articles": [
                    {
                        "paper_id": "doi:10.3/x",
                        "sequence": 1,
                        "article_type": "research",
                        "title_en": "Health",
                        "title_cn": "健康",
                        "authors": ["A"],
                        "abstract_en": "Abstract text that is long enough to pass validation for the publication gate.",
                        "abstract_cn": "摘要文本足够长以通过发布门槛的校验。",
                        "doi": "10.3/x",
                        "source_url": "https://doi.org/10.3/x",
                        "sources": {"roster": "test"},
                    }
                ],
                "quality": {
                    "translation_complete": 1,
                    "content_counts": {"publishable_items": 1, "observed_items": 1, "official_items": 1},
                    "roster_authority": "repec-serial-page",
                    "roster_transport": "repec-serial-page",
                    "roster_match": True,
                    "order_preserved": True,
                    "doi_complete": 1,
                    "authors_complete": 1,
                    "duplicate_count": 0,
                    "flags": [],
                },
            }
            (issues_dir / "jhe-108-c.json").write_text(
                json.dumps(archive, ensure_ascii=False), encoding="utf-8"
            )
            configs = {
                "JHE": {
                    "id": "jhe",
                    "name": "JHE",
                    "enabled": True,
                }
            }
            with (
                mock.patch("scripts.update_journals.PUBLIC_API", root),
                mock.patch("scripts.update_journals.normalize_issue_content", side_effect=lambda x: x),
                mock.patch("scripts.update_journals.validate_issue", return_value=None),
            ):
                available = load_available_issues(configs, {})
            self.assertEqual("jhe-108-c", available["JHE"]["issue_id"])
            written = json.loads(
                (issues_dir / "current.json").read_text(encoding="utf-8")
            )
            self.assertEqual("jhe-108-c", written["issue_id"])

    def test_update_exit_code_allows_failed_but_archived_journal(self) -> None:
        from scripts.update_journals import _update_exit_code

        reports = [
            {"journal": "ENERGY", "journal_id": "energy", "result": "failed"},
            {"journal": "JHE", "journal_id": "jhe", "result": "updated"},
        ]
        # ENERGY failed live collection but archive fallback made it available.
        self.assertEqual(
            0,
            _update_exit_code(reports, {"ENERGY": {}, "JHE": {}}),
        )
        # A failed journal with no data still fails the run.
        self.assertEqual(
            1,
            _update_exit_code(reports, {"JHE": {}}),
        )





class CrossrefAbstractLabelRecoveryTests(unittest.TestCase):
    def source(self, abstract, *, provider="crossref", title="QJE guaranteed income"):
        return {
            "issue_id": "qje-141-4", "journal_id": "qje",
            "research_article_count": 1,
            "articles": [{
                "doi": "10.1093/qje/qjag042",
                "title_en": title, "abstract_en": abstract,
                "abstract_cn": "", "title_cn": "",
                "sources": {"abstract_en": provider},
                "translation": {"status": "missing"},
                "quality_flags": ["title_cn_missing", "abstract_cn_missing"],
                "authors": ["Researcher"],
            }],
            "quality": {"flags": [], "abstract_en_complete": 1},
        }

    def baseline(self):
        old = self.source("A fully validated abstract with 4.2 percentage points and 1–2 hours.")
        a = old["articles"][0]
        a["title_cn"] = "已验证的中文标题"
        a["abstract_cn"] = "已验证的中文摘要含4.2个百分点和1至2小时。"
        a["translation"] = {"status": "complete", "source_hash": "existing-sha"}
        return old

    def test_exact_crossref_display_heading_reuses_unchanged_verified_content(self):
        old = self.baseline()
        fresh = self.source("Abstract " + old["articles"][0]["abstract_en"])
        result = preserve_existing_content(fresh, old)["articles"][0]
        self.assertEqual(old["articles"][0]["abstract_en"], result["abstract_en"])
        self.assertEqual(old["articles"][0]["abstract_cn"], result["abstract_cn"])
        self.assertEqual("complete", result["translation"]["status"])

    def test_real_abstract_change_remains_fail_closed(self):
        old = self.baseline()
        fresh = self.source("Abstract A fully validated abstract with 5.2 percentage points and 1–2 hours.")
        result = preserve_existing_content(fresh, old)["articles"][0]
        self.assertNotEqual(old["articles"][0]["abstract_en"], result["abstract_en"])
        self.assertFalse(result["abstract_cn"])
        self.assertNotEqual("complete", result["translation"]["status"])

    def test_changed_title_never_reuses_prior_translation(self):
        old = self.baseline()
        fresh = self.source(
            "Abstract " + old["articles"][0]["abstract_en"],
            title="Different paper",
        )
        result = preserve_existing_content(fresh, old)["articles"][0]
        self.assertFalse(result["abstract_cn"])
        self.assertNotEqual("complete", result["translation"]["status"])

    def test_cache_diagnostic_reports_only_metadata_and_preserves_gate(self):
        import io
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path

        issue = self.source(
            "A full source paragraph with 4.2 percentage points in QJE."
        )
        doi = issue["articles"][0]["doi"]
        entry = {
            "title_cn": "严格验证的中文标题",
            "abstract_cn": "严格验证的中文摘要。",
            "source_hash": "different-source-sha256",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "qje.json"
            path.write_text(json.dumps({doi: entry}), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = apply_translation_cache(issue, cache_path=path)
            line = buf.getvalue()
        self.assertIn("reason=source_hash_mismatch", line)
        self.assertIn(doi, line)
        self.assertIn("cached_sha256=different-source-sha256", line)
        self.assertNotIn("严格验证的中文摘要", line)
        self.assertNotIn("A full source paragraph", line)
        self.assertFalse(result["articles"][0]["abstract_cn"])
        self.assertEqual(0, result["quality"]["translation_complete"])

    def test_cache_diagnostic_missing_does_not_invent_translation(self):
        import io
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path

        issue = self.source("A sufficiently complete research abstract.")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "qje.json"
            path.write_text("{}", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = apply_translation_cache(issue, cache_path=path)
        self.assertIn("[translation-cache] missing", buf.getvalue())
        self.assertEqual(0, result["quality"]["translation_complete"])

    def test_existing_label_cleanup_is_source_agnostic_if_bytes_identical(self):
        old = self.baseline()
        fresh = self.source(
            "Abstract " + old["articles"][0]["abstract_en"],
            provider="publisher-api",
        )
        result = preserve_existing_content(fresh, old)["articles"][0]
        self.assertEqual(old["articles"][0]["abstract_en"], result["abstract_en"])
        self.assertEqual(old["articles"][0]["abstract_cn"], result["abstract_cn"])


if __name__ == "__main__":
    unittest.main()

