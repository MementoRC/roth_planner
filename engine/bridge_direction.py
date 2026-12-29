"""Whose planner a v5 bundle file came from, and whether the import must mirror it.

No streamlit. Both people set their planner to "Me" (``instance_owner`` "you"),
so a file exported by the other person carries ``exported_by == "you"`` just
like the importer's own backup. The importer tells the two apart by the
file's ``instance_id`` (own backup vs. spouse's planner); a file from the
spouse's planner is mirrored (:func:`engine.bridge_bundle.mirror_bundle`) so
the exporter's data lands in the importer's ``spouse_*`` fields.
"""

from __future__ import annotations

from typing import Literal

SourceDirection = Literal["own", "spouse"]

SOURCE_LABELS: dict[str, str] = {
    "own": "My own planner (restore)",
    "spouse": "My spouse's planner",
}

SPOUSE_COPY_OF_YOU_WARNING = (
    "This is your spouse's copy of your data. It may be out of date and will "
    "replace your own numbers."
)


def default_source(
    file_instance_id: str | None,
    local_instance_id: str,
    remembered: dict[str, str] | None = None,
) -> SourceDirection:
    """The preselected source of a file.

    Same id as this planner -> own. An id seen before -> what was chosen then.
    A different, unknown id -> spouse. No id (a file from before ids existed)
    -> spouse, the owner's rule for files that cannot say.
    """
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
) -> bool:
    """True when :func:`default_source` preselects from an unknown or missing id.

    A same-id match or a remembered choice is knowledge; anything else is the
    "spouse" fallback, which a user restoring their own backup must notice.
    """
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
