"""Exact Parent #94 candidate processing and release fence."""
HELD = {"jeem": "141", "eer": "191"}
DEBT = {
    "jeem": ("10.1016/j.jeem.2026.103415", "10.1016/j.jeem.2026.103444"),
    "eer": ("10.1016/j.euroecorev.2026.105499",),
}


class IssueRightsHold(RuntimeError):
    pass


def rights_hold_reason(issue: dict) -> str:
    journal = str(issue.get("journal_id") or "").strip().casefold()
    identity = str(issue.get("issue_id") or "").strip().casefold()
    volume = str(issue.get("volume") or "").strip()
    inferred = next((j for j in HELD if identity.startswith(j + "-")), "")
    if inferred and journal != inferred:
        return "PARENT_94_ISSUE_IDENTITY_UNRESOLVED"
    if journal not in HELD:
        return ""
    held = HELD[journal]
    if identity == f"{journal}-{held}-c" or volume == held:
        return f"PARENT_94_{journal.upper()}_{held}_SOURCE_RIGHTS_UNVERIFIED_NUMERIC_DEBT"
    if identity:
        parts = identity.split("-")
        if len(parts) != 3 or parts[0] != journal or not parts[1].isdigit() or parts[2] != "c":
            return "PARENT_94_ISSUE_IDENTITY_UNRESOLVED"
        if volume and volume != parts[1]:
            return "PARENT_94_ISSUE_IDENTITY_UNRESOLVED"
        volume = parts[1]
    if not volume.isdigit():
        return "PARENT_94_ISSUE_IDENTITY_UNRESOLVED"
    return ""


def require_issue_rights_clear(issue: dict) -> None:
    reason = rights_hold_reason(issue)
    if reason:
        raise IssueRightsHold(reason)
