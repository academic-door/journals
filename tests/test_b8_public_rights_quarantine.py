"""Rights quarantine regressions: never leak a new issue without article reuse grants."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from scripts.quarantine_b8_public_content import (
    contain_one, _safe_projection, contain_lup_172, LUP172_HELD_DOIS,
    contain_rfs_39, RFS39_12_HELD_DOIS,
)


ROOT = Path(__file__).resolve().parents[1]
APPROVED = ROOT / "public/api/v1/journals/ijio/issues/ijio-108-c.json"


class B8PublicRightsContainmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = Path(self.temp.name) / "public/api/v1"
        self.folder = self.api / "journals/ijio/issues"
        self.folder.mkdir(parents=True)
        self.approved = json.loads(APPROVED.read_text(encoding="utf-8"))
        self.assertTrue(_safe_projection(self.approved))
        self.approved_blob = json.dumps(self.approved, ensure_ascii=False, indent=2) + "\n"
        (self.folder / "ijio-108-c.json").write_text(self.approved_blob, encoding="utf-8")

    def unsafe_next(self) -> dict:
        unsafe = copy.deepcopy(self.approved)
        unsafe["issue_id"] = "ijio-109-c"
        unsafe["volume"] = "109"
        unsafe.pop("public_mode", None)
        unsafe.pop("public_content", None)
        unsafe["articles"][0].pop("public_rights", None)
        unsafe["articles"][0]["abstract_en"] = "UNLICENSED_TEST_EN"
        unsafe["articles"][0]["abstract_cn"] = "UNLICENSED_TEST_CN"
        return unsafe

    def write_json(self, name: str, payload: dict) -> None:
        (self.folder / name).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

    def test_unauthorized_newer_current_and_archives_are_contained(self) -> None:
        unsafe = self.unsafe_next()
        self.write_json("current.json", unsafe)
        self.write_json("detected.json", unsafe)
        self.write_json("ijio-109-c.json", unsafe)
        changed = contain_one(self.api, "ijio")
        self.assertEqual(len(changed), 3)
        self.assertEqual(
            json.loads((self.folder / "current.json").read_text(encoding="utf-8")),
            self.approved,
        )
        self.assertFalse((self.folder / "detected.json").exists())
        self.assertFalse((self.folder / "ijio-109-c.json").exists())
        self.assertTrue((self.folder / "ijio-108-c.json").exists())
        self.assertEqual(contain_one(self.api, "ijio"), [])

    def test_verifiably_licensed_current_is_not_downgraded(self) -> None:
        self.write_json("current.json", self.approved)
        self.assertEqual(contain_one(self.api, "ijio"), [])

    def test_missing_accepted_archive_fails_closed(self) -> None:
        (self.folder / "ijio-108-c.json").unlink()
        self.write_json("current.json", self.unsafe_next())
        with self.assertRaisesRegex(ValueError, "no accepted immutable"):
            contain_one(self.api, "ijio")
        self.assertTrue((self.folder / "current.json").exists())

    def test_legacy_or_unknown_title_cannot_enter_guarded_scope(self) -> None:
        with self.assertRaisesRegex(ValueError, "outside B8"):
            contain_one(self.api, "jegrowth")


class LUP172MovingCandidateContainmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "public/api/v1/journals/lup/issues"
        self.folder.mkdir(parents=True)
        self.cache = self.root / "data/translation-cache/lup.json"
        self.cache.parent.mkdir(parents=True)
        self.held = sorted(LUP172_HELD_DOIS)
        self.ready = {
            "journal_id": "lup", "issue_id": "lup-171-c", "volume": "171",
            "publication_state": "ready", "articles": [{"doi": self.held[0]}],
        }
        self.write("current.json", self.ready)
        self.write("lup-171-c.json", self.ready)
        self.write("detected.json", {
            "journal_id": "lup", "issue_id": "lup-172-c", "volume": "172",
            "articles": [{"doi": doi, "abstract_en": "fixture"} for doi in self.held],
        })
        self.cache.write_text(json.dumps({
            self.held[0]: {"translation": "retained-overlap"},
            self.held[1]: {"translation": "isolated-held"},
            "10.1234/unrelated": {"translation": "unrelated"},
        }), encoding="utf-8")

    def write(self, name, payload):
        (self.folder / name).write_text(json.dumps(payload), encoding="utf-8")

    def test_exact_snapshot_and_isolated_cache_are_withdrawn(self):
        before = (self.folder / "current.json").read_bytes()
        changed = contain_lup_172(self.root)
        self.assertEqual(len(changed), 2)
        self.assertFalse((self.folder / "detected.json").exists())
        self.assertEqual(before, (self.folder / "current.json").read_bytes())
        self.assertEqual(before, (self.folder / "lup-171-c.json").read_bytes())
        remaining = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(set(remaining), {self.held[0], "10.1234/unrelated"})
        self.assertEqual([], contain_lup_172(self.root))

    def test_newer_detected_snapshot_is_not_removed(self):
        self.write("detected.json", {
            "journal_id": "lup", "issue_id": "lup-173-c", "volume": "173",
            "articles": [{"doi": self.held[1]}],
        })
        before = (self.folder / "detected.json").read_bytes()
        self.assertEqual([], contain_lup_172(self.root))
        self.assertEqual(before, (self.folder / "detected.json").read_bytes())

    def test_unknown_candidate_and_missing_archive_fail_closed(self):
        self.write("detected.json", {
            "journal_id": "lup", "issue_id": "lup-172-c", "volume": "172",
            "articles": [{"doi": "10.1234/unknown"}],
        })
        with self.assertRaisesRegex(ValueError, "differs from reviewed"):
            contain_lup_172(self.root)
        self.assertTrue((self.folder / "detected.json").exists())
        self.write("detected.json", {
            "journal_id": "lup", "issue_id": "lup-172-c", "volume": "172",
            "articles": [{"doi": doi} for doi in self.held],
        })
        (self.folder / "lup-171-c.json").unlink()
        with self.assertRaises(FileNotFoundError):
            contain_lup_172(self.root)
        self.assertTrue((self.folder / "detected.json").exists())

    def test_never_delete_unexpected_immutable_archive(self):
        self.write("lup-172-c.json", {
            "journal_id": "lup", "issue_id": "lup-172-c", "volume": "172",
        })
        with self.assertRaisesRegex(ValueError, "outside the moving candidate"):
            contain_lup_172(self.root)
        self.assertTrue((self.folder / "lup-172-c.json").exists())


class RFS39IncidentContainmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "public/api/v1/journals/rfs/issues"
        self.folder.mkdir(parents=True)
        self.cache = self.root / "data/translation-cache/rfs.json"
        self.cache.parent.mkdir(parents=True)
        self.held = sorted(RFS39_12_HELD_DOIS)
        self.old = {
            "journal_id": "rfs", "issue_id": "rfs-39-10", "volume": "39",
            "issue": "10", "publication_state": "ready",
            "articles": [{"doi": f"10.1234/old{i}"} for i in range(8)],
        }
        self.new = {
            "journal_id": "rfs", "issue_id": "rfs-39-12", "volume": "39",
            "issue": "12", "publication_state": "ready",
            "articles": [{"doi": doi} for doi in self.held],
        }
        self.write("rfs-39-10.json", self.old)
        for path in ("current.json", "detected.json", "rfs-39-12.json"):
            self.write(path, self.new)
        self.cache.write_text(json.dumps({
            self.held[0]: {"translation": "fixture"},
            "10.1234/old0": {"translation": "accepted"},
        }), encoding="utf-8")

    def write(self, name, payload):
        (self.folder / name).write_text(json.dumps(payload), encoding="utf-8")

    def test_exact_rollback_preserves_accepted_immutable_issue(self):
        old_blob = (self.folder / "rfs-39-10.json").read_bytes()
        changed = contain_rfs_39(self.root)
        self.assertEqual(4, len(changed))
        self.assertEqual(old_blob, (self.folder / "current.json").read_bytes())
        self.assertEqual(old_blob, (self.folder / "rfs-39-10.json").read_bytes())
        self.assertFalse((self.folder / "detected.json").exists())
        self.assertFalse((self.folder / "rfs-39-12.json").exists())
        self.assertEqual({"10.1234/old0"}, set(json.loads(self.cache.read_text())))
        self.assertEqual([], contain_rfs_39(self.root))

    def test_unknown_39_11_or_changed_39_12_fails_closed(self):
        self.write("rfs-39-11.json", {**self.new, "issue_id": "rfs-39-11"})
        with self.assertRaisesRegex(ValueError, "unexpected RFS 39"):
            contain_rfs_39(self.root)
        (self.folder / "rfs-39-11.json").unlink()
        self.write("detected.json", {**self.new, "articles": []})
        with self.assertRaisesRegex(ValueError, "differs from reviewed"):
            contain_rfs_39(self.root)
        self.assertTrue((self.folder / "rfs-39-12.json").exists())

    def test_missing_prior_archive_does_not_remove_new_projection(self):
        (self.folder / "rfs-39-10.json").unlink()
        with self.assertRaises(FileNotFoundError):
            contain_rfs_39(self.root)
        self.assertTrue((self.folder / "rfs-39-12.json").exists())


if __name__ == "__main__":
    unittest.main()
