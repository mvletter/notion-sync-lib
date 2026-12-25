"""Regression test: a Notion-rejected external URL must not fail the whole sync.

Herald ticket: applying "Billing & Prepaid Information" (SA) failed hard because
one image block's external URL (a Super.so CDN mirror link with no recognizable
file extension) is syntactically valid but Notion's API rejects it outright on
UPDATE: 400 "Invalid URL ... for blockType image". The old code re-raised any
UPDATE failure it didn't already special-case (only "Cannot remove toggle" was
handled), so one bad block failed the entire page/apply and nothing after it
in the diff was ever written.

NO live Notion API calls — these use mocks.
"""
from unittest.mock import MagicMock

import pytest

from notion_sync.diff import execute_diff, generate_diff


# Override autouse fixtures from conftest.py that require NOTION_API_TOKEN
@pytest.fixture(autouse=True)
def sync_to_clone():
    yield


@pytest.fixture
def test_pages():
    return ("fake-master", "fake-clone")


def _image(block_id: str, url: str) -> dict:
    return {
        "id": block_id,
        "type": "image",
        "image": {"type": "external", "external": {"url": url}, "caption": []},
    }


def _para(block_id: str, text: str) -> dict:
    return {
        "id": block_id,
        "type": "paragraph",
        "paragraph": {"rich_text": [{"type": "text", "text": {"content": text},
                                     "plain_text": text}]},
    }


_BAD_URL = (
    "https://images.spr.so/cdn-cgi/imagedelivery/j42No7y-dcokJuNgXeA0ig/"
    "01beeacf-b7c7-48aa-a874-b4820e662141/Screenshot_2023-07-20_at_16.25.59/"
    "w=750,quality=90,fit=scale-down"
)


def _invalid_url_error(url: str) -> Exception:
    return Exception(f'Invalid URL "{url}" for blockType image')


def _mock_client(fail_block_ids: set[str]):
    """Mock client whose update_block raises for the given block ids only."""
    client = MagicMock()

    def _update(block_id=None, data=None):
        if block_id in fail_block_ids:
            raise _invalid_url_error(_BAD_URL)
        return {"id": block_id}

    client.update_block.side_effect = _update
    return client


class TestInvalidUrlSkip:
    def test_bad_image_url_is_skipped_not_fatal(self):
        """One block's rejected URL must not stop the rest of the diff."""
        old_blocks = [
            _para("P1", "intro"),
            _image("IMG", "https://old-url.example/pic.png"),
            _para("P2", "old closing text"),
        ]
        new_blocks = [
            _para("P1", "intro"),
            _image("IMG", _BAD_URL),
            _para("P2", "new closing text"),
        ]

        ops = generate_diff(old_blocks, new_blocks)
        op_types = [op["op"] for op in ops]
        assert op_types.count("UPDATE") == 2  # IMG (bad URL) and P2 (text change)
        assert op_types.count("KEEP") == 1  # P1 is unchanged

        client = _mock_client(fail_block_ids={"IMG"})
        stats = execute_diff(client, ops, page_id="page-1")

        # Both UPDATE ops were attempted; the bad one failed and was skipped,
        # the good paragraph update still went through.
        assert client.update_block.call_count == 2
        assert stats["invalid_url_skipped"] == 1
        # The bad block is counted as kept (left exactly as it was) on top of
        # P1's real KEEP; the good paragraph update still counts as updated.
        assert stats["kept"] == 2
        assert stats["updated"] == 1

    def test_unrelated_update_error_still_raises(self):
        """Only this specific, known-unrecoverable error is swallowed."""
        old_blocks = [_image("IMG", "https://old-url.example/pic.png")]
        new_blocks = [_image("IMG", "https://new-url.example/pic.png")]
        ops = generate_diff(old_blocks, new_blocks)

        client = MagicMock()
        client.update_block.side_effect = RuntimeError("rate limited, try again")

        with pytest.raises(RuntimeError, match="rate limited"):
            execute_diff(client, ops, page_id="page-1")
