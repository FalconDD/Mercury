"""Preview contracts from the donor tests/agent/test_display.py, without skin settings."""
from mercury.display import build_tool_preview, prepare_tool_preview


def test_tiny_max_len_never_exceeded():
    long = "abcdefghijklmnopqrstuvwxyz"
    for max_len in (1, 2, 3, 4):
        for tool, args in (("terminal", {"command": long}), ("web_search", {"query": long})):
            preview = build_tool_preview(tool, args, max_len=max_len)
            assert preview and len(preview) <= max_len, (tool, preview)


class TestPrepareToolPreview:
    def test_recovers_and_describes_truncated_url(self):
        url = "https://example.com/a/very/long/path/to/a/page"

        preview = prepare_tool_preview(
            "web_extract",
            {"urls": [url]},
            fallback=url[:17] + "...",
            max_len=20,
        )

        assert preview.text == url[:17] + "..."
        assert preview.truncated is True
        assert preview.url == url

    def test_untruncated_url_has_no_link_target(self):
        url = "https://example.com/page"
        preview = prepare_tool_preview(
            "browser_navigate", None, fallback=url, max_len=40
        )

        assert preview.text == url
        assert preview.truncated is False
        assert preview.url is None

    def test_truncated_non_url_has_no_link_target(self):
        preview = prepare_tool_preview(
            "web_search",
            {"query": "how to parse a URL"},
            fallback="how to parse a URL",
            max_len=12,
        )

        assert preview.truncated is True
        assert preview.url is None
