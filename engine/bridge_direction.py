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


def should_flip(source: str, exported_by: str, local_owner: str) -> bool:
    """Mirror only a spouse's file whose exporter role equals this planner's role.

    If the roles differ (e.g. this planner is still set to "Spouse"), the
    file's slots are already absolute from this planner's side: no flip.
    """
    return source == "spouse" and exported_by == local_owner


def slot_labels(flipped: bool) -> dict[str, str]:
    """Slot labels for the preview.

    A mirrored file is shown as this planner holds it: "Your data" /
    "Spouse data". Otherwise the absolute labels of a direct merge.
    """
    if flipped:
        return {"you": "Your data", "spouse": "Spouse data"}
    return {"you": "Your data", "spouse": "Spouse's data"}


def exporter_label(declared_by: str, source: str | None) -> str:
    """Who "exported" the file, read from this planner: "Spouse" for a spouse's file."""
    if source == "spouse":
        return "Spouse"
    return "You" if declared_by == "you" else "Spouse"
