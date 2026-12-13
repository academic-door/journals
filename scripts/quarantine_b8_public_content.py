"""Rights-safe containment of public B8 issue payloads and translation cache.

The public data branch may contain a newer unadjudicated publisher issue.
For rights-qualified B8 titles (excluding legacy JEGROWTH), *only* a
validated public metadata projection may leave a protected Actions job.
Restore the newest already accepted immutable projection when a moving
current/detected issue contains unauthorized content. Never invent a
license, translate a restricted abstract, or claim the newer issue ready.

This tool runs in the disposable Actions overlay; the normal serialized
data publisher owns any data-branch mutation. It does not push Git.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.b8_rights_qualified import MODE, validate_public_projection

# JEGROWTH was admitted under the pre-metadata-first contract: do not
# retroactively reinterpret its accepted public content.
RIGHTS_QUALIFIED_TITLES = {
    "JAE", "JOEG", "ITPF", "IJIO", "JFI", "JIMF", "EJPE",
}


def _safe_projection(document: Any) -> bool:
    if not isinstance(document, dict) or document.get("public_mode") != MODE:
        return False
    try:
        validate_public_projection(document)
    except (KeyError, TypeError, ValueError):
        return False
    return True


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected public issue object: {path}")
    return value


def _sort_key(document: dict) -> tuple[int, int, str]:
    def numeric(value: object) -> int:
        import re
        match = re.search(r"\d+", str(value or ""))
        return int(match.group()) if match else -1

    return (numeric(document.get("volume")), numeric(document.get("issue")),
            str(document.get("publication_date", "")))


def contain_one(api_root: Path, journal_id: str) -> list[str]:
    """Repair only public B8 files; preserve every verified immutable record."""
    if journal_id not in {title.casefold() for title in RIGHTS_QUALIFIED_TITLES}:
        raise ValueError("outside B8 rights-qualified domain")
    folder = api_root / "journals" / journal_id / "issues"
    if not folder.exists():
        return []

    archive_candidates: list[tuple[Path, dict]] = []
    unsafe: list[Path] = []
    current = folder / "current.json"
    for path in sorted(folder.glob("*.json")):
        if path.name == "index.json":
            continue
        document = _read(path)
        if _safe_projection(document):
            if path.name not in {"current.json", "detected.json"}:
                archive_candidates.append((path, document))
        else:
            unsafe.append(path)

    # A protected B8 title must already have a real, independently
    # validated archived rights-qualified release. Do not create one here.
    if not archive_candidates:
        raise ValueError(f"{journal_id}: no accepted immutable rights-qualified issue")

    changed: list[str] = []
    if current in unsafe:
        accepted_path, _ = max(archive_candidates, key=lambda pair: _sort_key(pair[1]))
        current.write_bytes(accepted_path.read_bytes())
        changed.append(str(current.relative_to(api_root)))
        unsafe.remove(current)

    for path in unsafe:
        path.unlink()
        changed.append(str(path.relative_to(api_root)))

    if not current.exists() or not _safe_projection(_read(current)):
        raise ValueError(f"{journal_id}: no rights-qualified current issue after quarantine")
    for path in folder.glob("*.json"):
        if path.name != "index.json" and not _safe_projection(_read(path)):
            raise ValueError(f"{journal_id}: unreviewed public issue remains: {path.name}")
    return changed


# G27 #579/#205: pinned DOI identities from the unreviewed LUP 172(C)
# detected snapshot on data (blob 351ec0c39b92c60df310830b9cfb5564599b0288). These are not
# an official roster or evidence of publication/reuse rights.
LUP172_HELD_DOIS = frozenset(
    "10.1016/j.landusepol.2026." + suffix for suffix in (
        "108278", "108284", "108286", "108288", "108293", "108296", "108297", "108299",
        "108300", "108301", "108302", "108303", "108310", "108311", "108314", "108315",
        "108316", "108317", "108318", "108319", "108320", "108321", "108322", "108323",
        "108324", "108325", "108326", "108327", "108329", "108330", "108331", "108332",
        "108333", "108334", "108335", "108336", "108337", "108338", "108339", "108340",
        "108341", "108342", "108343", "108344", "108345", "108346", "108347", "108348",
        "108349", "108350", "108353", "108354", "108355", "108356", "108357", "108358",
        "108359", "108360", "108361", "108362", "108364", "108366", "108367", "108368",
        "108371", "108372", "108373", "108374", "108377",
    )
)


def contain_lup_172(root: Path) -> list[str]:
    """Withdraw the exact unreviewed moving candidate and its isolated cache.

    No immutable archive is removed. Do not reinterpret legacy titles as B8
    metadata-only. Cache entries used by any other stored issue are preserved.
    Git history is outside this overlay-only remediation.
    """
    folder = root / "public/api/v1/journals/lup/issues"
    if not folder.exists():
        return []
    detected = folder / "detected.json"
    current = folder / "current.json"
    held = None
    protected_dois = set()
    for path in sorted(folder.glob("*.json")):
        if path.name == "index.json":
            continue
        payload = _read(path)
        if payload.get("journal_id") != "lup":
            raise ValueError("LUP containment encountered a foreign issue")
        issue_id = str(payload.get("issue_id", "")).casefold()
        if issue_id == "lup-172-c" or str(payload.get("volume", "")) == "172":
            if path != detected or issue_id != "lup-172-c":
                raise ValueError("LUP 172 unexpectedly appears outside the moving candidate")
            held = payload
            continue
        protected_dois.update(
            str(article.get("doi", "")).strip().casefold()
            for article in payload.get("articles", [])
        )
    if held is not None:
        observed = [
            str(article.get("doi", "")).strip().casefold()
            for article in held.get("articles", [])
        ]
        if len(observed) != len(LUP172_HELD_DOIS) or set(observed) != LUP172_HELD_DOIS:
            raise ValueError("LUP 172 moving candidate differs from reviewed containment scope")
    cache_path = root / "data/translation-cache/lup.json"
    cache = _read(cache_path) if cache_path.exists() else {}
    remove = {
        key for key in cache
        if key.strip().casefold() in LUP172_HELD_DOIS - protected_dois
    }
    if held is None and not remove:
        return []
    # Require an independently retained, matching READY archive before changing
    # the moving candidate or any cache. No fall-through to a fabricated issue.
    accepted = _read(current)
    accepted_id = str(accepted.get("issue_id", ""))
    if (
        not accepted_id.startswith("lup-")
        or not accepted_id.replace("-", "").isalnum()
        or accepted.get("publication_state") != "ready"
    ):
        raise ValueError("LUP containment requires an accepted current issue")
    archive = _read(folder / f"{accepted_id}.json")
    if (
        archive.get("issue_id") != accepted_id
        or archive.get("publication_state") != "ready"
        or archive.get("articles") != accepted.get("articles")
    ):
        raise ValueError("LUP containment requires matching immutable READY content")
    changed = []
    if held is not None:
        detected.unlink()
        changed.append(str(detected.relative_to(root)))
    if remove:
        for key in remove:
            del cache[key]
        temporary = cache_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(cache_path)
        changed.append(str(cache_path.relative_to(root)))
    return changed


# Parent #93; G27 incident journals#546. Identity only, not rights evidence.
RFS39_12_HELD_DOIS = frozenset(
    "10.1093/rfs/" + x for x in (
        "hhag067", "hhag088", "hhag018", "hhaf093",
        "hhaf094", "hhag043", "hhaf100", "hhag048",
    )
)


def contain_rfs_39(root: Path) -> list[str]:
    """Proposed reversible public-projection rollback pending Parent #93.

    Keep the previously accepted immutable 39(10) unchanged. Remove only
    the identified unreviewed 39(12) projection, including moving copies;
    preserve Git history. Any unexpected held 39(11) payload fails closed.
    This is not metadata-first admission of a legacy issue.
    """
    folder = root / "public/api/v1/journals/rfs/issues"
    if not folder.exists():
        return []
    accepted_path = folder / "rfs-39-10.json"
    current = folder / "current.json"
    detected = folder / "detected.json"
    held_archive = folder / "rfs-39-12.json"
    held_paths = []
    protected = set()
    for path in sorted(folder.glob("*.json")):
        if path.name == "index.json":
            continue
        payload = _read(path)
        if payload.get("journal_id") != "rfs":
            raise ValueError("RFS containment encountered a foreign issue")
        identity = str(payload.get("issue_id", "")).casefold()
        if identity == "rfs-39-11":
            raise ValueError("unexpected RFS 39(11) payload; independent review required")
        if identity == "rfs-39-12":
            if path not in {current, detected, held_archive}:
                raise ValueError("unexpected RFS 39(12) path")
            observed = [
                str(row.get("doi", "")).strip().casefold()
                for row in payload.get("articles", [])
            ]
            if len(observed) != len(RFS39_12_HELD_DOIS) or set(observed) != RFS39_12_HELD_DOIS:
                raise ValueError("RFS 39(12) differs from reviewed incident scope")
            held_paths.append(path)
        else:
            protected.update(
                str(row.get("doi", "")).strip().casefold()
                for row in payload.get("articles", [])
            )
    cache_path = root / "data/translation-cache/rfs.json"
    cache = _read(cache_path) if cache_path.exists() else {}
    remove = {
        key for key in cache
        if key.strip().casefold() in RFS39_12_HELD_DOIS - protected
    }
    if not held_paths and not remove:
        return []
    accepted = _read(accepted_path)
    if (
        accepted.get("journal_id") != "rfs"
        or accepted.get("issue_id") != "rfs-39-10"
        or accepted.get("publication_state") != "ready"
        or len(accepted.get("articles", [])) != 8
    ):
        raise ValueError("RFS rollback requires accepted READY 39(10)")
    changed = []
    for path in held_paths:
        if path == current:
            path.write_bytes(accepted_path.read_bytes())
        else:
            path.unlink()
        changed.append(str(path.relative_to(root)))
    if remove:
        for key in remove:
            del cache[key]
        temporary = cache_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(cache_path)
        changed.append(str(cache_path.relative_to(root)))
    return changed


# Exact non-content identities from data@94f4dd917, Parent #94.
PARENT94_HELD_DOIS = {
    "jeem": ("141", frozenset((
        "10.1016/j.jeem.2026.103416",
        "10.1016/j.jeem.2026.103414",
        "10.1016/j.jeem.2026.103415",
        "10.1016/j.jeem.2026.103426",
        "10.1016/j.jeem.2026.103429",
        "10.1016/j.jeem.2026.103427",
        "10.1016/j.jeem.2026.103428",
        "10.1016/j.jeem.2026.103434",
        "10.1016/j.jeem.2026.103431",
        "10.1016/j.jeem.2026.103430",
        "10.1016/j.jeem.2026.103433",
        "10.1016/j.jeem.2026.103439",
        "10.1016/j.jeem.2026.103441",
        "10.1016/j.jeem.2026.103443",
        "10.1016/j.jeem.2026.103444",
        "10.1016/j.jeem.2026.103442",
        "10.1016/j.jeem.2026.103413",
        "10.1016/j.jeem.2026.103425",
        "10.1016/j.jeem.2026.103438",
        "10.1016/j.jeem.2026.103432",
        "10.1016/j.jeem.2026.103417",
        "10.1016/j.jeem.2026.103435",
        "10.1016/j.jeem.2026.103436",
    ))),
    "eer": ("191", frozenset((
        "10.1016/j.euroecorev.2026.105503",
        "10.1016/j.euroecorev.2026.105500",
        "10.1016/j.euroecorev.2026.105501",
        "10.1016/j.euroecorev.2026.105505",
        "10.1016/j.euroecorev.2026.105515",
        "10.1016/j.euroecorev.2026.105516",
        "10.1016/j.euroecorev.2026.105518",
        "10.1016/j.euroecorev.2026.105517",
        "10.1016/j.euroecorev.2026.105522",
        "10.1016/j.euroecorev.2026.105499",
        "10.1016/j.euroecorev.2026.105524",
        "10.1016/j.euroecorev.2026.105531",
        "10.1016/j.euroecorev.2026.105530",
        "10.1016/j.euroecorev.2026.105502",
        "10.1016/j.euroecorev.2026.105514",
        "10.1016/j.euroecorev.2026.105506",
        "10.1016/j.euroecorev.2026.105507",
        "10.1016/j.euroecorev.2026.105521",
        "10.1016/j.euroecorev.2026.105520",
        "10.1016/j.euroecorev.2026.105519",
        "10.1016/j.euroecorev.2026.105523",
        "10.1016/j.euroecorev.2026.105528",
    ))),
}


def contain_parent94(root: Path, *, cache_only: bool = False) -> list[str]:
    """Only exact moving candidates and isolated cache keys; preserve history."""
    changed = []
    for journal, (volume, dois) in PARENT94_HELD_DOIS.items():
        folder = root / "public/api/v1/journals" / journal / "issues"
        if not folder.exists():
            continue
        detected = folder / "detected.json"
        held = False
        protected = set()
        current = None
        for path in sorted(folder.glob("*.json")):
            if path.name == "index.json":
                continue
            payload = _read(path)
            if payload.get("journal_id") != journal:
                raise ValueError("Parent94 containment encountered foreign identity")
            identity = str(payload.get("issue_id", "")).casefold()
            if identity == f"{journal}-{volume}-c" or str(payload.get("volume", "")) == volume:
                if path != detected or identity != f"{journal}-{volume}-c":
                    raise ValueError("Parent94 unexpected held archive/current: stop for review")
                observed = [str(x.get("doi", "")).strip().casefold() for x in payload.get("articles", [])]
                if len(observed) != len(dois) or set(observed) != dois:
                    raise ValueError("Parent94 detected identity set changed")
                held = True
                continue
            if path.name == "current.json":
                current = payload
            protected.update(str(x.get("doi", "")).strip().casefold() for x in payload.get("articles", []))
        cache_path = root / "data/translation-cache" / f"{journal}.json"
        cache = _read(cache_path) if cache_path.exists() else {}
        remove = {k for k in cache if k.strip().casefold() in dois - protected}
        if not held and not remove:
            continue
        if not current or current.get("publication_state") != "ready" or current.get("issue_id") != f"{journal}-{int(volume)-1}-c":
            raise ValueError("Parent94 requires prior accepted current issue")
        archive = _read(folder / f"{journal}-{int(volume)-1}-c.json")
        if archive.get("publication_state") != "ready" or archive.get("issue_id") != current.get("issue_id"):
            raise ValueError("Parent94 requires retained accepted archive")
        # JEEM140 current contains additions beyond the immutable archive;
        # preserve both byte-for-byte, never replace either.
        if held and not cache_only:
            detected.unlink()
            changed.append(str(detected.relative_to(root)))
        if remove:
            for key in remove:
                del cache[key]
            temporary = cache_path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(cache_path)
            changed.append(str(cache_path.relative_to(root)))
    return changed


def contain_release(root: Path) -> list[str]:
    manifest = json.loads(
        (root / "config/journal-expansion-b8.json").read_text(encoding="utf-8")
    )
    selected = [
        entry["id"] for entry in manifest["journals"]
        if entry["key"] in RIGHTS_QUALIFIED_TITLES
        and entry["rollout_status"] in {
            "production_verified", "activation_pending_production",
        }
    ]
    api = root / "public/api/v1"
    changed: list[str] = []
    for journal in selected:
        changed.extend(contain_one(api, journal))

        # A public Git repository is not a private translation staging area.
        # The rights-qualified B8 releases currently have no public grant for
        # cached translated derivatives; their private staging artifacts stay
        # separate from the public repo's production translation cache.
        cache = root / "data/translation-cache" / f"{journal}.json"
        if cache.exists():
            payload = _read(cache)
            if payload:
                cache.unlink()
                changed.append(str(cache.relative_to(root)))

    changed.extend(contain_lup_172(root))
    changed.extend(contain_rfs_39(root))
    changed.extend(contain_parent94(root))
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    root = args.root.resolve()
    changed = contain_release(root)
    if changed:
        # Recalculate every derived search/health/collection surface after
        # removing disallowed archived and moving-current records.
        subprocess.run(
            [sys.executable, "scripts/rebuild_public_snapshot.py"],
            cwd=root, check=True,
        )
        subprocess.run(
            [sys.executable, "scripts/publish_data_delta.py",
             "rebuild-archive-indexes", "--root", str(root)],
            cwd=root, check=True,
        )
    print(json.dumps({
        "rights_quarantine_paths": sorted(changed),
        "rights_qualified": True,
        "published_new_issue": False,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
