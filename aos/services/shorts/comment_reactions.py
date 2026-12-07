"""Shared comment-reaction authorization and transactional locking."""
from __future__ import annotations

import frappe

from aos.services.accounts.identity import normalize_public_account_id
from aos.services.accounts.serializers import serialize_internal_identity_map
from aos.services.social.repository import SocialRepository
from aos.services.social.serializers import relationship_map

from .errors import ShortsError, ShortsNotFoundError, ShortsPermissionError
from .identity import COMMENT_ID_RE
from .policy import filter_viewable_rows

LIKE = "AOS Short Comment Like"
DISLIKE = "AOS Short Comment Dislike"


def active_account(user: str) -> str:
    identity = serialize_internal_identity_map([user]).get(user) or {}
    account = normalize_public_account_id(identity.get("account_id"))
    if not account or not identity.get("enabled") or identity.get("is_deleted") or identity.get("account_status") != "Active":
        raise ShortsPermissionError("An active AOS account is required.")
    return account


def _comment_row(comment_id: str, *, lock: bool):
    if lock:
        rows = frappe.db.sql(
            """SELECT name, short, user, parent_comment, root_comment, status, like_count
               FROM `tabAOS Short Comment` WHERE name=%s FOR UPDATE""",
            (comment_id,), as_dict=True,
        )
        return rows[0] if rows else None
    return frappe.db.get_value(
        "AOS Short Comment", comment_id,
        ["name", "short", "user", "parent_comment", "root_comment", "status", "like_count"], as_dict=True,
    )


def authorized_comment(comment_id: str, viewer: str, *, lock: bool = False):
    """Use root-before-target lock order, shared with comment soft deletion.

    A mutation locks the parent Short after the thread so publication changes
    cannot race the reaction's lifecycle check. Reads never acquire write locks.
    """
    if not COMMENT_ID_RE.fullmatch(comment_id):
        raise ShortsError("Invalid comment identifier.", code="SHORTS_INVALID_IDENTIFIER")
    active_account(viewer)
    initial = _comment_row(comment_id, lock=False)
    if not initial:
        raise ShortsNotFoundError("Comment unavailable.")
    root_id = str(initial.root_comment or initial.name)
    thread = _comment_row(root_id, lock=lock)
    comment = thread if root_id == comment_id else _comment_row(comment_id, lock=lock)
    if (not thread or not comment or thread.status != "active" or comment.status != "active"
        or thread.short != comment.short or str(comment.root_comment or comment.name) != root_id):
        raise ShortsNotFoundError("Comment unavailable.")
    # Check the entire ancestor chain, not just the immediate parent. The
    # root lock also serializes concurrent subtree deletion for mutations.
    authors = {str(comment.user), str(thread.user)}
    seen = {comment_id}
    ancestor = comment
    while ancestor.name != root_id:
        parent_id = str(ancestor.parent_comment or "")
        if not parent_id or parent_id in seen:
            raise ShortsNotFoundError("Comment unavailable.")
        seen.add(parent_id)
        ancestor = thread if parent_id == root_id else _comment_row(parent_id, lock=lock)
        if (not ancestor or ancestor.status != "active" or ancestor.short != comment.short
            or str(ancestor.root_comment or ancestor.name) != root_id):
            raise ShortsNotFoundError("Comment unavailable.")
        authors.add(str(ancestor.user))
    if thread.parent_comment:
        raise ShortsNotFoundError("Comment unavailable.")
    if lock:
        rows = frappe.db.sql(
            """SELECT name, owner, lifecycle_status, processing_status, moderation_status, audience
               FROM `tabAOS Short` WHERE name=%s FOR UPDATE""",
            (comment.short,), as_dict=True,
        )
        short = rows[0] if rows else None
    else:
        short = frappe.db.get_value(
            "AOS Short", comment.short,
            ["name", "owner", "lifecycle_status", "processing_status", "moderation_status", "audience"],
            as_dict=True,
        )
    if not short or not filter_viewable_rows([short], viewer=viewer):
        raise ShortsNotFoundError("Comment unavailable.")
    # Neither a block with the comment author nor a block with the thread
    # author may be bypassed through a known comment ID.
    targets = sorted(authors - {viewer})
    if targets:
        identities = serialize_internal_identity_map(targets)
        relations = relationship_map(repository=SocialRepository(), viewer=viewer, targets=targets, identities=identities)
        for target in targets:
            identity = identities.get(target) or {}
            relation = relations.get(target) or {}
            if (not identity.get("enabled") or identity.get("is_deleted") or identity.get("account_status") != "Active"
                or relation.get("is_blocked") or not relation.get("can_view_profile")):
                raise ShortsNotFoundError("Comment unavailable.")
    return comment


def reaction_name(doctype: str, comment_id: str, user: str) -> str | None:
    if doctype not in (LIKE, DISLIKE):
        raise ValueError("Unsupported comment reaction")
    # A locking read is necessary even after taking the thread lock: an
    # earlier consistent read may have established an older MVCC snapshot.
    rows = frappe.db.sql(
        f"SELECT name FROM `tab{doctype}` WHERE comment=%s AND user=%s FOR UPDATE",
        (comment_id, user),
    )
    return rows[0][0] if rows else None


def validate_insert(doc, *, opposite: str) -> None:
    """Also protect direct Document inserts; clients use the service actions."""
    authorized_comment(str(doc.comment or ""), str(doc.user or ""), lock=True)
    if reaction_name(opposite, doc.comment, doc.user):
        raise ShortsError("Remove the opposite reaction first.", code="SHORTS_INVALID_STATE")


def delete_reaction(doctype: str, name: str, comment_id: str, user: str) -> None:
    """Delete the locked relation without a stale document/snapshot lookup.

    The only deletion hook on these private relation DocTypes is the counter
    adjustment, performed here in the same transaction.
    """
    if doctype not in (LIKE, DISLIKE):
        raise ValueError("Unsupported comment reaction")
    field = "like_count" if doctype == LIKE else "dislike_count"
    frappe.db.sql(
        f"DELETE FROM `tab{doctype}` WHERE name=%s AND comment=%s AND user=%s",
        (name, comment_id, user),
    )
    if int(frappe.db.sql("SELECT ROW_COUNT()")[0][0]) != 1:
        raise RuntimeError("Locked comment reaction disappeared")
    frappe.db.sql(
        f"UPDATE `tabAOS Short Comment` SET {field}=GREATEST(COALESCE({field},0)-1,0) WHERE name=%s",
        (comment_id,),
    )
