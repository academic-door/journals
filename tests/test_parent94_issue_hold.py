"""Synthetic Parent #94 hold and public-projection quarantine regressions."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collectors.issue_rights_hold import HELD, IssueRightsHold, rights_hold_reason
from collectors.elsevier import fetch_current_issue, fetch_elsevier_repec_history_issue
from collectors.metadata_fallback import fetch_elsevier_issue_via_search, enrich_missing_metadata
from scripts.translate_issue import translate_missing
from scripts.update_journals import publication_hold_reason, collector_for, fallback_collector_for, collect_one, is_archivable_snapshot, is_detected_snapshot
from scripts.quarantine_b8_public_content import contain_parent94, PARENT94_HELD_DOIS


class Parent94HoldTests(unittest.TestCase):
    def test_exact_holds_and_unknown_identity(self):
        for j, v in HELD.items():
            self.assertTrue(publication_hold_reason({"journal_id": j, "volume": v}))
            self.assertTrue(rights_hold_reason({"journal_id": j}))
            self.assertTrue(rights_hold_reason({"issue_id": f"{j}-{v}-c"}))
            self.assertFalse(rights_hold_reason({"journal_id": j, "volume": str(int(v)-1)}))
            self.assertFalse(is_archivable_snapshot({"journal_id": j, "issue_id": f"{j}-{v}-c"}))
            self.assertFalse(is_detected_snapshot({"journal_id": j, "issue_id": f"{j}-{v}-c"}))
            self.assertFalse(rights_hold_reason({"journal_id": "unrelated", "volume": v}))

    def test_preflight_no_collect_no_fallback_no_provider(self):
        for j, v in HELD.items():
            with self.subTest(journal=j):
                config = {"id": j, "current_issue_url": "https://example.org"}
                with patch("scripts.update_journals.read_json", return_value=None), patch("scripts.update_journals.collector_for") as collect, patch("scripts.update_journals.translate_missing") as translate:
                    _, report = collect_one(j.upper(), config, translate=True, expected_volume=v)
                    self.assertIn("SOURCE_RIGHTS_UNVERIFIED", report["error"])
                    collect.assert_not_called()
                    translate.assert_not_called()
                for fn in (collector_for, fallback_collector_for):
                    with self.assertRaises(IssueRightsHold):
                        fn(config)
                with self.assertRaises(IssueRightsHold):
                    translate_missing({"journal_id": j, "volume": v}, Path("never-read.json"))
                with self.assertRaises(IssueRightsHold):
                    enrich_missing_metadata({"journal_id": j, "volume": v})

    def test_direct_elsevier_entrypoints_stop_before_network(self):
        kw = {"journal_id": "jeem", "journal_name": "fixture", "issn": "0000-0000"}
        with self.assertRaises(IssueRightsHold):
            fetch_current_issue(**kw, repec_series_url="https://example.org", issue_url_template="https://example.org/{volume}", expected_volume="141")
        with self.assertRaises(IssueRightsHold):
            fetch_elsevier_repec_history_issue(**kw, repec_series_url="https://example.org", volume="141")
        with self.assertRaises(IssueRightsHold):
            fetch_elsevier_issue_via_search(**kw, volume="141")

    def test_quarantine_preserves_accepted_current_archive_and_shared_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            j, (v, dois) = next(iter(PARENT94_HELD_DOIS.items()))
            rows = sorted(dois)
            folder = root / "public/api/v1/journals" / j / "issues"
            folder.mkdir(parents=True)
            old = {"journal_id": j, "issue_id": f"{j}-{int(v)-1}-c", "publication_state": "ready", "articles": [{"doi": rows[0]}]}
            archive = folder / (old["issue_id"] + ".json")
            current = folder / "current.json"
            detected = folder / "detected.json"
            archive.write_text(json.dumps(old))
            current.write_text(json.dumps(old))
            detected.write_text(json.dumps({"journal_id": j, "issue_id": f"{j}-{v}-c", "articles": [{"doi": x} for x in rows]}))
            cache = root / "data/translation-cache" / f"{j}.json"
            cache.parent.mkdir(parents=True)
            cache.write_text(json.dumps({rows[0]: {}, rows[1]: {}, "other": {}}))
            before = current.read_bytes()
            self.assertEqual(1, len(contain_parent94(root, cache_only=True)))
            self.assertTrue(detected.exists())
            self.assertEqual({rows[0], "other"}, set(json.loads(cache.read_text())))
            self.assertEqual(1, len(contain_parent94(root)))
            self.assertFalse(detected.exists())
            self.assertEqual(before, current.read_bytes())
            self.assertEqual(before, archive.read_bytes())
            self.assertEqual({rows[0], "other"}, set(json.loads(cache.read_text())))
            self.assertEqual([], contain_parent94(root))

    def test_unknown_projection_scope_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            j, (v, _) = next(iter(PARENT94_HELD_DOIS.items()))
            folder = root / "public/api/v1/journals" / j / "issues"
            folder.mkdir(parents=True)
            path = folder / "detected.json"
            path.write_text(json.dumps({"journal_id": j, "issue_id": f"{j}-{v}-c", "articles": []}))
            with self.assertRaises(ValueError):
                contain_parent94(root)
            self.assertTrue(path.exists())
