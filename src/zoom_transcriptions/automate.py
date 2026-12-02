"""Automate Zoom transcription downloads from D2L Brightspace."""

import argparse
import asyncio
import html
import importlib.metadata
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

from dotenv import load_dotenv
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from .admin import MODULE_FIELDS, AdminError, select_modules, split_codes
from .admin import add_module as admin_add_module
from .admin import edit_module as admin_edit_module
from .admin import list_modules as admin_list_modules
from .admin import remove_modules as admin_remove_modules
from .admin import set_credentials as admin_set_credentials
from .admin import set_module_field as admin_set_module_field
from .store import ENV_PATH, load_config, resolve_module_dir
from .zoom import fetch_zoom_recording

ZOOM_API_HOST = "applications.zoom.us"
WAIT_TIMEOUT = 15_000
PROFILE_DIR = Path.home() / ".cache" / "zoom_transcriptions" / "chromium"
NEWS_LINK_SELECTOR = "a[href*='/d2l/le/news/'][href*='/view']"
NEWS_PAGE_SELECTOR = "select[name='gridNews_sl_pg0']"
NEWS_PAGE_SIZE_SELECTOR = "select[name='gridNews_sl_pgS0']"
NEWS_PAGE_SIZE_LABEL = "200 per page"


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = re.sub(r"\s+", "_", name)
    return name.strip("_")


async def login_to_d2l(page, email: str, password: str, base_url: str):
    home_url = f"{base_url}/d2l/home"
    print(f"🔐 Checking D2L session: {home_url}")
    await page.goto(home_url, wait_until="load")
    if "/d2l/home" in page.url:
        print("✅ D2L session already active")
        return

    sit_login = page.locator("#samlLinkId")
    if await sit_login.count() > 0:
        print("  🔗 Clicking SIT Login button...")
        await sit_login.click()
        await page.locator("#userNameInput").wait_for(
            state="visible", timeout=WAIT_TIMEOUT
        )

    await page.fill("#userNameInput", email)
    await page.fill("#passwordInput", password)
    await page.click("#submitButton")
    await page.wait_for_url(
        lambda url: str(url).startswith(base_url) and "/d2l/login" not in str(url),
        timeout=WAIT_TIMEOUT,
    )
    print("✅ D2L login successful")


def get_org_unit_id(module_url: str) -> str:
    """Extract the Brightspace course org unit ID from a module URL."""
    values = parse_qs(urlparse(module_url).query).get("ou", [])
    if not values or not values[0].isdigit():
        raise ValueError(
            f"Could not find a numeric course ID in module URL: {module_url}"
        )
    return values[0]


async def _maximize_news_page(page) -> None:
    """Ask Brightspace to show every announcement on one page (it pages at 20)."""
    selector = page.locator(NEWS_PAGE_SIZE_SELECTOR)
    if not await selector.count():
        return
    if await selector.input_value() == "200":
        return

    before = await page.locator(NEWS_LINK_SELECTOR).count()
    try:
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=8000):
            await selector.select_option(label=NEWS_PAGE_SIZE_LABEL)
    except PlaywrightTimeoutError:
        # Some builds refresh the grid without a full navigation.
        try:
            await page.wait_for_function(
                "([selector, before]) => document.querySelectorAll(selector).length !== before",
                arg=[NEWS_LINK_SELECTOR, before],
                timeout=8000,
            )
        except PlaywrightTimeoutError:
            pass
    await page.wait_for_load_state("domcontentloaded")


async def _collect_news_links(
    page, base_url: str, announcements_url: str
) -> list[dict[str, str]]:
    """Return every announcement link, following the pager when it survives."""
    await page.goto(announcements_url, wait_until="domcontentloaded")
    await _maximize_news_page(page)

    links: list[dict[str, str]] = []
    seen: set[str] = set()
    visited: set[str] = set()
    while True:
        visited.add(page.url)
        batch = await page.locator(NEWS_LINK_SELECTOR).evaluate_all(
            "(links) => links.map(link => ({href: link.getAttribute('href'), title: link.innerText.trim()}))"
        )
        added = 0
        for link in batch:
            if not link["href"]:
                continue
            href = urljoin(base_url, link["href"])
            if href in seen:
                continue
            seen.add(href)
            # Grid cells wrap, so collapse the whitespace the way the detail page does.
            links.append(
                {"href": href, "title": re.sub(r"\s+", " ", link["title"]).strip()}
            )
            added += 1

        pager = page.locator(NEWS_PAGE_SELECTOR)
        if not added or not await pager.count():
            return links
        try:
            current = int(await pager.input_value())
            target = str(current + 1)
            values = await pager.locator("option").evaluate_all(
                "(options) => options.map(option => option.value)"
            )
            if target not in values:
                return links
            async with page.expect_navigation(
                wait_until="domcontentloaded", timeout=8000
            ):
                await pager.select_option(value=target)
        except (PlaywrightTimeoutError, ValueError):
            return links
        await page.wait_for_load_state("domcontentloaded")
        if page.url in visited:
            return links


async def load_announcements(
    page, module_url: str, previous_titles: list[str] | None = None
) -> list[dict[str, str]] | None:
    """Load every announcement from the Brightspace News page, across all pages.

    Returns None when the list still matches ``previous_titles`` — the saved
    announcements.md needs no refresh, so the detail pages are not visited.
    """
    org_unit_id = get_org_unit_id(module_url)
    parsed_url = urlparse(module_url)
    base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
    announcements_url = f"{base_url}/d2l/lms/news/main.d2l?ou={org_unit_id}"

    links = await _collect_news_links(page, base_url, announcements_url)
    if not links:
        return []
    if (
        previous_titles is not None
        and [link["title"] for link in links] == previous_titles
    ):
        return None
    print(f"  📢 Found {len(links)} announcement(s)")

    announcements = []
    total = len(links)
    for index, link in enumerate(links, start=1):
        await page.goto(link["href"], wait_until="domcontentloaded")
        announcement = await page.evaluate(
            """() => {
                const clean = value => value.replace(/\\s+/g, ' ').trim();
                const body = document.querySelector('d2l-html-block')?.getAttribute('html') || '';
                const heading = document.querySelector('h1.d2l-page-title');
                const metadata = document.querySelector('.d2l-textblock');
                return {
                    title: clean(heading?.innerText || ''),
                    date: clean(metadata?.innerText || ''),
                    body
                };
            }"""
        )
        announcement["body"] = re.sub(
            r"\s+",
            " ",
            re.sub(r"<[^>]+>", " ", html.unescape(announcement["body"])),
        ).strip()
        announcement["date"] = re.sub(
            r"Your session expires after .*?stay logged in\.\s*",
            "",
            announcement["date"],
        ).strip()
        announcement["title"] = announcement["title"] or link["title"]
        if announcement["title"] or announcement["body"]:
            announcements.append(announcement)
        if index % 5 == 0 or index == total:
            print(f"  📢 Announcements: {index}/{total}...")
    return announcements


def announcements_to_markdown(announcements: list[dict[str, str]]) -> str:
    """Render announcements as a readable Markdown document."""
    lines = ["# Announcements", ""]
    for announcement in announcements:
        title = announcement["title"] or "Untitled announcement"
        lines.append(f"## {title}")
        if announcement["date"]:
            lines.extend(["", f"*{announcement['date']}*"])
        if announcement["body"]:
            lines.extend(["", announcement["body"]])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _markdown_titles(markdown: str) -> list[str]:
    """The ## headings of an announcements.md document, in order."""
    return [
        line[3:].strip() for line in markdown.splitlines() if line.startswith("## ")
    ]


def find_zoom_frame(page):
    for frame in page.frames:
        if ZOOM_API_HOST in frame.url:
            return frame
    return None


async def wait_for_zoom_frame(page):
    deadline = asyncio.get_running_loop().time() + WAIT_TIMEOUT / 1000
    while asyncio.get_running_loop().time() < deadline:
        zoom_frame = find_zoom_frame(page)
        if zoom_frame:
            return zoom_frame
        await asyncio.sleep(0.1)
    raise TimeoutError(f"Zoom frame did not appear within {WAIT_TIMEOUT}ms")


async def switch_to_cloud_tab(zoom_frame, timeout=WAIT_TIMEOUT):
    """Click the Cloud Recordings tab in the Zoom frame."""
    all_tabs = zoom_frame.locator(".ant-tabs-tab")
    await all_tabs.first.wait_for(state="attached", timeout=timeout)
    tab_count = await all_tabs.count()
    for t in range(tab_count):
        tab = all_tabs.nth(t)
        if "cloud" in (await tab.inner_text()).lower():
            await tab.click()
            return True
    return False


async def load_recordings(page, url: str):
    """Navigate to Zoom LTI URL, click Cloud Recordings, return list of recordings."""
    recordings = []
    recordings_ready = asyncio.Event()

    async def on_response(response):
        nonlocal recordings
        if ZOOM_API_HOST not in response.url:
            return
        if "recording/COURSE" in response.url:
            try:
                data = await response.json()
                recordings = data.get("result", {}).get("list", [])
                recordings_ready.set()
            except (ValueError, KeyError, PlaywrightError):
                pass

    page.on("response", on_response)
    try:
        await page.goto(url, wait_until="domcontentloaded")
        zoom_frame = await wait_for_zoom_frame(page)
        if not await switch_to_cloud_tab(zoom_frame):
            return []
        await asyncio.wait_for(recordings_ready.wait(), timeout=WAIT_TIMEOUT / 1000)
        if recordings:
            await zoom_frame.wait_for_function(
                """() => Array.from(document.querySelectorAll('span[role="button"]'))
                .some(s => s.textContent.trim().length > 0)""",
                timeout=WAIT_TIMEOUT,
            )
    except (TimeoutError, PlaywrightTimeoutError):
        pass
    finally:
        page.remove_listener("response", on_response)

    return recordings


async def get_recording_details(
    page, row_key: int
) -> tuple[list[str], str, object | None]:
    """Click a recording link, intercept file+pwd responses, return (play_urls, password, popup)."""
    play_urls: list[str] = []
    password = ""
    details_ready = asyncio.Event()

    async def on_response(response):
        nonlocal play_urls, password
        if ZOOM_API_HOST not in response.url:
            return
        try:
            content_type = response.headers.get("content-type", "")
            if "json" not in content_type:
                return
            data = await response.json()
        except (ValueError, KeyError, PlaywrightError):
            return
        if "/pwd" in response.url:
            pw = data.get("result", {}).get("password", "")
            if pw:
                password = pw
        elif "/file" in response.url:
            for f in data.get("result", {}).get("recordingFiles", []):
                if f.get("fileType") == "MP4" and f.get("playUrl"):
                    play_urls.append(f["playUrl"])
        if play_urls and password:
            details_ready.set()

    zoom_frame = find_zoom_frame(page)
    if not zoom_frame:
        return [], "", None

    page.on("response", on_response)

    try:
        await zoom_frame.wait_for_function(
            """() => Array.from(document.querySelectorAll('span[role="button"]'))
            .some(s => s.textContent.trim().length > 0)""",
            timeout=WAIT_TIMEOUT,
        )

        clicked = await zoom_frame.evaluate(f"""
            () => {{
                const spans = Array.from(document.querySelectorAll('span[role="button"]'))
                    .filter(s => s.textContent.trim().length > 0);
                if ({row_key} >= spans.length) return 'out-of-range: ' + spans.length;
                spans[{row_key}].click();
                return 'clicked: ' + spans[{row_key}].textContent.trim();
            }}
        """)
        print(f"    📋 List click: {clicked}")

        if "out-of-range" in clicked or "not-found" in clicked:
            return [], "", None

        play_buttons = zoom_frame.locator(".lti-recording-item-play-media")
        await play_buttons.first.wait_for(state="attached", timeout=WAIT_TIMEOUT)

        clicked_play = await zoom_frame.evaluate("""
            () => {
                const playBtns = document.querySelectorAll('.lti-recording-item-play-media');
                if (playBtns.length === 0) return 'no-play-btns';
                for (let i = 0; i < playBtns.length; i++) {
                    const icon = playBtns[i].querySelector('i[aria-label]');
                    const label = icon ? icon.getAttribute('aria-label') : '';
                    if (label.includes('Recording') && !label.includes('Audio')) {
                        playBtns[i].click();
                        return 'clicked-video: ' + label;
                    }
                }
                playBtns[0].click();
                return 'clicked-first: ' + playBtns.length;
            }
        """)
        print(f"    🖱️  Play click: {clicked_play}")

        try:
            await asyncio.wait_for(details_ready.wait(), timeout=WAIT_TIMEOUT / 1000)
        except TimeoutError:
            pass
    except PlaywrightTimeoutError:
        pass
    finally:
        page.remove_listener("response", on_response)

    popup = next((p for p in page.context.pages if p != page), None)
    return play_urls, password, popup


async def reload_cloud_tab(page, module_url):
    """Navigate back to module and switch to cloud recordings tab."""
    await page.goto(module_url, wait_until="domcontentloaded")
    zoom_frame = await wait_for_zoom_frame(page)
    if not await switch_to_cloud_tab(zoom_frame):
        raise RuntimeError("Cloud Recordings tab was not found after module reload")


async def process_module(
    page,
    module_code,
    module_url,
    module_dir,
    skip_existing,
    latest=False,
    headed=False,
    skip_announcements=False,
):
    print(f"\n{'=' * 60}")
    print(f"📚 Module: {module_code}")
    print(f"{'=' * 60}")

    module_dir.mkdir(parents=True, exist_ok=True)

    downloaded = 0
    skipped = 0
    failed = 0

    announcements_path = module_dir / "announcements.md"
    if skip_announcements:
        print("  📢 Announcements: skipped (--skip-announcements)")
    else:
        try:
            print("  📢 Loading announcements...")
            previous = (
                announcements_path.read_text(encoding="utf-8")
                if announcements_path.exists()
                else None
            )
            announcements = await load_announcements(
                page,
                module_url,
                previous_titles=_markdown_titles(previous)
                if previous is not None
                else None,
            )
            if announcements is None:
                print(f"  📢 Announcements unchanged in {announcements_path}")
            elif announcements:
                markdown = announcements_to_markdown(announcements)
                if previous == markdown:
                    print(
                        f"  📢 {len(announcements)} announcement(s) unchanged "
                        f"in {announcements_path}"
                    )
                else:
                    announcements_path.write_text(markdown, encoding="utf-8")
                    print(
                        f"  📢 Saved {len(announcements)} announcement(s) to {announcements_path}"
                    )
            else:
                print("  📢 No announcements found")
        except (ValueError, PlaywrightError) as e:
            print(f"  ⚠️  Could not load announcements: {e}")

    recordings = await load_recordings(page, module_url)
    if not recordings:
        print("  ❌ No recordings found")
        return 0, 0, 1

    print(f"  📋 Found {len(recordings)} recording(s)")

    if latest:
        recordings = recordings[:1]
        print("  🔖 --latest: processing only the most recent recording")

    for i, recording in enumerate(recordings):
        topic = recording.get("topic", "Unknown Recording")
        start_time = recording.get("startTime", "")
        date_str = (
            datetime.fromisoformat(start_time).strftime("%Y-%m-%d")
            if start_time
            else "unknown_date"
        )
        filename = sanitize_filename(f"{topic}_{date_str}")
        output_path = module_dir / f"{filename}.md"

        if skip_existing and output_path.exists():
            print(f"  ⏭️  Skipping '{filename}' (already exists)")
            skipped += 1
            continue

        print(f"  📥 Getting details for: {topic} ({start_time})")

        play_urls = []
        rec_password = ""
        zoom_page = None
        for attempt in range(3):
            play_urls, rec_password, zoom_page = await get_recording_details(page, i)
            if play_urls and rec_password:
                break
            for extra in list(page.context.pages):
                if extra != page:
                    await extra.close()
            zoom_page = None
            if attempt < 2:
                print(f"    🔄 Retrying (attempt {attempt + 2})...")
                await asyncio.sleep(2)
                await reload_cloud_tab(page, module_url)

        if not play_urls or not rec_password:
            print(f"  ⚠️  Could not get details for '{topic}'")
            failed += 1
            await reload_cloud_tab(page, module_url)
            continue

        print(f"  📥 Downloading transcript for: {topic} ({len(play_urls)} part(s))")

        try:
            if zoom_page is None:
                zoom_page = await page.context.new_page()
            parts = []
            for idx, part_url in enumerate(play_urls, start=1):
                if len(play_urls) > 1:
                    print(f"    📄 Part {idx}/{len(play_urls)}...")
                parts.append(
                    await fetch_zoom_recording(
                        zoom_page, part_url, rec_password, headed=headed
                    )
                )
            output_path.write_text("\n\n".join(parts), encoding="utf-8")
            print(f"✅ Transcript saved to {output_path}")
            downloaded += 1
        except (RuntimeError, PlaywrightError, TimeoutError) as e:
            print(f"  ❌ Failed to download '{topic}': {str(e) or type(e).__name__}")
            failed += 1
        finally:
            for extra in list(page.context.pages):
                if extra != page:
                    await extra.close()

        await reload_cloud_tab(page, module_url)
    return downloaded, skipped, failed


async def run(args):
    load_dotenv(ENV_PATH)

    email = args.email or os.getenv("D2L_EMAIL")
    password = args.password or os.getenv("D2L_PASSWORD")
    base_url = args.base_url or os.getenv(
        "D2L_BASE_URL", "https://xsite.singaporetech.edu.sg"
    )

    if not email or not password:
        print("❌ D2L credentials required.")
        print("   Use --email/--password flags or set D2L_EMAIL/D2L_PASSWORD in .env")
        sys.exit(1)

    try:
        config = load_config()
    except AdminError as exc:
        print(f"❌ {exc}")
        sys.exit(1)
    modules = config.get("modules", {})

    if not modules:
        print("❌ No modules configured.")
        sys.exit(1)

    try:
        modules = select_modules(modules, args.module_codes)
    except AdminError as exc:
        print(f"❌ {exc}")
        sys.exit(1)

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=not args.headed
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()

            await login_to_d2l(page, email, password, base_url)

            total_downloaded = 0
            total_skipped = 0
            total_failed = 0

            for module_code, module_config in modules.items():
                module_url = module_config.get("url", "")
                if not module_url:
                    print(f"❌ No URL for module: {module_code}")
                    continue

                module_dir = resolve_module_dir(
                    config, module_code, module_config, args.output_dir
                )
                if (
                    not args.output_dir
                    and not module_config.get("output_dir")
                    and not module_dir.is_absolute()
                ):
                    print(
                        f"⚠️  Module {module_code} has no 'output_dir' in config.json; "
                        f"writing to {module_dir} (resolved against cwd: {Path.cwd()})"
                    )

                d, s, f = await process_module(
                    page,
                    module_code,
                    module_url,
                    module_dir,
                    args.skip_existing,
                    args.latest,
                    args.headed,
                    skip_announcements=args.skip_announcements,
                )
                total_downloaded += d
                total_skipped += s
                total_failed += f
        finally:
            await context.close()
        print(f"\n{'=' * 60}")
        print("📊 Summary")
        print(f"{'=' * 60}")
        print(f"  ✅ Downloaded: {total_downloaded}")
        print(f"  ⏭️  Skipped:    {total_skipped}")
        print(f"  ❌ Failed:     {total_failed}")


EXAMPLES = """examples:
  zoom-transcriptions                              # everything missing
  zoom-transcriptions --module INF2001,INF2004 --latest
  zoom-transcriptions --no-skip-existing --headed   # overwrite, show Chromium
  zoom-transcriptions --skip-announcements          # skip the News crawl
  zoom-transcriptions --list --module INF2003
  zoom-transcriptions --list-modules
  zoom-transcriptions --add-module INF2005 --url "https://.../quickLink.d2l?...&ou=213999"
  zoom-transcriptions --edit-module INF2005 --folder-name transcripts
  zoom-transcriptions --set-module-field url --value "https://..." --module INF2001,INF2003
  zoom-transcriptions --remove-module INF2005 --yes
  zoom-transcriptions --set-email you@example.com
  zoom-transcriptions --set-password                # hidden prompt
  zoom-transcriptions --set-base-url https://xsite.singaporetech.edu.sg
  zoom-transcriptions --menu
"""


def _version() -> str:
    try:
        return importlib.metadata.version("zoom-transcriptions")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zoom-transcriptions",
        description=(
            "Download Zoom lecture transcripts from D2L and manage the modules they come from. "
            "With no action flag, every missing transcript is downloaded."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EXAMPLES,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")

    auth = parser.add_argument_group("authentication (defaults come from .env)")
    auth.add_argument("--email", help="D2L email address")
    auth.add_argument("--password", help="D2L password")
    auth.add_argument("--base-url", metavar="URL", help="D2L base URL")

    fetch = parser.add_argument_group("what to download")
    fetch.add_argument(
        "--module",
        action="append",
        metavar="CODE[,CODE]",
        help="only these modules; repeatable and comma-separated",
    )
    fetch.add_argument(
        "--latest", action="store_true", help="only the newest recording per module"
    )
    fetch.add_argument(
        "--no-skip-existing",
        action="store_false",
        dest="skip_existing",
        help="overwrite transcripts that already exist",
    )
    fetch.add_argument(
        "--skip-announcements",
        action="store_true",
        help="do not refresh announcements.md (faster repeat runs)",
    )
    fetch.add_argument(
        "--output-dir",
        metavar="DIR",
        help="write transcripts here instead of the config paths "
        "(with --add-module/--edit-module: the module's base folder)",
    )
    fetch.add_argument(
        "--headed", action="store_true", help="show Chromium so you can solve a CAPTCHA"
    )

    offline = parser.add_argument_group("saved transcripts and menu")
    offline.add_argument(
        "-l",
        "--list",
        action="store_true",
        dest="list_transcripts",
        help="list saved transcripts and exit (no login needed)",
    )
    offline.add_argument(
        "--list-modules", action="store_true", help="show configured modules and exit"
    )
    offline.add_argument(
        "--menu", action="store_true", help="open the interactive menu"
    )

    modules = parser.add_argument_group(
        "manage modules (writes config.json, keeps a .bak)"
    )
    modules.add_argument(
        "--add-module", metavar="CODE", help="add a module (--url required)"
    )
    modules.add_argument(
        "--edit-module", metavar="CODE", help="change a module's fields"
    )
    modules.add_argument(
        "--new-code", metavar="CODE", help="rename the module (with --edit-module)"
    )
    modules.add_argument(
        "--remove-module", metavar="CODE[,CODE]", help="delete one or more modules"
    )
    modules.add_argument(
        "--set-module-field",
        metavar="FIELD",
        choices=MODULE_FIELDS,
        help="set one field on every module given with --module",
    )
    modules.add_argument(
        "--value", metavar="VALUE", help="new value for --set-module-field"
    )
    modules.add_argument(
        "--url", metavar="URL", help="D2L Zoom LTI URL (--add/--edit-module)"
    )
    modules.add_argument(
        "--folder-name",
        metavar="NAME",
        help="transcript subfolder (--add/--edit-module)",
    )
    modules.add_argument(
        "--force", action="store_true", help="accept a URL that fails validation"
    )
    modules.add_argument(
        "--yes", action="store_true", help="skip the delete confirmation"
    )

    credentials = parser.add_argument_group("manage credentials (writes .env)")
    credentials.add_argument("--set-email", metavar="EMAIL", help="update D2L_EMAIL")
    credentials.add_argument(
        "--set-password",
        nargs="?",
        const="",
        metavar="VALUE",
        help="update D2L_PASSWORD; prompts with hidden input when VALUE is omitted",
    )
    credentials.add_argument(
        "--set-base-url", metavar="URL", help="update D2L_BASE_URL"
    )
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    from .viewer import ensure_utf8_output

    ensure_utf8_output()

    actions = [
        name
        for name, active in (
            ("--menu", args.menu),
            ("--list", args.list_transcripts),
            ("--list-modules", args.list_modules),
            ("--add-module", args.add_module is not None),
            ("--edit-module", args.edit_module is not None),
            ("--remove-module", args.remove_module is not None),
            ("--set-module-field", args.set_module_field is not None),
            ("--set-email", args.set_email is not None),
            ("--set-password", args.set_password is not None),
            ("--set-base-url", args.set_base_url is not None),
        )
        if active
    ]
    if len(actions) > 1:
        parser.error(f"choose one action at a time (got {', '.join(actions)})")

    codes = split_codes(args.module)

    try:
        if args.list_modules:
            print(admin_list_modules())
            return
        if args.add_module is not None:
            print(
                admin_add_module(
                    args.add_module,
                    args.url,
                    args.output_dir,
                    args.folder_name,
                    args.force,
                )
            )
            return
        if args.edit_module is not None:
            print(
                admin_edit_module(
                    args.edit_module,
                    args.new_code,
                    args.url,
                    args.output_dir,
                    args.folder_name,
                    args.force,
                )
            )
            return
        if args.remove_module is not None:
            print(admin_remove_modules(split_codes([args.remove_module]), args.yes))
            return
        if args.set_module_field is not None:
            if args.value is None:
                parser.error("--set-module-field requires --value")
            if not codes:
                parser.error("--set-module-field requires --module")
            print(
                admin_set_module_field(
                    codes, args.set_module_field, args.value, args.force
                )
            )
            return
        if (
            args.set_email is not None
            or args.set_password is not None
            or args.set_base_url is not None
        ):
            print(
                admin_set_credentials(
                    args.set_email, args.set_password, args.set_base_url
                )
            )
            return
    except AdminError as exc:
        print(f"❌ {exc}")
        sys.exit(1)

    if args.menu:
        from .menu import run_menu

        sys.exit(run_menu())

    if args.list_transcripts:
        from .viewer import list_transcriptions

        try:
            config = load_config()
        except AdminError as exc:
            print(f"❌ {exc}")
            sys.exit(1)
        modules = config.get("modules", {})
        try:
            modules = select_modules(modules, codes)
        except AdminError as exc:
            print(f"❌ {exc}")
            sys.exit(1)
        sys.exit(list_transcriptions(modules, config, args.output_dir))

    args.module_codes = codes
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
