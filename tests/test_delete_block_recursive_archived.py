"""Unit tests for archived-block handling in _delete_block_recursive().

Herald ticket: "notion-sync-lib: archived-block delete still logs WARNING
on the tree-sync delete path" — _delete_block_recursive() used to log every
delete failure at WARNING regardless of cause, including the harmless
"already archived" case that modify.py::delete_all_blocks already skips
quietly. These confirm the same quiet handling here.

NO live Notion API calls — these use mocks.
"""

import logging
from unittest.mock import MagicMock

import pytest

from notion_sync.diff import _delete_block_recursive


# Override autouse fixtures from conftest.py that require NOTION_API_TOKEN
@pytest.fixture(autouse=True)
def sync_to_clone():
    """No-op override — these are unit tests, no live sync needed."""
    yield


@pytest.fixture
def test_pages():
    """No-op override — these are unit tests."""
    return ("fake-master", "fake-clone")


def _make_mock_client(children_by_parent, archived_ids=()):
    """Create a mock RateLimitedNotionClient.

    Args:
        children_by_parent: dict mapping a block_id to the list of its
            child block dicts (each needs at least {"id": ..., "archived": ...}).
            Any block_id not present returns an empty list.
        archived_ids: block IDs for which delete_block() should raise the
            real Notion "already archived" error.
    """
    def _get_blocks(block_id):
        return list(children_by_parent.get(block_id, []))

    def _delete_block(block_id):
        if block_id in archived_ids:
            raise Exception(
                f"Can't edit block that is archived. You must first "
                f"restore the page or block before editing. (block_id={block_id})"
            )
        return {"id": block_id}

    client = MagicMock()
    client.get_blocks = MagicMock(side_effect=_get_blocks)
    client.delete_block = MagicMock(side_effect=_delete_block)
    return client


def test_already_archived_child_skipped_at_debug_not_warning(caplog):
    """A child Notion already reports as archived must never reach delete_block,
    and must log at DEBUG, not WARNING."""
    client = _make_mock_client(
        children_by_parent={
            "root": [
                {"id": "child-archived", "archived": True},
                {"id": "child-normal", "archived": False},
            ],
        }
    )

    with caplog.at_level(logging.DEBUG, logger="notion_sync.diff"):
        deleted_count = _delete_block_recursive(client, "root")

    # The archived child was never passed to delete_block at all.
    deleted_ids = [
        c.args[0] if c.args else c.kwargs.get("block_id")
        for c in client.delete_block.call_args_list
    ]
    assert "child-archived" not in deleted_ids
    assert "child-normal" in deleted_ids
    assert "root" in deleted_ids
    assert deleted_count == 2  # child-normal + root (child-archived skipped)

    warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert not warning_records, (
        f"Expected no WARNING logs, got: {[r.message for r in warning_records]}"
    )

    debug_messages = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("archived" in m.lower() for m in debug_messages)


def test_root_block_archived_error_logged_at_debug_not_warning(caplog):
    """The root block's own archived state is never pre-checked (only children
    are fetched with metadata) — if delete_block() still raises the Notion
    archived error for it, that must be caught and logged at DEBUG, not WARNING."""
    client = _make_mock_client(
        children_by_parent={},
        archived_ids={"root"},
    )

    with caplog.at_level(logging.DEBUG, logger="notion_sync.diff"):
        deleted_count = _delete_block_recursive(client, "root")

    assert deleted_count == 0

    warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert not warning_records, (
        f"Expected no WARNING logs, got: {[r.message for r in warning_records]}"
    )

    debug_messages = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("already archived" in m.lower() for m in debug_messages)


def test_real_delete_failure_still_logged_at_warning(caplog):
    """A genuine (non-archived) delete failure must still surface at WARNING —
    this fix must not silence real errors."""
    client = _make_mock_client(children_by_parent={})
    client.delete_block = MagicMock(side_effect=Exception("Internal server error"))

    with caplog.at_level(logging.DEBUG, logger="notion_sync.diff"):
        deleted_count = _delete_block_recursive(client, "root")

    assert deleted_count == 0

    warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warning_records) == 1
    assert "Internal server error" in warning_records[0].message
