"""Notion Sync Diff - Smart diff generation and execution for Notion blocks.

Provides content-based diff generation using SequenceMatcher to produce
minimal operations when synchronizing local blocks with Notion pages.
"""

import copy
import hashlib
import logging
from difflib import SequenceMatcher
from typing import Any

from notion_sync.client import RateLimitedNotionClient
from notion_sync.extract import (
    HEADING_TYPES,
    TEXT_BLOCK_TYPES,
    extract_block_text,
    extract_code_identity,
    extract_link_identity,
    extract_mention_identity,
)
from notion_sync.utils import (
    NUMBERED_LIST_READ_ONLY_FIELDS,
    is_signed_file_url,
    prepare_image_for_api,
)

logger = logging.getLogger(__name__)

# Block types that can only have rich_text updated (not full content)
# These require special handling to avoid Notion API errors:
# - callout: icon property requires special handling
# - toggle: "Cannot remove toggle...children first" error
# - heading_*: is_toggleable triggers error even when false
_RICH_TEXT_ONLY_BLOCKS = frozenset({"callout", "toggle", *HEADING_TYPES})

# Block types that contain files/external resources.
# PATCH /v1/blocks/{id} CAN update the media source (verified against the
# OpenAPI spec 2026-08-28: image/video/pdf/audio take
# updateMediaContentWithFileAndCaptionRequest, file takes
# updateMediaContentWithFileNameAndCaptionRequest — external/file_upload,
# caption, and for file blocks also name). The pre-2026-08 caption-only rule
# left a broken slave file block un-healable forever: a hash mismatch produced
# UPDATE (same type), the caption-only PATCH was a no-op, and the block kept
# its expiring signed-S3 'external' URL (the n8n .json incident).
# _sanitize_for_update writes the source only when it is write-safe:
# 'file_upload', or 'external' NOT pointing at Notion's signed storage.
_FILE_BASED_BLOCKS = frozenset([
    "image", "video", "pdf", "file", "audio"
])

# Block types with immutable structure properties
# These blocks have structural properties that cannot be updated after creation
# Only their children can be modified (via recursive diff)
_STRUCTURE_ONLY_BLOCKS = frozenset([
    "table",  # table_width, has_column_header, has_row_header are immutable
              # Error: "body.table.table_width should be not present, instead was `3`"
    "tab",  # tab: {} is empty; content is in paragraph children
    "meeting_notes",  # read-only: cannot create, update, or delete via API
    # NOTE: numbered_list_item is NOT here - list_start_index is stripped before patch
])

# Block types that cannot be created or re-added via the Notion API.
# child_database / child_page: deleting would cause permanent data loss
# meeting_notes: read-only structure block, cannot be created via API
# unsupported: Notion returns this type for block types the API doesn't expose
#   (e.g. "button"). They are read-only from the API perspective — we cannot
#   create, update, or re-insert them. Passing them in a blocks.children array
#   causes a Notion validation error ("should be defined, instead was undefined")
#   because the API does not know the "unsupported" type.
_NON_CREATABLE = frozenset({"child_database", "child_page", "meeting_notes", "unsupported"})
# Public alias: consumers that build positional master<->slave maps must skip
# exactly the types this module refuses to write, or their indexes drift.
NON_CREATABLE_TYPES = _NON_CREATABLE

# Block types with a writable `color` property whose value must feed the content
# hash (SPEC-BLOCK-STYLE-001-M3). Without this, a master-side style-only edit
# (color change) produces an identical hash — change detection never surfaces it
# and the slave silently keeps its old color. `callout` is handled separately in
# create_content_hash because it additionally hashes its `icon`.
_COLOR_BEARING_TYPES = TEXT_BLOCK_TYPES - {"callout"}


def _is_synced_copy(block: dict[str, Any]) -> bool:
    """Check if a block is a synced copy (read-only reference to original).

    Synced blocks work as follows:
    - Original synced block: type="synced_block", synced_block.synced_from=None (can update)
    - Synced copy: type="synced_block", synced_block.synced_from={block_id} (read-only)

    Args:
        block: A Notion block dictionary.

    Returns:
        True if block is a synced copy (cannot be updated), False otherwise.
    """
    if block.get("type") != "synced_block":
        return False

    synced_from = block.get("synced_block", {}).get("synced_from")
    return synced_from is not None


# SPEC-ICON-001: the deterministic fallback for callout icons that cannot be
# represented via the write API. M0 probe (2026-07-16, live): Notion rejects
# `file_upload` icons on callout blocks with HTTP 400 on BOTH
# blocks.children.append AND blocks.update ("File upload icons are not
# supported for this block type") — so a master's uploaded icon has NO
# full-fidelity write representation. Convergence-critical: this exact emoji
# joins the `file:None` hash equivalence class in create_content_hash.
CALLOUT_ICON_FALLBACK_EMOJI = "⚠️"

# Callout icon types the write API accepts as-is (subject to the signed-URL
# check for `external`). "icon" is Notion's native built-in icon type
# ({"type": "icon", "icon": {"name": ..., "color": ...}}) — served for icons
# picked from the UI's Icons tab since ~2026 and writable per the API docs
# (developers.notion.com/reference/emoji-and-icon) and the M0 400 message
# ("Use emoji, external, custom_emoji, or icon instead").
_WRITE_SAFE_CALLOUT_ICON_TYPES = ("emoji", "external", "custom_emoji", "icon")


def _is_renderable_callout_icon(icon: dict | None) -> bool:
    """True if an icon *already on a slave block* renders in the Notion client.

    `file`/`file_upload` render fine when they exist on a block (they are
    workspace-hosted uploads) — they just cannot be *written* onto a callout.
    An `external` icon renders unless it points at signed (expiring) Notion
    file storage, which Notion accepts but never renders (SPEC-ICON-001).
    """
    if not isinstance(icon, dict):
        return False
    icon_type = icon.get("type")
    if icon_type == "emoji":
        return bool(icon.get("emoji"))
    if icon_type == "custom_emoji":
        return bool((icon.get("custom_emoji") or {}).get("id"))
    if icon_type == "file":
        return bool((icon.get("file") or {}).get("url"))
    if icon_type == "file_upload":
        return bool((icon.get("file_upload") or {}).get("id"))
    if icon_type == "external":
        url = (icon.get("external") or {}).get("url")
        return bool(url) and not is_signed_file_url(url)
    if icon_type == "icon":
        return bool((icon.get("icon") or {}).get("name"))
    return False


def resolve_callout_icon_for_write(
    icon: dict | None, old_icon: dict | None = None
) -> dict | None:
    """Decide the write representation of a callout icon. The ONE decision
    function for every path that writes callout icons (SPEC-ICON-001 M3).

    - Write-safe icons (emoji / custom_emoji / `external` with a public URL)
      pass through unchanged.
    - Unrepresentable icons (`file`, `file_upload`, `external` pointing at
      signed Notion file storage):
        - old_icon renderable → None (omit: Notion preserves the slave's
          existing icon — protects legacy uploaded icons and manual fixes)
        - otherwise → the deterministic fallback emoji (heals broken/missing
          icons; the only renderable representation the API accepts)
    - Malformed/absent icons → None (omit).

    Never performs I/O; never returns a `file_upload` icon or a signed-URL
    `external` icon.

    Args:
        icon: The icon from the (master) block being written.
        old_icon: The current icon on the slave block, if known (UPDATE path).
            Pass None on create/INSERT.
    """
    if not isinstance(icon, dict) or not icon.get("type"):
        return None

    icon_type = icon.get("type")
    if icon_type in _WRITE_SAFE_CALLOUT_ICON_TYPES:
        if icon_type == "external" and is_signed_file_url(
            (icon.get("external") or {}).get("url")
        ):
            pass  # signed URL: fall through to the unrepresentable branch
        elif icon_type == "icon" and _is_renderable_callout_icon(icon):
            # Normalize to the documented write shape ({name, color}) in case
            # the read API decorates it with extra fields.
            native = icon.get("icon") or {}
            normalized = {"name": native["name"]}
            if native.get("color"):
                normalized["color"] = native["color"]
            return {"type": "icon", "icon": normalized}
        elif _is_renderable_callout_icon(icon):
            return icon
        else:
            return None  # write-safe type but missing its value — omit

    if _is_renderable_callout_icon(old_icon):
        logger.debug(
            "Callout icon (type=%r) not writable; omitting from payload to "
            "preserve the slave's existing icon",
            icon_type,
        )
        return None

    logger.warning(
        "Callout icon (type=%r) has no writable representation and the slave "
        "icon is missing/broken — writing fallback emoji %r",
        icon_type,
        CALLOUT_ICON_FALLBACK_EMOJI,
    )
    return {"type": "emoji", "emoji": CALLOUT_ICON_FALLBACK_EMOJI}


def _prepare_callout_icon_for_update(
    block_content: dict,
    notion_token: str | None = None,
    old_icon: dict | None = None,
) -> dict:
    """Return a callout content dict with a write-safe icon for the UPDATE path.

    SPEC-ICON-001: delegates the icon decision to
    `resolve_callout_icon_for_write` with the old (slave) block's icon. The
    previous implementation converted 'file'-type icons to `file_upload` via
    re-upload — Notion rejects that on callout blocks with HTTP 400 (M0 probe,
    2026-07-16), so it could never have worked.

    The input dict is never mutated. Returns the original object unchanged
    when the icon needs no change, so callers can pass the result straight to
    `_sanitize_for_update`.

    Args:
        block_content: The callout's content dict (e.g. block["callout"]).
        notion_token: Unused; kept for call-site compatibility.
        old_icon: The icon currently on the slave block (op["notion_block"]).
    """
    icon = block_content.get("icon")
    if not isinstance(icon, dict):
        return block_content

    resolved = resolve_callout_icon_for_write(icon, old_icon=old_icon)
    if resolved == icon:
        return block_content

    converted = dict(block_content)
    if resolved is None:
        converted.pop("icon", None)
    else:
        converted["icon"] = resolved
    return converted


def _sanitize_for_update(block_type: str, block_content: dict) -> dict:
    """Sanitize block content for Notion UPDATE API.

    Single source of truth for all block type sanitization during UPDATE
    operations. Returns the update_data dict ready for client.update_block().

    Rules by block type:
    - _RICH_TEXT_ONLY_BLOCKS: restricted to rich_text + heading props (is_toggleable, color)
    - _FILE_BASED_BLOCKS: caption only
    - numbered_list_item: strip NUMBERED_LIST_READ_ONLY_FIELDS, children
    - synced_block: null synced_from, strip children
    - column: strip width_ratio >= 1, strip children
    - default: strip children, strip icon (non-callout)

    Note: table blocks are in _STRUCTURE_ONLY_BLOCKS and should be skipped
    BEFORE calling this function (they cannot be updated at all).

    Args:
        block_type: The Notion block type string (e.g. "paragraph", "heading_1").
        block_content: The block type content dict (e.g. block["paragraph"]).
            This dict is NOT mutated — a copy is made internally.

    Returns:
        Dict ready for client.update_block(data=...), e.g. {"paragraph": {...}}.
    """
    if block_type in _RICH_TEXT_ONLY_BLOCKS:
        restricted = {"rich_text": block_content.get("rich_text", [])}
        if block_type in HEADING_TYPES:
            if "is_toggleable" in block_content:
                restricted["is_toggleable"] = block_content["is_toggleable"]
            if "color" in block_content:
                restricted["color"] = block_content["color"]
        elif block_type == "toggle":
            # SPEC-BLOCK-STYLE-001-M2: toggle color was silently dropped here —
            # it fell through the restricted branch without color being re-added,
            # so a master-side color change never reached the slave.
            if "color" in block_content:
                restricted["color"] = block_content["color"]
        elif block_type == "callout":
            # SPEC-BLOCK-STYLE-001-M2: callout color AND icon were both dropped.
            # `icon` here must already be write-safe (emoji/external/custom_emoji,
            # or a re-uploaded file_upload) — a 'file'-type icon carries an
            # expiring S3 URL and must be pre-converted by the caller via
            # `_prepare_callout_icon_for_update` before reaching this function
            # (this stays a pure dict-shaper with no I/O, R2.2).
            if "color" in block_content:
                restricted["color"] = block_content["color"]
            if block_content.get("icon"):
                restricted["icon"] = block_content["icon"]
        return {block_type: restricted}

    if block_type in _FILE_BASED_BLOCKS:
        restricted = {"caption": block_content.get("caption", [])}
        media_type = block_content.get("type")
        media_value = block_content.get(media_type) if media_type else None
        # Write the media source only when it is write-safe. A 'file_upload' id
        # is always safe. An 'external' URL is safe unless it points at Notion's
        # signed storage — writing that would be accepted but expire within
        # ~1 hour (the written-but-invisible failure mode). Hosted 'file'
        # content (expiring URL + expiry_time) is never writable: callers must
        # pre-convert via re-upload; until then, caption-only as before.
        source_is_safe = (
            media_type == "file_upload" and isinstance(media_value, dict)
        ) or (
            media_type == "external"
            and isinstance(media_value, dict)
            and not is_signed_file_url(media_value.get("url"))
        )
        if source_is_safe:
            # NOTE: no "type" discriminator — PATCH rejects it with
            # 'body.<block_type>.type should be not present' (probed 2026-08-28).
            restricted[media_type] = media_value
            if block_type == "file" and block_content.get("name"):
                restricted["name"] = block_content["name"]
        return {block_type: restricted}

    # All remaining types need a mutable copy
    clean = block_content.copy()

    if block_type == "numbered_list_item":
        for field in NUMBERED_LIST_READ_ONLY_FIELDS:
            clean.pop(field, None)
        clean.pop("children", None)
        return {block_type: clean}

    if block_type == "synced_block":
        if "synced_from" in clean:
            clean["synced_from"] = None
        clean.pop("children", None)
        return {block_type: clean}

    if block_type == "column":
        if clean.get("width_ratio", 0) >= 1:
            clean.pop("width_ratio", None)
        clean.pop("children", None)
        return {block_type: clean}

    # Default: strip children + icon
    clean.pop("children", None)
    clean.pop("icon", None)
    return {block_type: clean}


def create_content_hash(block: dict[str, Any]) -> str:
    """Create a stable hash for a Notion block based on its content.

    Used for content-based matching in generate_diff.
    Includes: type, text content, block-specific properties (checked for to_do,
    language for code, width for column), color, callout icon, and rich_text
    link identity.
    Excludes: id, timestamps, user info (volatile).

    AI-CONTEXT: This hash gates BOTH diff paths and Herald's change detection.
    Any content dimension NOT folded in here is silently un-syncable AND
    un-healable (found 3×: color, callout icon, links). When adding a
    propagating dimension, fold it here (only when non-default/present, to
    avoid a rebaseline flood) AND add a case to tests/test_content_hash_contract.py.
    See herald docs/patterns/notion.md#notion-content-hash-contract.

    Args:
        block: A Notion block dictionary.

    Returns:
        First 16 characters of SHA256 hash of normalized content.
    """
    block_type = block.get("type", "unknown")

    # Extract text content
    text = extract_block_text(block)

    # Block-specific properties that affect identity
    extras = ""
    if block_type == "to_do":
        type_data = block.get(block_type, {})
        extras = f":checked={type_data.get('checked', False)}"
    elif block_type == "code":
        type_data = block.get(block_type, {})
        extras = f":lang={type_data.get('language', 'plain text')}"
    elif block_type == "column":
        type_data = block.get(block_type, {})
        width_ratio = type_data.get("width_ratio")
        if width_ratio is not None:
            extras = f":width={width_ratio}"

    # SPEC-BLOCK-STYLE-001-M3: fold `color` (all color-bearing types) and the
    # callout `icon` into the hash so a master-side style-only edit is detected.
    # A "default" color is omitted so unstyled blocks keep their pre-M3 hash
    # (avoids a phantom-diff flood on rebaseline for the common case).
    if block_type in _COLOR_BEARING_TYPES:
        color = block.get(block_type, {}).get("color", "default")
        if color != "default":
            extras += f":color={color}"
        # Fold heading toggle-ability so a plain-heading master can heal a slave
        # that (historically) has a toggle-heading with identical text — without
        # this, such blocks hash equal, KEEP forever, and the toggle state is
        # un-syncable. Folded only when True so plain headings keep their
        # pre-existing hash (no rebaseline flood — same rationale as color).
        if block_type in HEADING_TYPES:
            if block.get(block_type, {}).get("is_toggleable", False):
                extras += ":toggleable=true"
    elif block_type == "callout":
        callout_data = block.get(block_type, {})
        color = callout_data.get("color", "default")
        if color != "default":
            extras += f":color={color}"
        icon = callout_data.get("icon")
        if isinstance(icon, dict):
            icon_type = icon.get("type")
            if icon_type == "emoji":
                icon_value = icon.get("emoji")
                # SPEC-ICON-001: the fallback emoji is the write representation
                # of an uploaded master icon (Notion 400s file_upload icons on
                # callouts, M0 probe 2026-07-16). Canonicalize it into the same
                # class as 'file'/'file_upload' so a healed/created slave KEEPs
                # against its master instead of phantom-updating forever. The
                # emoji also leaks into `text` via extract_block_text's icon
                # prefix — strip that too, or the canonicalization is moot.
                if icon_value == CALLOUT_ICON_FALLBACK_EMOJI:
                    icon_type, icon_value = "file", None
                    prefix = f"{CALLOUT_ICON_FALLBACK_EMOJI} "
                    if text.startswith(prefix):
                        text = text[len(prefix):]
                    elif text == CALLOUT_ICON_FALLBACK_EMOJI:
                        text = ""
            elif icon_type == "external":
                icon_value = (icon.get("external") or {}).get("url")
            elif icon_type == "custom_emoji":
                icon_value = (icon.get("custom_emoji") or {}).get("id")
            elif icon_type == "icon":
                # Native built-in icon: stable identity is name + color
                # (color defaults to gray per the API docs).
                native = icon.get("icon") or {}
                icon_value = f"{native.get('name')}/{native.get('color') or 'gray'}"
            elif icon_type == "file_upload":
                # SPEC-ICON-001: same equivalence class as 'file' — upload ids
                # differ per upload for identical bytes, and a file_upload icon
                # on a slave is "the uploaded master icon, represented".
                icon_type, icon_value = "file", None
            else:
                # 'file'-type icons carry only an expiring S3 URL (no stable id).
                # Deliberately NOT hashed — it would make the hash volatile on
                # every re-fetch (same rationale as extractor.py's
                # _VOLATILE_BLOCK_KEYS). A file->emoji swap or icon add/remove is
                # still caught via icon_type; a file->different-file swap is not.
                icon_value = None
            extras += f":icon={icon_type}:{icon_value}"

    # SPEC-LINK-002-M1: fold a normalized link identity so a link-only change
    # (add / remove / retarget of a rich_text link) is detectable. Appended only
    # when the block has linked runs, so linkless blocks keep their pre-LINK-002
    # hash (no rebaseline flood — same rationale as the non-default color/icon
    # fold above).
    link_ident = extract_link_identity(block)
    if link_ident:
        extras += f":links={link_ident}"

    # SPEC-EMOJI-001-M5 (Herald): fold custom-emoji mention identity so a
    # mention-vs-literal-shortcode difference is detectable — their plain text
    # is identical (":sa-flag:"), so without this fold a slave that lost the
    # mention hashes equal to a master that has it and is KEEP'd forever.
    # Appended only when custom-emoji mentions are present (no rebaseline
    # flood — same rationale as the link fold above).
    mention_ident = extract_mention_identity(block)
    if mention_ident:
        extras += f":mentions={mention_ident}"

    # Fold inline-code identity so a formatting-only change between code and
    # plain/bold text is detectable (Herald, Call notifications NL, 2026-11-24).
    # Appended only when the block has code runs, so blocks without inline
    # code keep their pre-fix hash (no rebaseline flood, same rationale as the
    # link and mention folds above).
    code_ident = extract_code_identity(block)
    if code_ident:
        extras += f":code={code_ident}"

    # Create normalized string and hash
    normalized = f"{block_type}:{text}{extras}"
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


def generate_diff(
    old_blocks: list[dict[str, Any]],
    new_blocks: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Generate list of operations using content-based matching.

    Uses difflib.SequenceMatcher to match blocks by content hash instead of position.
    This produces minimal operations when blocks are inserted/deleted at any position.

    **USE THIS WHEN:**
    - Pages have different structures (different number of blocks)
    - You're adding, removing, or reordering blocks
    - Syncing content from external sources (markdown, tests, etc.)
    - Block structures may not match

    **DON'T USE THIS WHEN:**
    - Both pages have identical structure (same block IDs at same positions)
    - You only need to update text content (use generate_recursive_diff instead)

    Args:
        old_blocks: Current blocks in Notion (notion_blocks).
        new_blocks: Desired blocks to sync to (local_blocks).

    Returns:
        List of operation dicts with:
        - op: "KEEP" | "UPDATE" | "REPLACE" | "INSERT" | "DELETE"
        - notion_block_id: ID of Notion block (None for INSERT)
        - notion_block: Full Notion block (for type checks and synced-copy detection)
        - local_block: Local block data (None for DELETE; matched new block for KEEP, UPDATE,
            INSERT, REPLACE)
        - index: Position in the final result
    """
    # Create hashes for all blocks
    old_hashes = [create_content_hash(b) for b in old_blocks]
    new_hashes = [create_content_hash(b) for b in new_blocks]

    # Use SequenceMatcher to find optimal matching
    matcher = SequenceMatcher(None, old_hashes, new_hashes, autojunk=False)

    ops: list[dict[str, Any]] = []
    result_index = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            # Blocks match - keep them
            # local_block is included so callers (e.g. execute_tree_sync) can access
            # the desired children state even for structurally-unchanged blocks.
            for ni, li in zip(range(i1, i2), range(j1, j2)):
                ops.append({
                    "op": "KEEP",
                    "notion_block_id": old_blocks[ni]["id"],
                    "notion_block": old_blocks[ni],
                    "local_block": new_blocks[li],
                    "index": result_index
                })
                result_index += 1

        elif tag == "replace":
            # Content changed at these positions
            # Check if types match (UPDATE) or differ (REPLACE)
            old_range = list(range(i1, i2))
            new_range = list(range(j1, j2))

            # Process pairs first
            for ni, li in zip(old_range, new_range):
                old_block = old_blocks[ni]
                new_block = new_blocks[li]

                if old_block.get("type") == new_block.get("type"):
                    # Same type, different content - update
                    ops.append({
                        "op": "UPDATE",
                        "notion_block_id": old_block["id"],
                        "notion_block": old_block,
                        "local_block": new_block,
                        "index": result_index
                    })
                else:
                    # Different type - replace
                    ops.append({
                        "op": "REPLACE",
                        "notion_block_id": old_block["id"],
                        "notion_block": old_block,
                        "local_block": new_block,
                        "index": result_index
                    })
                result_index += 1

            # Handle unmatched old blocks (delete)
            for ni in old_range[len(new_range):]:
                ops.append({
                    "op": "DELETE",
                    "notion_block_id": old_blocks[ni]["id"],
                    "notion_block": old_blocks[ni],
                    "local_block": None,
                    "index": result_index
                })
                # Don't increment result_index for DELETE

            # Handle unmatched new blocks (insert)
            for li in new_range[len(old_range):]:
                ops.append({
                    "op": "INSERT",
                    "notion_block_id": None,
                    "notion_block": None,
                    "local_block": new_blocks[li],
                    "index": result_index
                })
                result_index += 1

        elif tag == "delete":
            # Blocks only in old - delete them
            for ni in range(i1, i2):
                ops.append({
                    "op": "DELETE",
                    "notion_block_id": old_blocks[ni]["id"],
                    "notion_block": old_blocks[ni],
                    "local_block": None,
                    "index": result_index
                })
                # Don't increment result_index for DELETE

        elif tag == "insert":
            # Blocks only in new - insert them
            for li in range(j1, j2):
                ops.append({
                    "op": "INSERT",
                    "notion_block_id": None,
                    "notion_block": None,
                    "local_block": new_blocks[li],
                    "index": result_index
                })
                result_index += 1

    return ops


def generate_recursive_diff(
    old_blocks: list[dict[str, Any]],
    new_blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Generate UPDATE operations by recursively comparing block trees.

    Unlike generate_diff which only compares top-level blocks, this function
    walks both trees in parallel and compares content at every level.

    **USE THIS WHEN:**
    - Both pages have identical structure (same block IDs at same positions)
    - You only need to update content (not add/remove/reorder blocks)
    - new_blocks is a modified copy of old_blocks (same structure, different content)

    **DON'T USE THIS WHEN:**
    - Pages have different structures → Use generate_diff instead
    - You need to add, remove, or reorder blocks → Use generate_diff instead
    - Syncing between different pages → Use generate_diff instead

    **WARNING:**
    If structures don't match, this function will return an empty list (0 operations)
    because it assumes identical block IDs at identical positions.

    **TYPICAL USE CASE:**
    When you fetch a page, modify only the content in a copy, and want to sync
    those content changes back. For example: translation workflows, bulk text updates,
    content replacement, property changes.

    Example workflow:
    ```python
    # 1. Fetch original blocks
    original = fetch_blocks_recursive(client, page_id)

    # 2. Create modified copy (same structure, different content)
    modified = copy.deepcopy(original)
    # ... modify text/properties in modified, keep IDs unchanged ...

    # 3. Generate UPDATE operations only
    ops = generate_recursive_diff(original, modified)

    # 4. Execute updates
    execute_recursive_diff(client, ops)
    ```

    Args:
        old_blocks: Current blocks in Notion (with _children from recursive fetch).
        new_blocks: Modified copy with same structure, different content.

    Returns:
        List of UPDATE operation dicts for all blocks with changed content.
        Each operation has:
        - op: "UPDATE"
        - notion_block_id: Block ID to update
        - notion_block: Original block (for reference)
        - local_block: New block with modified content
        - path: Human-readable path like "0", "0.children.1"
    """
    ops: list[dict[str, Any]] = []

    def compare_recursive(
        old_list: list[dict[str, Any]],
        new_list: list[dict[str, Any]],
        path_prefix: str = "",
    ) -> None:
        """Recursively compare blocks and collect UPDATE ops."""
        if len(old_list) != len(new_list):
            location = f"'{path_prefix}'" if path_prefix else "root"
            raise ValueError(
                f"Structure mismatch at {location}: "
                f"old has {len(old_list)} blocks, new has {len(new_list)} blocks. "
                "generate_recursive_diff requires identical structure "
                "(same block count at every level). "
                "Use execute_tree_sync for structural changes."
            )
        for i, (old_block, new_block) in enumerate(zip(old_list, new_list)):
            path = f"{path_prefix}{i}" if path_prefix else str(i)

            # Compare content hashes
            old_hash = create_content_hash(old_block)
            new_hash = create_content_hash(new_block)

            if old_hash != new_hash:
                # Content changed - add UPDATE op
                ops.append({
                    "op": "UPDATE",
                    "notion_block_id": old_block.get("id"),
                    "notion_block": old_block,
                    "local_block": new_block,
                    "path": path,
                })

            # Recurse into children
            old_children = old_block.get("_children", [])
            new_children = new_block.get("_children", [])

            if old_children and new_children:
                compare_recursive(
                    old_children,
                    new_children,
                    f"{path}.children.",
                )

    compare_recursive(old_blocks, new_blocks)

    logger.info(f"Recursive diff found {len(ops)} blocks to update")
    return ops


def execute_recursive_diff(
    client: RateLimitedNotionClient,
    ops: list[dict[str, Any]],
    dry_run: bool = False,
    notion_token: str | None = None,
) -> dict[str, int]:
    """Execute recursive diff operations (UPDATE only).

    **USE WITH:** generate_recursive_diff output only
    **NOT FOR:** generate_diff output (use execute_diff instead)

    This function only handles UPDATE operations. If you pass operations
    from generate_diff (which includes INSERT/DELETE), they will be skipped
    with a warning.

    Args:
        client: RateLimitedNotionClient instance for API calls.
        ops: List of UPDATE operations from generate_recursive_diff.
        dry_run: If True, only count operations without executing.
        notion_token: Optional Notion token. When provided, a callout block's
            'file'-type icon is re-uploaded to a permanent file_upload before
            the UPDATE (SPEC-BLOCK-STYLE-001-M2). Without it, a 'file' icon
            falls back to its expiring external URL.

    Returns:
        Stats dict with counts: {updated, skipped}
    """
    stats = {"updated": 0, "skipped": 0}
    total_ops = len(ops)

    # Log progress every 20 blocks
    progress_interval = 20

    for i, op in enumerate(ops):
        if op["op"] != "UPDATE":
            logger.warning(f"Unexpected operation type: {op['op']}")
            continue

        block_id = op["notion_block_id"]
        local_block = op["local_block"]
        path = op.get("path", "unknown")

        if dry_run:
            old_text = _truncate(extract_block_text(op["notion_block"]), 30)
            new_text = _truncate(extract_block_text(local_block), 30)
            logger.info(f"[DRY-RUN] Would update {path}: '{old_text}' -> '{new_text}'")
            stats["updated"] += 1
            continue

        # Get block type early for checks
        local_type = local_block["type"]
        notion_type = op["notion_block"].get("type")

        # Check for synced copies (read-only blocks)
        if op["notion_block"] and _is_synced_copy(op["notion_block"]):
            logger.debug(f"Skipping synced copy block at {path} - read-only reference to original")
            stats["skipped"] += 1
            continue

        # Check for structure-only blocks (immutable structural properties)
        if local_type in _STRUCTURE_ONLY_BLOCKS:
            logger.debug(
                "Skipping %s block at %s - structural properties are immutable",
                local_type, path,
            )
            stats["skipped"] += 1
            continue

        # Execute update
        try:

            # Check for block type mismatch (master vs slave structure difference)
            if local_type != notion_type:
                logger.warning(
                    f"Block type mismatch at {path}: local={local_type}, notion={notion_type}. "
                    "Skipping - slave page structure differs from master."
                )
                if "type_mismatch" not in stats:
                    stats["type_mismatch"] = 0
                stats["type_mismatch"] += 1
                continue

            block_content = local_block[local_type]
            if local_type == "callout":
                old_content = (op["notion_block"] or {}).get(notion_type) or {}
                block_content = _prepare_callout_icon_for_update(
                    block_content,
                    notion_token=notion_token,
                    old_icon=old_content.get("icon"),
                )
            update_data = _sanitize_for_update(local_type, block_content)

            client.update_block(block_id=block_id, data=update_data)
            stats["updated"] += 1
            logger.debug(f"Updated block at {path}")

            # Log progress every N blocks
            if (i + 1) % progress_interval == 0 or (i + 1) == total_ops:
                logger.info(f"Diff progress: {i + 1}/{total_ops} blocks processed")
        except Exception as e:
            logger.error(f"Failed to update block at {path}: {e}")
            raise

    return stats


def execute_tree_sync(
    client: RateLimitedNotionClient,
    old_blocks: list[dict[str, Any]],
    new_blocks: list[dict[str, Any]],
    parent_id: str,
    dry_run: bool = False,
    notion_token: str | None = None,
) -> dict[str, int]:
    """Sync a block tree recursively using generate_diff at every nesting level.

    Handles structural changes (add/remove/reorder) at ALL nesting levels, not
    just the top level. Correctly handles blocks moving between nesting levels
    (e.g., top-level blocks becoming children of a heading after a restructure).

    **USE THIS FOR:**
    - Force-retranslate (master structure may have changed since slave was created)
    - Full page sync after structural master changes
    - Any sync where child block counts may differ between old and new

    **USE generate_recursive_diff + execute_recursive_diff FOR:**
    - Content-only updates where structure is guaranteed identical (10x faster,
      e.g. normal translation sync of an already-cloned page)

    **Why not generate_recursive_diff for children:**
    generate_recursive_diff uses zip() and silently drops extra blocks when
    new_children has more items than old_children. This causes data loss when
    blocks have moved from top-level into nested positions. execute_tree_sync
    uses generate_diff at every level, which handles INSERT/DELETE/REPLACE.

    Args:
        client: RateLimitedNotionClient instance for API calls.
        old_blocks: Current blocks in Notion (from fetch_blocks_recursive, with _children).
        new_blocks: Desired blocks (translated/modified, with _children populated).
        parent_id: Notion ID of the parent page or block to sync into.
        dry_run: If True, only count operations without executing.
        notion_token: Optional Notion API token for callout icon re-upload.

    Returns:
        Aggregated stats dict: {kept, updated, inserted, deleted, replaced, ...}
    """
    # Sync this level
    ops = generate_diff(old_blocks, new_blocks)
    stats = execute_diff(client, ops, parent_id, dry_run=dry_run, notion_token=notion_token)

    # When execute_diff performed a full reorder (delete-all + reinsert-all), blocks
    # were re-inserted via _prepare_block_for_api which limits inline children to
    # 2 levels (Notion API constraint). Children at depth 3+ were stripped and need
    # a separate sync pass.
    if stats.pop("reordered", False):
        if not dry_run:
            # Re-fetch parent to get the newly inserted blocks with their Notion IDs.
            # Then sync children of each block — a no-op for shallow blocks (no changes
            # detected), but fixes depth-3+ blocks whose children were stripped inline.
            from notion_sync.fetch import fetch_blocks_recursive
            current_blocks = fetch_blocks_recursive(client, parent_id)
            post_ops = generate_diff(current_blocks, new_blocks)
            for op in post_ops:
                if op["op"] != "KEEP":
                    # After a clean reorder all blocks should match; skip unexpected diffs
                    logger.debug("Unexpected post-reorder op %s — skipping child sync", op["op"])
                    continue
                notion_block = op["notion_block"]
                local_block = op["local_block"]
                if local_block is None:
                    continue
                old_children = notion_block.get("_children", [])
                new_children = local_block.get("_children", [])
                if not new_children:
                    continue
                child_stats = execute_tree_sync(
                    client=client,
                    old_blocks=old_children,
                    new_blocks=new_children,
                    parent_id=notion_block["id"],
                    dry_run=dry_run,
                    notion_token=notion_token,
                )
                for k, v in child_stats.items():
                    stats[k] = stats.get(k, 0) + v
        return stats

    def _has_deep_children(block: dict, d: int = 0) -> bool:
        """Return True if block has _children at depth >= 2 (would be depth 3+ inline)."""
        if d >= 2:
            return bool(block.get("_children"))
        return any(_has_deep_children(c, d + 1) for c in block.get("_children", []))

    # Recurse into children of KEEP and UPDATE blocks.
    # INSERT/REPLACE include children up to depth 2 inline (Notion API limit);
    # depth 3+ children are synced in the post-pass below.
    # DELETE removes everything recursively.
    for op in ops:
        if op["op"] not in ("KEEP", "UPDATE"):
            continue

        notion_block = op["notion_block"]
        local_block = op["local_block"]  # Always set: generate_diff includes local_block for KEEP

        if local_block is None:
            continue

        old_children = notion_block.get("_children", [])
        new_children = local_block.get("_children", [])

        if not old_children and not new_children:
            continue

        # Safety: if a heading needs children but isn't toggleable on the
        # Notion side, flip is_toggleable=True before attempting child sync.
        notion_type = notion_block.get("type", "")
        if (
            notion_type in HEADING_TYPES
            and new_children
            and not notion_block.get(notion_type, {}).get("is_toggleable", False)
            and not dry_run
        ):
            logger.info(
                "Setting is_toggleable=True on %s %s before syncing children",
                notion_type, notion_block["id"][:12],
            )
            existing_content = notion_block.get(notion_type, {})
            client.update_block(
                block_id=notion_block["id"],
                data={notion_type: {
                    "rich_text": existing_content.get("rich_text", []),
                    "is_toggleable": True,
                }},
            )

        child_stats = execute_tree_sync(
            client=client,
            old_blocks=old_children,
            new_blocks=new_children,
            parent_id=notion_block["id"],
            dry_run=dry_run,
            notion_token=notion_token,
        )

        for k, v in child_stats.items():
            stats[k] = stats.get(k, 0) + v

    # Post-sync for INSERT/REPLACE ops: handle depth-3+ children that were stripped
    # from inline insertion by _prepare_block_for_api's depth limit. Without this pass,
    # depth-3+ children are silently missing from Notion after the insert.
    insert_replace_with_deep = [
        op for op in ops
        if op["op"] in ("INSERT", "REPLACE")
        and op.get("local_block") is not None
        and _has_deep_children(op["local_block"])
    ]
    if insert_replace_with_deep and not dry_run:
        # Re-fetch to get Notion IDs of the newly created blocks, then sync their children.
        from notion_sync.fetch import fetch_blocks_recursive
        current_blocks = fetch_blocks_recursive(client, parent_id)
        post_ops = generate_diff(current_blocks, new_blocks)
        for op in post_ops:
            if op["op"] != "KEEP":
                continue
            notion_block = op["notion_block"]
            local_block = op["local_block"]
            if local_block is None or not _has_deep_children(local_block):
                continue
            old_children = notion_block.get("_children", [])
            new_children = local_block.get("_children", [])
            if not new_children:
                continue
            child_stats = execute_tree_sync(
                client=client,
                old_blocks=old_children,
                new_blocks=new_children,
                parent_id=notion_block["id"],
                dry_run=dry_run,
                notion_token=notion_token,
            )
            for k, v in child_stats.items():
                stats[k] = stats.get(k, 0) + v

    return stats


def _delete_block_recursive(client: RateLimitedNotionClient, block_id: str) -> int:
    """Delete a block and all its children (bottom-up) using iterative approach.

    Notion API requires children to be deleted before their parent.
    This function uses a stack-based iterative approach to handle deep trees
    without risk of stack overflow.

    Args:
        client: RateLimitedNotionClient instance for API calls.
        block_id: ID of the block to delete.

    Returns:
        Number of blocks deleted (including children).
    """
    # Build a complete tree of block IDs to delete (depth-first).
    # The root block_id's own archived state is unknown here (we only ever
    # fetch *children*, never the block itself) — it defaults to False and
    # falls back to the archived-error detection below if it turns out to
    # already be archived.
    to_process = [block_id]
    order = []  # block IDs in discovery order (deduplicated below)
    # Every block gets recorded twice: once as a discovered child (with its
    # real archived flag) and once as `current_id` on its own turn through
    # the loop (where its archived state is unknown). Track archived as a
    # dict keyed by block_id, set-once, so the real flag from the first form
    # is never overwritten by the unknown-defaults-to-False second form.
    archived_by_id: dict[str, bool] = {}

    while to_process:
        current_id = to_process.pop(0)
        order.append(current_id)
        archived_by_id.setdefault(current_id, False)

        # Fetch children
        try:
            children = client.get_blocks(current_id)
            child_ids = [c["id"] for c in children]

            # Add children to front of processing queue (depth-first)
            to_process = child_ids + to_process

            # Record whether Notion already reports each child as archived
            for c in children:
                archived_by_id[c["id"]] = c.get("archived", False)
        except Exception as e:
            # Block might not support children, that's ok
            logger.debug(f"Could not fetch children for {current_id}: {e}")

    # Delete in reverse order (children before parents)
    # Use a set to deduplicate block IDs
    seen = set()
    to_delete = []
    for block_id in reversed(order):
        if block_id not in seen:
            seen.add(block_id)
            to_delete.append((block_id, archived_by_id.get(block_id, False)))

    # Execute deletes
    deleted_count = 0
    for block_id, archived in to_delete:
        if archived:
            # Already archived — deleting it would fail with "Can't edit
            # block that is archived" for no reason, the target state
            # (gone) already holds. Same skip as modify.py::delete_all_blocks.
            logger.debug(f"Skipping already-archived block {block_id}")
            continue
        try:
            client.delete_block(block_id=block_id)
            deleted_count += 1
        except Exception as e:
            if "archived" in str(e).lower():
                # Became archived between fetch and delete (or was the root
                # block, whose own archived state we never checked) — same
                # harmless case as the pre-checked skip above.
                logger.debug(f"Block {block_id} already archived, skipping: {e}")
            else:
                logger.warning(f"Failed to delete block {block_id}: {e}")

    return deleted_count


def _needs_reorder(ops: list[dict[str, Any]]) -> bool:
    """Return True if the op sequence requires inserting blocks before existing ones.

    The Notion API's ``append_block_children`` can only insert AFTER an existing
    block (via the ``after`` parameter).  When ``after=None``, blocks are appended
    to the END of the parent — there is no "prepend" operation.

    This means that when ``generate_diff`` produces ops that CREATE a block which
    should appear BEFORE KEEP/UPDATE blocks in the final result, executing them
    naively would place those blocks at the wrong position (end instead of
    beginning).

    Only **KEEP** and **UPDATE** are position anchors: they leave an existing
    block where it already is.  **INSERT and REPLACE both create a new block**
    via ``append_blocks`` and are therefore subject to the no-prepend limitation
    — REPLACE deletes the old block first, so it cannot inherit its position
    (SPEC-ORDER-001).

    Example problem cases::

        ops = [INSERT X, KEEP A, KEEP B, DELETE C]
        # execute_diff would: insert X at end, keep A, keep B, delete C
        # Result: [A, B, X] — wrong! X should be before A.

        ops = [REPLACE A->X, KEEP B]
        # execute_diff would: delete A, append X at END (no anchor yet), keep B
        # Result: [B, X] — wrong! X should be before B.
        # This rotated a live 33-block help-center page on 2026-08-21.

    Returns:
        True when an INSERT or REPLACE appears before any KEEP/UPDATE op (while
        last_block_id would still be None), indicating that a full
        delete+reinsert is needed.
    """
    seen_anchor = False  # becomes True once last_block_id would be set in execute_diff
    for i, op in enumerate(ops):
        if op["op"] in ("KEEP", "UPDATE"):
            seen_anchor = True
        elif op["op"] in ("INSERT", "REPLACE"):
            if not seen_anchor:
                # Creates a block with no prior anchor — would go to END.
                # Only a problem if KEEP/UPDATE blocks follow (wrong relative order).
                has_keep_after = any(
                    o["op"] in ("KEEP", "UPDATE") for o in ops[i + 1:]
                )
                if has_keep_after:
                    return True
            seen_anchor = True
        # DELETE does not set last_block_id
    return False


def _execute_reorder(
    client: RateLimitedNotionClient,
    ops: list[dict[str, Any]],
    page_id: str,
    dry_run: bool = False,
    notion_token: str | None = None,
) -> dict[str, Any]:
    """Handle block reordering by deleting all existing blocks and re-inserting in order.

    Called when :func:`_needs_reorder` detects that blocks need to be inserted
    before existing KEEP/UPDATE blocks — which the Notion API cannot do directly.

    Strategy:
    1. Delete all existing Notion blocks referenced in ops (KEEP, UPDATE, DELETE,
       REPLACE).  Non-creatable blocks (child_database, child_page) are preserved.
    2. Re-insert all non-deleted blocks in the correct order, each time using the
       previous block's ID as the ``after`` anchor so that ordering is correct.

    Because :func:`_prepare_block_for_api` recursively includes children, the
    caller (:func:`execute_tree_sync`) **must not** recurse into the children of
    KEEP/UPDATE blocks after this function returns — those children are already
    written to Notion as part of the re-insert.

    Returns:
        Stats dict (same shape as :func:`execute_diff`) plus ``reordered=True``
        so that :func:`execute_tree_sync` knows to skip child recursion.
    """
    stats: dict[str, Any] = {
        "kept": 0, "updated": 0, "inserted": 0, "deleted": 0, "replaced": 0,
        "reordered": True,
    }

    if dry_run:
        for op in ops:
            if op["op"] == "KEEP":
                stats["kept"] += 1
            elif op["op"] == "UPDATE":
                stats["updated"] += 1
            elif op["op"] == "INSERT":
                stats["inserted"] += 1
            elif op["op"] == "DELETE":
                stats["deleted"] += 1
            elif op["op"] == "REPLACE":
                stats["replaced"] += 1
        return stats

    logger.info(
        "Reorder detected for parent %s — deleting all existing blocks and "
        "re-inserting in correct order (%d ops)", page_id, len(ops)
    )

    # --- Marker block strategy for non-creatable blocks ---
    # Detect if content needs to be inserted before NC blocks.
    # NC blocks (child_page, child_database, meeting_notes) cannot be deleted
    # or re-created, so they stay in place.  Without a marker, content would
    # be appended after them (at the end of the page).
    marker_block_id: str | None = None

    # Check if any content ops come before NC ops in the desired order
    first_nc_index = None
    has_content_before_nc = False
    for i, op in enumerate(ops):
        local_type = (op.get("local_block") or {}).get("type")
        if local_type in _NON_CREATABLE:
            if first_nc_index is None:
                first_nc_index = i
        elif op["op"] != "DELETE" and first_nc_index is None:
            has_content_before_nc = True

    if has_content_before_nc and first_nc_index is not None:
        # Find the NC block's notion_block_id from ops
        nc_op = ops[first_nc_index]
        nc_notion_id = nc_op.get("notion_block_id")

        if nc_notion_id:
            # Get current page children to find the block before the first NC block
            current_children = client.get_blocks(page_id)
            prev_block_id = None
            for child in current_children:
                if child["id"] == nc_notion_id:
                    break
                prev_block_id = child["id"]

            if prev_block_id is not None:
                # Insert marker divider before the first NC block
                marker_result = client.append_blocks(
                    page_id=page_id,
                    blocks=[{"type": "divider", "divider": {}}],
                    after=prev_block_id,
                )
                marker_block_id = marker_result["results"][0]["id"]
                logger.info(
                    "Inserted reorder marker block %s before non-creatable blocks on page %s",
                    marker_block_id, page_id,
                )
            else:
                # NC blocks are already at the top — graceful degradation
                logger.info(
                    "Non-creatable blocks already at top of page %s, skipping marker",
                    page_id,
                )

    try:
        # Step 1: Delete all existing Notion blocks (KEEP, UPDATE, DELETE, REPLACE).
        # Non-creatable blocks cannot be deleted via the API and must stay in place.
        for op in ops:
            block_id = op.get("notion_block_id")
            if not block_id:
                continue
            notion_block = op.get("notion_block")
            if notion_block and notion_block.get("type") in _NON_CREATABLE:
                logger.debug("Preserving non-creatable %s during reorder", notion_block.get("type"))
                continue
            _delete_block_recursive(client, block_id)

        # Step 2: Re-insert all non-deleted blocks in the desired order.
        last_block_id: str | None = marker_block_id  # Use marker as insertion anchor
        for op in ops:
            if op["op"] == "DELETE":
                stats["deleted"] += 1
                continue  # Was deleted above; not re-inserted

            local_block = op.get("local_block")
            if not local_block:
                continue

            if local_block.get("type") in _NON_CREATABLE:
                logger.debug(
                    "Skipping re-insert of non-creatable %s during reorder",
                    local_block.get("type")
                )
                continue

            block_to_insert = _prepare_block_for_api(local_block, notion_token=notion_token)
            result = client.append_blocks(
                page_id=page_id, blocks=[block_to_insert], after=last_block_id
            )
            last_block_id = result["results"][0]["id"]

            if op["op"] == "KEEP":
                stats["kept"] += 1
            elif op["op"] == "UPDATE":
                stats["updated"] += 1
            elif op["op"] == "INSERT":
                stats["inserted"] += 1
            elif op["op"] == "REPLACE":
                stats["replaced"] += 1
    finally:
        # Step 3: Clean up marker block
        if marker_block_id:
            try:
                client.delete_block(marker_block_id)
                logger.info("Removed reorder marker block %s", marker_block_id)
            except Exception as e:
                logger.warning("Failed to remove reorder marker: %s", e)

    return stats


def execute_diff(
    client: RateLimitedNotionClient,
    ops: list[dict[str, Any]],
    page_id: str,
    dry_run: bool = False,
    notion_token: str | None = None,
) -> dict[str, int]:
    """Execute diff operations using Notion API.

    **USE WITH:** generate_diff output
    **NOT FOR:** generate_recursive_diff output (use execute_recursive_diff instead)

    Handles all operation types: KEEP, UPDATE, INSERT, DELETE, REPLACE.
    Processes operations in order, tracking last_block_id for correct
    insertion positioning using the `after` parameter.

    Args:
        client: RateLimitedNotionClient instance for API calls.
        ops: List of operations from generate_diff.
        page_id: Notion page ID to sync to.
        dry_run: If True, only count operations without executing.
        notion_token: Optional Notion API token. When provided, callout blocks
            with workspace-hosted ('file'-type) icons are re-uploaded via the
            File Upload API so the icon is preserved across workspace boundaries.
            Without a token, such icons fall back to 'external' URL (may expire).

    Returns:
        Stats dict with counts: {kept, updated, inserted, deleted, replaced}

    Raises:
        Exception: On API errors during execution.
    """
    stats = {"kept": 0, "updated": 0, "inserted": 0, "deleted": 0, "replaced": 0}

    # When INSERT ops must precede KEEP/UPDATE blocks (reordering), the Notion API
    # cannot position them correctly with append_block_children (after=None → END).
    # Fall back to a full delete-then-reinsert strategy for this parent level.
    if _needs_reorder(ops):
        return _execute_reorder(
            client, ops, page_id, dry_run=dry_run, notion_token=notion_token
        )

    if dry_run:
        for op in ops:
            op_type = op["op"]
            if op_type == "KEEP":
                stats["kept"] += 1
            elif op_type == "UPDATE":
                stats["updated"] += 1
            elif op_type == "REPLACE":
                stats["replaced"] += 1
            elif op_type == "INSERT":
                stats["inserted"] += 1
            elif op_type == "DELETE":
                stats["deleted"] += 1
        return stats

    last_block_id: str | None = None

    for op in ops:
        try:
            notion_block = op.get("notion_block")

            if op["op"] == "KEEP":
                last_block_id = op["notion_block_id"]
                stats["kept"] += 1

            elif op["op"] == "UPDATE":
                # Never update a non-creatable block (child_database, etc.) — the
                # blocks update API does not support their payloads, and the
                # block's identity must be preserved regardless (SPEC-NCBLOCK-002).
                if (notion_block and notion_block.get("type") in _NON_CREATABLE) or (
                    op["local_block"].get("type") in _NON_CREATABLE
                ):
                    logger.debug(
                        "Skipping UPDATE of non-creatable block at index %d — preserving in place",
                        op["index"],
                    )
                    last_block_id = op["notion_block_id"]
                    stats["kept"] = stats.get("kept", 0) + 1
                elif notion_block and _is_synced_copy(notion_block):
                    logger.debug(
                        "Skipping UPDATE of synced copy block at index %d - read-only reference",
                        op["index"]
                    )
                    last_block_id = op["notion_block_id"]
                    stats["kept"] += 1
                elif op["local_block"]["type"] in _STRUCTURE_ONLY_BLOCKS:
                    logger.debug(
                        "Skipping UPDATE of %s block at index %d - structural",
                        op["local_block"]["type"],
                        op["index"],
                    )
                    last_block_id = op["notion_block_id"]
                    stats["kept"] += 1
                else:
                    block_type = op["local_block"]["type"]
                    block_content = op["local_block"][block_type]
                    if block_type == "callout":
                        old_content = (notion_block or {}).get(block_type) or {}
                        block_content = _prepare_callout_icon_for_update(
                            block_content,
                            notion_token=notion_token,
                            old_icon=old_content.get("icon"),
                        )
                    update_data = _sanitize_for_update(block_type, block_content)
                    try:
                        client.update_block(block_id=op["notion_block_id"], data=update_data)
                        last_block_id = op["notion_block_id"]
                        stats["updated"] += 1
                    except Exception as update_err:
                        err_str = str(update_err)
                        if "Cannot remove toggle" in err_str and "remove its children first" in err_str:
                            logger.warning(
                                "UPDATE at index %d failed with toggle-children error; "
                                "falling back to REPLACE (delete + reinsert): %s",
                                op["index"], update_err,
                            )
                            _delete_block_recursive(client, op["notion_block_id"])
                            blocks_to_insert = [
                                _prepare_block_for_api(op["local_block"], notion_token=notion_token)
                            ]
                            result = client.append_blocks(
                                page_id=page_id, blocks=blocks_to_insert, after=last_block_id,
                            )
                            last_block_id = result["results"][0]["id"]
                            stats["replaced"] = stats.get("replaced", 0) + 1
                        elif "Invalid URL" in err_str and "for blockType" in err_str:
                            # Notion rejects some syntactically valid external URLs
                            # outright (e.g. a CDN mirror URL with no recognizable
                            # file extension) — a content problem at the source, not
                            # a transient failure. Failing the whole sync over one
                            # block loses every other change on the page; instead
                            # leave this block exactly as it was on Notion (same
                            # outcome as KEEP) and keep going.
                            logger.warning(
                                "UPDATE at index %d failed with a URL Notion rejects "
                                "as invalid for blockType %s — leaving the existing "
                                "block in place, content at the source needs fixing: %s",
                                op["index"], block_type, update_err,
                            )
                            last_block_id = op["notion_block_id"]
                            stats["kept"] += 1
                            stats["invalid_url_skipped"] = stats.get("invalid_url_skipped", 0) + 1
                        else:
                            raise

            elif op["op"] == "DELETE":
                # Never delete non-creatable blocks — they cannot be re-added via
                # the blocks API, so removing them would cause permanent data loss
                # (e.g. Related Pages widget).  See module-level _NON_CREATABLE.
                if notion_block and notion_block.get("type") in _NON_CREATABLE:
                    logger.debug(
                        "Preserving non-creatable %s block at index %d",
                        notion_block.get("type"),
                        op["index"],
                    )
                    last_block_id = op["notion_block_id"]
                    stats["kept"] = stats.get("kept", 0) + 1
                else:
                    # Use recursive delete to handle blocks with children (e.g., toggles)
                    _delete_block_recursive(client, op["notion_block_id"])
                    stats["deleted"] += 1

            elif op["op"] == "INSERT":
                # Skip non-creatable blocks — cannot be added via blocks API
                if op["local_block"].get("type") in _NON_CREATABLE:
                    logger.info(
                        "Skipping INSERT of %s block at index %d",
                        op["local_block"]["type"], op["index"],
                    )
                    stats["skipped"] = stats.get("skipped", 0) + 1
                    continue

                blocks_to_insert = [
                    _prepare_block_for_api(op["local_block"], notion_token=notion_token)
                ]
                result = client.append_blocks(
                    page_id=page_id, blocks=blocks_to_insert, after=last_block_id,
                )
                last_block_id = result["results"][0]["id"]
                stats["inserted"] += 1

            elif op["op"] == "REPLACE":
                # Never delete a non-creatable OLD block (child_database, etc.).
                # It cannot be re-created via the blocks API, so deleting it is
                # permanent data loss (SPEC-NCBLOCK-002: this is the line that
                # destroyed the "Help Pages NL" database on 2026-07-22). Preserve
                # it in place; insert the replacement content after it so nothing
                # is lost, even if the surrounding order is imperfect.
                if notion_block and notion_block.get("type") in _NON_CREATABLE:
                    logger.warning(
                        "REPLACE at index %d targets non-creatable %s — preserving "
                        "it (not deleting) and inserting replacement content after",
                        op["index"], notion_block.get("type"),
                    )
                    last_block_id = op["notion_block_id"]
                    stats["kept"] = stats.get("kept", 0) + 1
                    if op["local_block"].get("type") in _NON_CREATABLE:
                        # New side is also non-creatable — nothing insertable.
                        stats["skipped"] = stats.get("skipped", 0) + 1
                        continue
                    blocks_to_insert = [
                        _prepare_block_for_api(op["local_block"], notion_token=notion_token)
                    ]
                    result = client.append_blocks(
                        page_id=page_id, blocks=blocks_to_insert, after=last_block_id,
                    )
                    last_block_id = result["results"][0]["id"]
                    stats["inserted"] += 1
                    continue

                # Skip non-creatable NEW blocks — cannot be added via blocks API
                if op["local_block"].get("type") in _NON_CREATABLE:
                    logger.info(
                        "Skipping REPLACE of %s block at index %d",
                        op["local_block"]["type"], op["index"],
                    )
                    last_block_id = op["notion_block_id"]
                    stats["skipped"] = stats.get("skipped", 0) + 1
                    continue

                # Use recursive delete to handle blocks with children (e.g., toggles)
                _delete_block_recursive(client, op["notion_block_id"])
                blocks_to_insert = [
                    _prepare_block_for_api(op["local_block"], notion_token=notion_token)
                ]
                result = client.append_blocks(
                    page_id=page_id, blocks=blocks_to_insert, after=last_block_id,
                )
                last_block_id = result["results"][0]["id"]
                stats["replaced"] += 1

        except Exception as e:
            logger.warning(
                "Failed to execute %s at index %d: %s",
                op["op"], op["index"], e
            )
            raise

    return stats


def _prepare_block_for_api(
    block: dict[str, Any],
    notion_token: str | None = None,
    _depth: int = 0,
) -> dict[str, Any]:
    """Deep copy a block and convert from internal format to Notion API format.

    Converts blocks from fetch_blocks_recursive format (with _children at root)
    to Notion API format (children inside block type property).

    Strips metadata fields (id, created_time, etc.) that Notion API doesn't accept
    in children arrays.

    For callout blocks with workspace-hosted ('file'-type) icons: converts the icon
    to a write-compatible format. When notion_token is provided the icon is re-uploaded
    via the File Upload API and referenced by file_upload.id (permanent, cross-workspace
    safe). Without a token it falls back to 'external' URL (expires in ~1 hour).

    # AI-CONTEXT: See docs/pitfalls.md#api-nested-blocks-format

    Args:
        block: A block dictionary that may contain _children.
        notion_token: Optional Notion API token for re-uploading 'file'-type callout icons.

    Returns:
        A deep copy of the block in Notion API format.
    """
    cleaned = copy.deepcopy(block)

    # Strip metadata fields that API doesn't accept in children
    # Keep only: type, <type>, and children (after conversion)
    metadata_fields = [
        "id", "created_time", "created_by", "last_edited_time", "last_edited_by",
        "archived", "in_trash", "has_children", "parent", "object"
    ]
    for field in metadata_fields:
        cleaned.pop(field, None)

    # CRITICAL: Strip 'children' from block type property BEFORE processing _children
    # Blocks from Notion API may have <type>.children (e.g., column.children with block IDs)
    # These must be removed - the API only accepts children in _children format
    block_type = cleaned.get("type")
    if block_type and block_type in cleaned and isinstance(cleaned[block_type], dict):
        cleaned[block_type].pop("children", None)
        # Strip icon — Notion read API returns icon:null on paragraph blocks
        # as an artefact; the write API rejects it with "Cannot set icon on a
        # paragraph block that is not a direct child of a tab block".
        # Callout icons are handled separately below (they need conversion, not removal).
        if block_type != "callout":
            cleaned[block_type].pop("icon", None)
        # Strip list_start_index — the read API returns it on numbered_list_item
        # blocks whose list resumes at a non-1 index, but the write API rejects it:
        # "body.children[0].numbered_list_item.list_start_index should be not
        # present, instead was 10". The start index is not writable at all via the
        # public API, so an inserted resumed list restarts at 1 in the slave.
        # NOTE: deliberately NOT folded into create_content_hash — an unwritable
        # field in the hash would produce permanently un-applyable phantom diffs.
        # Same for list_format (e.g. "numbers"), see NUMBERED_LIST_READ_ONLY_FIELDS.
        if block_type == "numbered_list_item":
            for field in NUMBERED_LIST_READ_ONLY_FIELDS:
                cleaned[block_type].pop(field, None)

    # Convert hosted images to write-compatible format.
    # Notion read API returns workspace-hosted images as {"type": "file", "file": {...}}.
    # The write API only accepts {"type": "external", ...} or {"type": "file_upload", ...}.
    # When notion_token is provided: download + re-upload for a permanent file_upload.id.
    # Without token: fall back to "external" with the S3 URL (expires in ~1 hour).
    if block_type == "image" and block_type in cleaned:
        image_data = cleaned[block_type]
        if isinstance(image_data, dict) and image_data.get("type") == "file":
            cleaned[block_type] = prepare_image_for_api(image_data, notion_token=notion_token)
            logger.debug("Converted hosted image block for API write")

    # Fix callout icons (SPEC-ICON-001): 'file'-type icons are not writable and
    # Notion rejects `file_upload` icons on callout blocks with HTTP 400 (M0
    # probe 2026-07-16, both append and update) — so there is no full-fidelity
    # representation. INSERT has no existing slave icon to preserve, so
    # unrepresentable icons become the deterministic fallback emoji. No upload.
    if block_type == "callout" and "callout" in cleaned:
        icon = cleaned["callout"].get("icon")
        if isinstance(icon, dict):
            resolved = resolve_callout_icon_for_write(icon, old_icon=None)
            if resolved is None:
                cleaned["callout"].pop("icon", None)
            elif resolved != icon:
                cleaned["callout"]["icon"] = resolved

    # Convert _children to proper API format
    # AI-CONTEXT: See docs/pitfalls.md#api-nested-blocks-format
    #
    # Notion API inline nesting limit: append_block_children only accepts children
    # 2 levels deep in the request body. Level 3+ causes a validation error:
    #   "body.children[0].<type>.children[N].<type>.children should be not present"
    # We enforce this by stripping children when _depth >= 2. Stripped children are
    # written in a separate pass by _execute_reorder or execute_tree_sync recursion.
    # Fix column blocks: width_ratio of 1 is invalid for the Notion API write endpoint.
    # The API requires width_ratio to be < 1 or omitted entirely.
    # Error: "body.children[N].column.width_ratio should be < 1 or undefined, instead was 1"
    if block_type == "column" and "column" in cleaned:
        column_data = cleaned["column"]
        if isinstance(column_data, dict):
            width_ratio = column_data.get("width_ratio")
            if width_ratio is not None and width_ratio >= 1:
                column_data.pop("width_ratio")
                logger.debug(
                    "Stripped invalid width_ratio=%s from column block (INSERT path)",
                    width_ratio,
                )

    children = cleaned.pop("_children", None)
    if children and _depth < 2:
        if block_type and block_type in cleaned:
            # Recursively prepare each child block
            # For toggles: _children → toggle.children
            # For column_list: _children → column_list.children (each child is a column)
            # For columns: _children → column.children
            prepared_children = []
            for child in children:
                child_type = child.get("type")
                # Skip non-creatable blocks — cannot be added via blocks API
                if child_type in _NON_CREATABLE:
                    logger.debug(
                        "Skipping %s block: cannot be added via blocks.children.append",
                        child_type,
                    )
                    continue
                # Skip column_list as an inline child at ANY depth — Notion API rejects
                # column_list nested inside another block's children array. It must always
                # be appended via a separate blocks.children.append call.
                # NOTE: the original `_depth >= 1` guard was wrong: when a heading_2
                # (at _depth=0) has a column_list child, _depth is 0 so the guard was
                # False and column_list leaked into the creation payload, causing:
                #   "body.children[0].heading_2.children[3].embed should be defined"
                # The post-sync pass in execute_tree_sync handles these stripped children.
                if child_type == "column_list":
                    logger.debug(
                        "Skipping column_list child of %s at depth %d: "
                        "must be appended separately (Notion API restriction)",
                        block_type, _depth,
                    )
                    continue
                prepared_children.append(
                    _prepare_block_for_api(child, notion_token=notion_token, _depth=_depth + 1)
                )

            # Only add children if we have any after filtering
            if prepared_children:
                cleaned[block_type]["children"] = prepared_children
            elif block_type == "column":
                # Notion requires at least one child block per column.
                # If all children were filtered out (e.g. all were unsupported
                # blocks like "button"), insert an empty paragraph placeholder
                # so the column_list structure remains valid for the API.
                logger.debug(
                    "All children of column filtered out (likely unsupported block types); "
                    "inserting empty paragraph placeholder to satisfy Notion API"
                )
                cleaned[block_type]["children"] = [
                    {"type": "paragraph", "paragraph": {"rich_text": []}}
                ]
    elif children and _depth >= 2:
        logger.debug(
            "Stripping children from %s block at inline depth %d "
            "(Notion API allows max 2 levels inline; deeper children synced separately)",
            block_type, _depth,
        )

    return cleaned

def _truncate(text: str, max_len: int) -> str:
    """Truncate text with ellipsis.

    Args:
        text: Text to truncate.
        max_len: Maximum length including ellipsis.

    Returns:
        Truncated text with '...' if needed.
    """
    if not text:
        return ""
    if len(text) <= max_len:
        return text
    return text[:max_len - 3] + "..."


def format_diff_preview(ops: list[dict[str, Any]]) -> str:
    """Generate human-readable preview of diff operations.

    Shows what changes will be made without executing them.
    Uses symbols: + [NEW], ~ [MODIFIED], - [DELETED], <-> [REPLACED]

    Args:
        ops: List of operations from generate_diff.

    Returns:
        Multi-line string showing all changes.
    """
    # Count operations
    counts = {
        "new": sum(1 for op in ops if op["op"] == "INSERT"),
        "modified": sum(1 for op in ops if op["op"] == "UPDATE"),
        "replaced": sum(1 for op in ops if op["op"] == "REPLACE"),
        "deleted": sum(1 for op in ops if op["op"] == "DELETE"),
        "unchanged": sum(1 for op in ops if op["op"] == "KEEP"),
    }

    lines = [
        "=" * 60,
        "Diff Preview",
        "=" * 60,
        f"Summary: {counts['new']} new, {counts['modified']} modified, "
        f"{counts['replaced']} replaced, {counts['deleted']} deleted, "
        f"{counts['unchanged']} unchanged",
        "-" * 60,
        "",
        "Changes:",
        "",
    ]

    unchanged_count = 0
    for op in ops:
        if op["op"] == "INSERT":
            local_block = op.get("local_block", {})
            block_type = local_block.get("type", "unknown")
            text = _truncate(extract_block_text(local_block), 50)
            lines.append(f"+ [NEW] {block_type}")
            if text:
                lines.append(f'  "{text}"')
            lines.append(f"  -> Will be inserted at position {op['index']}")
            lines.append("")

        elif op["op"] == "UPDATE":
            notion_block = op.get("notion_block", {})
            local_block = op.get("local_block", {})
            old_text = _truncate(extract_block_text(notion_block), 25)
            new_text = _truncate(extract_block_text(local_block), 25)
            block_id = op.get("notion_block_id", "unknown")[:12]
            lines.append(f"~ [MODIFIED] {local_block.get('type', 'unknown')}")
            lines.append(f'  "{old_text}" -> "{new_text}"')
            lines.append(f"  -> Will update block {block_id}...")
            lines.append("")

        elif op["op"] == "REPLACE":
            notion_block = op.get("notion_block", {})
            local_block = op.get("local_block", {})
            old_type = notion_block.get("type", "unknown")
            new_type = local_block.get("type", "unknown")
            block_id = op.get("notion_block_id", "unknown")[:12]
            lines.append(f"<-> [REPLACED] {old_type} -> {new_type}")
            lines.append(f"  -> Will delete and recreate block {block_id}...")
            lines.append("")

        elif op["op"] == "DELETE":
            notion_block = op.get("notion_block", {})
            block_type = notion_block.get("type", "unknown")
            text = _truncate(extract_block_text(notion_block), 50)
            block_id = op.get("notion_block_id", "unknown")[:12]
            lines.append(f"- [DELETED] {block_type}")
            if text:
                lines.append(f'  "{text}"')
            lines.append(f"  -> Will delete block {block_id}...")
            lines.append("")

        elif op["op"] == "KEEP":
            unchanged_count += 1

    # Summary for unchanged blocks
    if unchanged_count > 0:
        lines.append(f"  ... ({unchanged_count} unchanged blocks)")
        lines.append("")

    lines.append("-" * 60)
    lines.append("Run without dry_run=True to apply these changes.")

    return "\n".join(lines)
