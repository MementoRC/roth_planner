"""Durable machine-local record of which person this planner instance belongs to.

No streamlit. Saved in the document store, namespace ``instance_owner``, as
``{"version": 1, "instance_owner": owner}``. Version 2 adds, without changing
how the owner reads: ``instance_id`` (a random id created on first use, only
ever written into the export envelope) and ``known_sources`` (file instance id
-> "own"/"spouse", the remembered direction of an import).

An "instance" is a single deployment/session of this planner (a dev laptop
install, one browser's session on the public site). This value is defaulted
to "you" on first use by Setup ▸ Command Center (views/setup/command_center.py)
and is user-correctable there at any time; it is still deliberately narrower
than engine.pdf_owner.OwnerRole:
an instance can be "you" or "spouse" but never "household" -- an instance
belongs to a single person, even though a specific ACCOUNT it later observes
may be jointly titled (see engine/account_attribution.py for that distinct,
per-account concept).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from engine.pdf_owner import OwnerRole
from engine.store import CorruptDocumentError, CorruptStoreError, get_store
from engine.store.namespaces import INSTANCE_OWNER

_VALID_INSTANCE_OWNERS = frozenset({OwnerRole.YOU.value, OwnerRole.SPOUSE.value})
# Where a bundle file came from, as seen by this planner (see engine/bridge_direction.py).
SOURCE_DIRECTIONS = frozenset({"own", "spouse"})

__all__ = [
    "SOURCE_DIRECTIONS",
    "CorruptInstanceOwnerError",
    "adopt_instance_id",
    "get_or_create_instance_id",
    "load_instance_owner",
    "load_known_sources",
    "remember_known_source",
    "save_instance_owner",
]


class CorruptInstanceOwnerError(CorruptDocumentError):
    """Raised when the saved instance owner is not a valid
    instance_owner payload (an undecodable store row, a missing key, or an
    invalid value).

    Deliberately NOT the same outcome as no saved owner: no saved owner means
    "this instance has never been assigned an owner yet" -- safe for a
    caller to treat as a first-run prompt case. A saved owner that fails
    to parse means real data is sitting in the store in an unreadable state, and
    silently treating it as "unset" would let save_instance_owner clobber the
    only copy. Mirrors
    engine.data_sources.committed.CorruptCommittedCacheError's shape exactly.
    """

    def __init__(self, path: str | Path, cause: Exception) -> None:
        self.path = path
        self.cause = cause
        super().__init__(f"saved instance owner ({path}) is corrupt: {cause!r}")


def load_instance_owner() -> str | None:
    """Return the saved instance owner ("you"/"spouse"), or None if unset.

    None means "this instance has no identity yet": callers must treat that as
    a first-run case, never silently default it. Raises
    CorruptInstanceOwnerError if the saved owner is unreadable or invalid, so
    callers never re-prompt over broken data.
    """
    return _read_record().owner


@dataclass(frozen=True)
class _Record:
    """The validated saved record. Absent keys read as None / empty."""

    owner: str | None = None
    instance_id: str | None = None
    known_sources: dict[str, str] = field(default_factory=dict)


def _validate(payload: Any) -> _Record:
    # A record may carry an instance id / remembered sources before an owner is
    # chosen (the import preview creates them lazily); a record with none of
    # them and no owner is wrong-shaped.
    has_id = "instance_id" in payload
    has_extras = has_id or "known_sources" in payload
    owner = None
    if not has_extras or "instance_owner" in payload:
        owner = payload["instance_owner"]
        if owner not in _VALID_INSTANCE_OWNERS:
            raise ValueError(f"invalid instance_owner value {owner!r}")
    instance_id = payload.get("instance_id")
    if has_id and not (isinstance(instance_id, str) and instance_id):
        raise ValueError(f"invalid instance_id value {instance_id!r}")
    # Only an absent/null value means "nothing remembered": any other non-dict
    # (e.g. []) is a damaged record and must not be coerced and later overwritten.
    known = payload.get("known_sources")
    if known is None:
        known = {}
    if not isinstance(known, dict) or any(
        not isinstance(k, str) or v not in SOURCE_DIRECTIONS for k, v in known.items()
    ):
        raise ValueError("invalid known_sources map")
    return _Record(owner=owner, instance_id=instance_id, known_sources=dict(known))


def _read_record() -> _Record:
    """The saved record (empty if absent); CorruptInstanceOwnerError if unreadable or wrong-shape."""
    try:
        payload = get_store().get(INSTANCE_OWNER)
    except CorruptStoreError as exc:
        raise CorruptInstanceOwnerError(INSTANCE_OWNER, exc) from exc
    if payload is None:
        return _Record()
    try:
        return _validate(payload)
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise CorruptInstanceOwnerError(INSTANCE_OWNER, exc) from exc


def _write(record: _Record) -> None:
    """Persist *record*; the plain v1 shape is kept until an id or a remembered source exists."""
    doc: dict[str, Any] = {"version": 1}
    if record.owner is not None:
        doc["instance_owner"] = record.owner
    if record.instance_id is not None:
        doc["version"] = 2
        doc["instance_id"] = record.instance_id
    if record.known_sources:
        doc["version"] = 2
        doc["known_sources"] = dict(record.known_sources)
    get_store().put(INSTANCE_OWNER, doc)


def save_instance_owner(owner: str) -> None:
    """Save *owner* ("you" or "spouse" only).

    Rejects "household" and any other value: an instance belongs to one
    person (see module docstring). Refuses, with CorruptInstanceOwnerError,
    to replace a saved owner that load_instance_owner() could not read
    (undecodable, wrong shape, or an invalid value; mirrors save_committed's
    audit-0809 #11 guard). The check and the write are one transaction. The
    instance id and remembered sources, if any, are kept.
    """
    if owner not in _VALID_INSTANCE_OWNERS:
        raise ValueError(
            f"Invalid instance owner {owner!r}, must be one of {sorted(_VALID_INSTANCE_OWNERS)}"
        )
    with get_store().transaction():
        _write(replace(_read_record(), owner=owner))


def get_or_create_instance_id() -> str:
    """This planner's random instance id, created and saved on first use.

    Travels only in the export envelope, so an importer can tell its own
    backup from another planner's file. An old v1 record gains an id here.
    Raises CorruptInstanceOwnerError over an unreadable record, never replacing it.
    """
    with get_store().transaction():
        record = _read_record()
        if record.instance_id is not None:
            return record.instance_id
        new_id = uuid.uuid4().hex
        _write(replace(record, instance_id=new_id))
        return new_id


def adopt_instance_id(instance_id: str) -> None:
    """Make *instance_id* this planner's id (a restored own backup's id).

    Keeps the owner and remembered sources. Raises CorruptInstanceOwnerError over
    an unreadable record, never replacing it.
    """
    if not isinstance(instance_id, str) or not instance_id:
        raise ValueError("instance_id must be a non-empty string")
    with get_store().transaction():
        _write(replace(_read_record(), instance_id=instance_id))


def load_known_sources() -> dict[str, str]:
    """Remembered import directions: file instance id -> "own"/"spouse"."""
    return dict(_read_record().known_sources)


def remember_known_source(file_instance_id: str, direction: str) -> None:
    """Remember that files carrying *file_instance_id* come from *direction*."""
    if direction not in SOURCE_DIRECTIONS:
        raise ValueError(f"direction must be one of {sorted(SOURCE_DIRECTIONS)}, got {direction!r}")
    if not file_instance_id:
        raise ValueError("file_instance_id must be non-empty")
    with get_store().transaction():
        record = _read_record()
        known = {**record.known_sources, file_instance_id: direction}
        _write(replace(record, known_sources=known))
