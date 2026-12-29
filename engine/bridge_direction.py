"""Whose planner a v5 bundle file came from, and whether the import must mirror it.

No streamlit. Both people set their planner to "Me" (``instance_owner`` "you"),
so a file exported by the other person carries ``exported_by == "you"`` just
like the importer's own backup. The importer tells the two apart by the
file's ``instance_id`` (own backup vs. spouse's planner); a file from the
spouse's planner is mirrored (:func:`engine.bridge_bundle.mirror_bundle`) so
the exporter's data lands in the importer's ``spouse_*`` fields.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal

from config.scalar_registry import scalar_default, scalar_default_by_config_key

SourceDirection = Literal["own", "spouse"]

SOURCE_LABELS: dict[str, str] = {
    "own": "My own planner (restore)",
    "spouse": "My spouse's planner",
}

SPOUSE_COPY_OF_YOU_WARNING = (
    "This is your spouse's copy of your data. It may be out of date and will "
    "replace your own numbers."
)


_PERSON_PREFIXES = ("your_", "spouse_")


def _non_default_person_scalar(key: str, value: object, default_of: Callable[[str], Any]) -> bool:
    if not key.startswith(_PERSON_PREFIXES):
        return False
    try:
        return bool(value != default_of(key))
    except KeyError:  # not a registry scalar
        return False


def ytd_holds_entries(ytd: Any) -> bool:
    """True when a YTD snapshot carries any figure, per-owner value or manual mark."""
    if ytd is None:
        return False
    if getattr(ytd, "manual_marks", None) or getattr(ytd, "by_owner", None):
        return True
    return any(
        isinstance(v, (int, float)) and not isinstance(v, bool) and v != 0
        for k, v in vars(ytd).items()
        if k.endswith("_ytd")
    )


def planner_is_empty(
    *,
    scalars: Mapping[str, Any] | None,
    persisted_scalars: Mapping[str, Any] | None,
    ledger: Mapping[str, Any] | None,
    snapshot: Any,
    import_applied: bool,
    ytd: Any = None,
    holds_strikes: bool = False,
) -> bool:
    """True when no person data was loaded or entered into this planner.

    Empty = no your_*/spouse_* scalar differing from its default (session or
    saved), no ledger entry, no portfolio account, no equity grant, no YTD
    entry or manual mark, no configured option strike, and no import applied
    this session.
    """
    if import_applied or holds_strikes or ytd_holds_entries(ytd):
        return False
    for source, default_of in (
        (scalars, scalar_default),
        (persisted_scalars, scalar_default_by_config_key),
    ):
        if any(_non_default_person_scalar(k, v, default_of) for k, v in (source or {}).items()):
            return False
    held = ledger or {}
    if any(held.get(section) for section in ("koinly", "brokerage")):
        return False
    return not (getattr(snapshot, "accounts", None) or getattr(snapshot, "equity_grants", None))


def default_source(
    file_instance_id: str | None,
    local_instance_id: str,
    remembered: dict[str, str] | None = None,
    *,
    planner_empty: bool = False,
) -> SourceDirection:
    """The preselected source of a file.

    An empty planner (:func:`planner_is_empty`) -> own. Same id as this planner
    -> own. An id seen before -> what was chosen then. A different, unknown id
    -> spouse. No id (a file from before ids existed) -> spouse, the owner's
    rule for files that cannot say.
    """
    if planner_empty:
        return "own"
    if not file_instance_id:
        return "spouse"
    if file_instance_id == local_instance_id:
        return "own"
    remembered_choice = (remembered or {}).get(file_instance_id)
    return "own" if remembered_choice == "own" else "spouse"


UNRECOGNISED_PLANNER_WARNING = (
    "This file's planner isn't recognised. If it's your own backup (for example on a "
    "new install), choose 'My own planner'."
)


def preselection_is_a_guess(
    file_instance_id: str | None,
    local_instance_id: str,
    remembered: dict[str, str] | None = None,
    *,
    planner_empty: bool = False,
) -> bool:
    """True when :func:`default_source` preselects from an unknown or missing id.

    A same-id match or a remembered choice is knowledge; anything else is the
    "spouse" fallback, which a user restoring their own backup must notice.
    An empty planner is a rule, not a guess.
    """
    if planner_empty:
        return False
    if not file_instance_id:
        return True
    if file_instance_id == local_instance_id:
        return False
    return file_instance_id not in (remembered or {})


def should_flip(source: str, exported_by: str, local_owner: str) -> bool:
    """Mirror only a spouse's file whose exporter role equals this planner's role.

    If the roles differ (e.g. this planner is still set to "Spouse"), the
    file's slots are already absolute from this planner's side: no flip.
    """
    return source == "spouse" and exported_by == local_owner


def slot_labels(local_owner: str) -> dict[str, str]:
    """Viewer-relative slot labels: the slot of this planner's owner is "Your data".

    The other slot is "Spouse data", whichever role (you/spouse) this planner is
    set to -- including two planners that are both set to "spouse".
    """
    other = "spouse" if local_owner == "you" else "you"
    return {local_owner: "Your data", other: "Spouse data"}


def warns_on_local_slot(declared_by: str | None, local_owner: str) -> bool:
    """True when ticking the local owner's slot writes the exporter's copy of THIS person.

    The exporter's own slot is real data; the local owner's slot is only the
    exporter's (possibly stale) copy of this planner's person, so ticking it
    needs the overwrite warning -- whether or not the file was mirrored.
    """
    return declared_by is not None and declared_by != local_owner


def exporter_label(declared_by: str, source: str | None) -> str:
    """Who "exported" the file, read from this planner.

    "Spouse" for a spouse's file, "You" for one's own backup whatever role it
    was exported under. Without a chosen source (a legacy file) the declared
    role is read as is.
    """
    if source == "spouse":
        return "Spouse"
    if source == "own":
        return "You"
    return "You" if declared_by == "you" else "Spouse"
