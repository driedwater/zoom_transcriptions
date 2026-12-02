"""Offline tests for persistence, selection parsing, VTT parsing and announcement paging.

Run with:  uv run python -m unittest
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from zoom_transcriptions.admin import split_codes
from zoom_transcriptions.automate import _collect_news_links, load_announcements
from zoom_transcriptions.menu import _parse_selection
from zoom_transcriptions.store import (
    AdminError,
    load_config,
    resolve_module_dir,
    save_config,
    validate_url,
    write_env,
)
from zoom_transcriptions.zoom import parse_vtt_to_markdown


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_write_env_updates_keys_and_keeps_comments(self) -> None:
        path = self.dir / ".env"
        path.write_text(
            "# credentials\nD2L_EMAIL=a@b.c\nD2L_PASSWORD=old-secret\n# trailing note\n",
            encoding="utf-8",
        )
        write_env({"D2L_PASSWORD": "new-secret", "D2L_EXTRA": "x"}, path=path)
        text = path.read_text(encoding="utf-8")
        self.assertIn("# credentials", text)
        self.assertIn("D2L_EMAIL=a@b.c", text)
        self.assertIn("D2L_PASSWORD=new-secret", text)
        self.assertNotIn("old-secret", text)
        self.assertIn("# trailing note", text)
        self.assertTrue(text.rstrip().endswith("D2L_EXTRA=x"))

    def test_write_env_backs_up_and_leaves_no_temp_file(self) -> None:
        path = self.dir / ".env"
        original = "D2L_EMAIL=a@b.c\n"
        path.write_text(original, encoding="utf-8")
        write_env({"D2L_EMAIL": "d@e.f"}, path=path)
        self.assertEqual(
            path.with_name(".env.bak").read_text(encoding="utf-8"), original
        )
        self.assertFalse(path.with_name(".env.tmp").exists())
        self.assertIn("D2L_EMAIL=d@e.f", path.read_text(encoding="utf-8"))

    def test_save_config_backs_up_previous_config(self) -> None:
        path = self.dir / "config.json"
        path.write_text('{"modules": {}}\n', encoding="utf-8")
        save_config({"modules": {"A": {"url": "https://x/?ou=1"}}}, path=path)
        backup = json.loads(
            path.with_name("config.json.bak").read_text(encoding="utf-8")
        )
        self.assertEqual(backup, {"modules": {}})
        self.assertFalse(path.with_name("config.json.tmp").exists())

    def test_load_config_reports_broken_json(self) -> None:
        path = self.dir / "config.json"
        path.write_text('{"modules": {},,}', encoding="utf-8")
        with self.assertRaisesRegex(AdminError, "config.json is invalid"):
            load_config(path=path)
        self.assertEqual(load_config(path=self.dir / "missing.json"), {})

    def test_validate_url(self) -> None:
        self.assertIsNone(
            validate_url("https://host/d2l/quickLink.d2l?ou=213441&lti=1")
        )
        self.assertIsNotNone(validate_url(""))
        self.assertIsNotNone(validate_url("ftp://host/?ou=1"))
        self.assertIsNotNone(validate_url("https://host/quickLink.d2l"))


class ResolveModuleDirTests(unittest.TestCase):
    def test_prefers_override_then_module_dir_then_config_default(self) -> None:
        config = {"output_dir": "transcriptions"}
        module = {"folder_name": "lectures", "output_dir": "D:/modules"}
        self.assertEqual(
            resolve_module_dir(config, "INF1", module, "X:/elsewhere"),
            Path("X:/elsewhere/lectures"),
        )
        self.assertEqual(
            resolve_module_dir(config, "INF1", module),
            Path("D:/modules/lectures"),
        )
        self.assertEqual(
            resolve_module_dir(config, "INF1", {"folder_name": "lectures"}),
            Path("transcriptions/lectures"),
        )
        self.assertEqual(
            resolve_module_dir({}, "INF1", {}), Path("transcriptions/INF1")
        )


class SelectionTests(unittest.TestCase):
    def test_parse_selection_accepts_lists_and_ranges(self) -> None:
        self.assertEqual(_parse_selection("1,3-5", 5), [1, 3, 4, 5])
        self.assertEqual(_parse_selection("2", 5), [2])
        self.assertEqual(_parse_selection(" 1 , 3 - 4 ", 5), [1, 3, 4])

    def test_parse_selection_rejects_out_of_range_and_junk(self) -> None:
        for raw in ("", "0", "6", "x", "5-3", "1-", "1-9"):
            self.assertIsNone(_parse_selection(raw, 5), raw)

    def test_split_codes_expands_comma_lists(self) -> None:
        self.assertEqual(
            split_codes(["INF2001,INF2003", "INF2004"]),
            ["INF2001", "INF2003", "INF2004"],
        )
        self.assertEqual(split_codes(["a, ,b"]), ["a", "b"])
        self.assertEqual(split_codes(None), [])


class VttTests(unittest.TestCase):
    def test_speaker_and_plain_cues(self) -> None:
        md = parse_vtt_to_markdown(
            "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nAna: hello\n\n"
            "00:00:05.000 --> 00:00:07.000\njust talking\n",
            title="Lecture 1",
        )
        self.assertTrue(md.startswith("# Lecture 1"))
        self.assertIn("[00:00:01] **Ana**: hello", md)
        self.assertIn("[00:00:05] just talking", md)

    def test_leading_url_is_not_split_into_a_speaker(self) -> None:
        md = parse_vtt_to_markdown(
            "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhttps://host/a:1\n"
        )
        self.assertIn("[00:00:01] https://host/a:1", md)

    def test_blank_cues_are_dropped(self) -> None:
        md = parse_vtt_to_markdown("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n   \n")
        self.assertEqual(md, "")


def _list_page(
    ou: int,
    links: range,
    pager: list[int] | None = None,
    page: int = 1,
    size: int | None = None,
) -> str:
    rows = "".join(
        f'<a href="/d2l/le/news/{ou}/{n}/view">Announcement {n}</a><br>' for n in links
    )
    pager_select = ""
    if pager is not None:
        options = "".join(
            f'<option value="{n}"{" selected" if n == page else ""}>Page {n}</option>'
            for n in pager
        )
        pager_select = (
            f'<select class="d2l-select" name="gridNews_sl_pg0" '
            f"onchange=\"location.href='?ou={ou}&page='+this.value\">{options}</select>"
        )
    size_select = ""
    if size is not None:
        options = "".join(
            f'<option value="{n}"{" selected" if n == size else ""}>{n} per page</option>'
            for n in (10, 20, 200)
        )
        size_select = (
            f'<select class="d2l-select" name="gridNews_sl_pgS0" '
            f"onchange=\"location.href='?ou={ou}&size='+this.value\">{options}</select>"
        )
    return f"<html><body>{rows}{pager_select}{size_select}</body></html>"


def _detail_page(n: int) -> str:
    return (
        f'<html><body><h1 class="d2l-page-title">Title {n}</h1>'
        '<div class="d2l-textblock">Your session expires after 180 minutes of inactivity, '
        "which protects your information. stay logged in. 1 Oct 2026</div>"
        f'<d2l-html-block html="&lt;p&gt;Body {n}&lt;/p&gt;"></d2l-html-block>'
        "</body></html>"
    )


class _NewsHandler(BaseHTTPRequestHandler):
    """Brightspace News fixture: one page, page-size switch, pager, and detail pages."""

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith("/d2l/le/news/"):
            self._send(_detail_page(int(parsed.path.strip("/").split("/")[4])))
            return
        query = parse_qs(parsed.query)
        ou = int(query.get("ou", ["0"])[0])
        if ou == 213441:  # needs the 200-per-page switch to see all 23
            if query.get("size") == ["200"]:
                self._send(_list_page(ou, range(1, 24), size=200))
            else:
                self._send(_list_page(ou, range(1, 21), size=20))
        elif ou == 222222:  # two pages, second overlaps the first by five links
            if query.get("page") == ["2"]:
                self._send(_list_page(ou, range(16, 26), pager=[1, 2], page=2))
            else:
                self._send(_list_page(ou, range(1, 21), pager=[1, 2], page=1))
        elif ou == 333333:  # pager offers only page 1: must stop, not loop
            self._send(_list_page(ou, range(1, 21), pager=[1], page=1))
        else:
            self._send(_list_page(ou, range(1, 6)))

    def _send(self, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AnnouncementPagingTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _NewsHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    async def asyncSetUp(self) -> None:
        self._stack = contextlib.AsyncExitStack()
        playwright = await self._stack.enter_async_context(async_playwright())
        try:
            self.browser = await playwright.chromium.launch()
        except PlaywrightError as exc:
            await self._stack.aclose()
            self.skipTest(
                f"Chromium unavailable ({exc}); run: uv run playwright install chromium"
            )
        self.page = await self.browser.new_page()

    async def asyncTearDown(self) -> None:
        await self._stack.aclose()

    def _module_url(self, ou: int) -> str:
        return f"http://127.0.0.1:{self.port}/quickLink.d2l?ou={ou}&type=lti"

    async def _collect(self, ou: int) -> list[dict[str, str]]:
        base = f"http://127.0.0.1:{self.port}"
        # wait_for turns any pager regression that loops forever into a failure.
        return await asyncio.wait_for(
            _collect_news_links(
                self.page, base, f"{base}/d2l/lms/news/main.d2l?ou={ou}"
            ),
            timeout=30,
        )

    async def test_collects_a_single_page(self) -> None:
        self.assertEqual(len(await self._collect(111111)), 5)

    async def test_increases_page_size_to_collect_every_link(self) -> None:
        self.assertEqual(len(await self._collect(213441)), 23)

    async def test_follows_the_pager_without_duplicates(self) -> None:
        links = await self._collect(222222)
        self.assertEqual(
            [link["title"] for link in links],
            [f"Announcement {n}" for n in range(1, 26)],
        )

    async def test_stuck_pager_still_terminates(self) -> None:
        self.assertEqual(len(await self._collect(333333)), 20)

    async def test_load_announcements_reads_detail_pages(self) -> None:
        announcements = await asyncio.wait_for(
            load_announcements(self.page, self._module_url(111111)), timeout=60
        )
        self.assertEqual(
            [a["title"] for a in announcements], [f"Title {n}" for n in range(1, 6)]
        )
        self.assertEqual(announcements[0]["date"], "1 Oct 2026")
        self.assertIn("Body 1", announcements[0]["body"])

    async def test_matching_titles_skip_the_detail_crawl(self) -> None:
        result = await asyncio.wait_for(
            load_announcements(
                self.page,
                self._module_url(111111),
                previous_titles=[f"Announcement {n}" for n in range(1, 6)],
            ),
            timeout=30,
        )
        self.assertIsNone(result)

    async def test_stale_titles_trigger_a_refresh(self) -> None:
        result = await asyncio.wait_for(
            load_announcements(
                self.page, self._module_url(111111), previous_titles=["Old"]
            ),
            timeout=60,
        )
        self.assertIsNotNone(result)
        self.assertEqual(len(result), 5)


if __name__ == "__main__":
    unittest.main()
