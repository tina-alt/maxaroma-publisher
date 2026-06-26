#!/usr/bin/env python3
"""
skool_poster.py — Enhanced version
- Reads category from sheet
- Auto-updates sheet with posted status + timestamp
- Supports multiple Skool accounts
"""

import requests
import csv
import json
import io
import os
import re
import sys
import time
from pathlib import Path
from datetime import datetime
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
import gspread
from google.oauth2.service_account import Credentials
import undetected_chromedriver as uc
from selenium.common.exceptions import SessionNotCreatedException
try:
    import pillow_avif  # noqa: F401 — registers AVIF read support in Pillow
except ImportError:
    pass
from PIL import Image

# ── CONFIG ────────────────────────────────────────────────────────────────────
SHEET_ID              = "1bUKgAkbLyLLnnMe8f435tzjG2Q037ufK1PweRPzphdk"
COMMUNITY_SLUG        = "bos"
DEFAULT_ACCOUNT       = "Antonio Centos"   # the account used to post; no prompt
TITLE_MATCH_CHARS     = 20                  # how many leading title letters identify a post
IMAGES_PER_POST       = 3                   # how many images to attach (from the post's links)
HTTP_HEADERS          = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                         "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
CREDENTIALS_FILE      = Path(__file__).parent / "google_credentials.json"
COOKIES_BASE_DIR      = Path(__file__).parent / "accounts"
TEMP_DIR              = Path(__file__).parent / "tmp"

# Server mode: no screen, no human watching. HEADLESS defaults to True so the
# same script that runs on the VPS also runs headless if tested on a desktop
# without setting anything; set HEADLESS=false locally to watch it in a real
# browser window like before.
HEADLESS              = os.environ.get("HEADLESS", "true").strip().lower() != "false"
LOG_DIR               = Path(os.environ.get("LOG_DIR", Path(__file__).parent / "logs"))
# ─────────────────────────────────────────────────────────────────────────────


def log_run(status):
    """Append one timestamped line to today's run-log (e.g. logs/run-2026-06-26.log)."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"run-{datetime.now().strftime('%Y-%m-%d')}.log"
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | {status}\n"
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(line)


# ── SHEET ─────────────────────────────────────────────────────────────────────

class SheetManager:
    """Handle all Google Sheets operations."""

    def __init__(self):
        self.sheet = None
        self._connect()

    def _connect(self):
        """Connect to Google Sheets using a service account. Reads the key from the
        GOOGLE_CREDENTIALS_JSON env var (paste the full JSON key content) if set —
        that's how the VPS gets it without committing the file to git. Falls back
        to the local google_credentials.json file for local testing."""
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        for attempt in range(1, 4):
            try:
                env_creds = os.environ.get("GOOGLE_CREDENTIALS_JSON")
                if env_creds:
                    creds = Credentials.from_service_account_info(json.loads(env_creds), scopes=scopes)
                else:
                    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=scopes)
                gc = gspread.authorize(creds)
                self.sheet = gc.open_by_key(SHEET_ID).sheet1
                print("  ✅ Connected to Google Sheet")
                return
            except FileNotFoundError:
                raise RuntimeError(
                    f"google_credentials.json not found at {CREDENTIALS_FILE} "
                    "(and GOOGLE_CREDENTIALS_JSON env var is not set)"
                )
            except Exception as e:
                if attempt < 3:
                    print(f"  ⚠️  Connection attempt {attempt} failed ({e}), retrying...")
                    time.sleep(3)
                else:
                    raise RuntimeError(f"Could not connect to sheet: {e}")

    def read_all(self):
        """Read all rows from sheet, return as list of dicts."""
        try:
            values = self.sheet.get_all_values()
            if not values or len(values) < 2:
                return []
            headers = values[0]
            rows = []
            for row_vals in values[1:]:
                row_dict = {}
                for i, header in enumerate(headers):
                    row_dict[header.strip()] = row_vals[i].strip() if i < len(row_vals) else ""
                rows.append(row_dict)
            return rows
        except Exception as e:
            raise RuntimeError(f"Could not read sheet: {e}")

    def update_row(self, row_number, updates):
        """Update a specific row (row_number is 1-indexed from top of sheet, including header)."""
        try:
            # Get headers
            headers = self.sheet.row_values(1)
            # Build update dict: column letter -> value
            for key, val in updates.items():
                if key in headers:
                    col_idx = headers.index(key) + 1  # 1-indexed
                    self.sheet.update_cell(row_number, col_idx, val)
            print(f"  ✅ Sheet updated: row {row_number}")
        except Exception as e:
            print(f"  ⚠️  Could not update sheet: {e}")


def next_queued(rows):
    """Find first row with status='queued'."""
    for i, row in enumerate(rows, start=2):  # start=2 because row 1 is header
        if row.get("status", "").strip().lower() == "queued":
            return row, i
    return None, None


def previous_posted(rows, row_number):
    """Yesterday's post = the most recent already-'posted' row above today's row.
    row_number is the 1-indexed sheet row of today's post (header is row 1)."""
    current_index = row_number - 2  # convert sheet row -> index into rows list
    for i in range(current_index - 1, -1, -1):
        if rows[i].get("status", "").strip().lower() == "posted":
            return rows[i]
    return None


def parse_images(cell):
    """Parse space/comma-separated image links."""
    return [x.strip() for x in cell.replace(",", " ").split() if x.strip()]


# ── IMAGES ────────────────────────────────────────────────────────────────────
# Images come from the affiliate links already in the post: follow each link to the
# product page, read its share image (og:image), convert to JPEG (handles AVIF), and
# upload that to Skool. Uses Pillow + pillow-avif-plugin, which run on Windows AND the
# Linux VPS — no OS-specific tools. A non-empty image_links cell overrides this.

def to_jpeg(image_bytes, index):
    """Convert any image bytes (AVIF/WebP/PNG/JPEG) to a JPEG file Skool accepts."""
    img = Image.open(io.BytesIO(image_bytes))
    if img.mode != "RGB":
        img = img.convert("RGB")
    dest = TEMP_DIR / f"image_{index}.jpg"
    img.save(dest, "JPEG", quality=90)
    return str(dest)


def http_get(url, **kwargs):
    return requests.get(url, headers=HTTP_HEADERS, timeout=30, **kwargs)


def detect_chrome_major_version():
    """Read the installed Chrome's major version directly from disk, instead of
    letting undetected_chromedriver look it up online — that online lookup is
    unreliable over VPN (seen failing with an SSL error)."""
    import subprocess
    chrome_path = uc.find_chrome_executable()
    if sys.platform == "win32":
        # chrome.exe --version often just forwards to an already-running
        # instance instead of printing anything, so read the file's version info.
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-Item '{chrome_path}').VersionInfo.ProductVersion"],
            text=True,
        )
    else:
        out = subprocess.check_output([chrome_path, "--version"], text=True)
    m = re.search(r"(\d+)\.", out)
    return int(m.group(1)) if m else None


def _chrome_options():
    options = uc.ChromeOptions()
    if HEADLESS:
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=1920,1080")
    return options


def make_product_browser():
    """Launch a Chrome browser that can get past Maxaroma's Cloudflare bot-check
    (plain requests/Playwright get a 403 'Attention Required' block page; the
    scanner already solved this with undetected_chromedriver, so reuse it here)."""
    version = detect_chrome_major_version()
    try:
        return uc.Chrome(options=_chrome_options(), version_main=version) if version else uc.Chrome(options=_chrome_options())
    except SessionNotCreatedException as e:
        m = re.search(r"Current browser version is (\d+)", str(e))
        if not m:
            raise
        return uc.Chrome(options=_chrome_options(), version_main=int(m.group(1)))


def extract_product_image(html):
    """Maxaroma has no og:image meta tag — the image is in the schema.org
    Product JSON-LD block's "image" field. Maxaroma also stores a nicer second
    shot (notes/lifestyle, not just the bottle) at the same filename with a
    "_1" suffix — prefer that one if it exists, else fall back to the main image."""
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and item.get("@type") == "Product" and item.get("image"):
                main_url = item["image"]
                base, _, query = main_url.partition("?")
                stem, ext = base.rsplit(".", 1)
                alt_url = f"{stem}_1.{ext}" + (f"?{query}" if query else "")
                try:
                    if http_get(alt_url).status_code == 200:
                        return alt_url
                except requests.RequestException:
                    pass
                return main_url
    return ""


def image_from_link(driver, link, index):
    """affiliate link -> product page (via real browser, past Cloudflare) ->
    schema.org image -> JPEG file. Returns path or None."""
    driver.get(link)
    time.sleep(4)
    img_url = extract_product_image(driver.page_source)
    if not img_url:
        return None
    return to_jpeg(http_get(img_url).content, index)


def download_drive_image(drive_url, index):
    """Manual override path: download a Google Drive shared image, then JPEG it."""
    file_id = drive_url.split("/d/")[1].split("/")[0]
    dl_url  = f"https://drive.google.com/uc?id={file_id}&export=download"
    session = requests.Session()
    resp    = session.get(dl_url, headers=HTTP_HEADERS, timeout=30)
    token = next((v for k, v in resp.cookies.items() if k.startswith("download_warning")), None)
    if token:
        resp = session.get(f"{dl_url}&confirm={token}", headers=HTTP_HEADERS, timeout=30)
    return to_jpeg(resp.content, index)


def extract_links(text, limit):
    """First `limit` distinct http(s) links from the post body, in order."""
    seen = []
    for raw in re.findall(r"https?://\S+", text or ""):
        url = raw.rstrip(").,")
        if url not in seen:
            seen.append(url)
    return seen[:limit]


def acquire_images(post):
    """Get up to IMAGES_PER_POST image files for the post.
    Default: derive from the affiliate links in the body.
    Override: if the image_links cell is filled, use those (Drive or direct URLs)."""
    TEMP_DIR.mkdir(exist_ok=True)
    for f in TEMP_DIR.glob("*"):
        f.unlink()

    paths = []
    manual = parse_images(post.get("image_links", ""))

    if manual:
        print("  Using image_links from the sheet (manual override)...")
        for i, src in enumerate(manual[:IMAGES_PER_POST], 1):
            try:
                if "drive.google.com" in src:
                    paths.append(download_drive_image(src, i))
                else:
                    paths.append(to_jpeg(http_get(src).content, i))
                print(f"  ✅ Image {i}")
            except Exception as e:
                print(f"  ⚠️  Image {i} failed: {e}")
    else:
        links = extract_links(post.get("post_text", ""), IMAGES_PER_POST)
        print(f"  Fetching {len(links)} image(s) from the post's links...")
        driver = make_product_browser()
        try:
            for i, link in enumerate(links, 1):
                try:
                    path = image_from_link(driver, link, i)
                    if path:
                        paths.append(path)
                        print(f"  ✅ Image {i}")
                    else:
                        print(f"  ⚠️  No image found at link {i}")
                except Exception as e:
                    print(f"  ⚠️  Image {i} failed: {e}")
        finally:
            driver.quit()

    return paths


# ── ACCOUNTS ──────────────────────────────────────────────────────────────────

def get_session_file(account_name):
    """Get the path to a session file for a given account."""
    COOKIES_BASE_DIR.mkdir(exist_ok=True)
    return COOKIES_BASE_DIR / f"{account_name}.json"


def load_cookies(account_name):
    """Load saved session for an account. Checks SKOOL_SESSION_COOKIES env var first
    (paste the JSON cookie array there for the VPS — see README), else falls back to
    the local accounts/<name>.json file used during local testing."""
    env_cookies = os.environ.get("SKOOL_SESSION_COOKIES")
    if env_cookies:
        return json.loads(env_cookies)
    path = get_session_file(account_name)
    if path.exists():
        return json.loads(path.read_text())
    return None


def save_cookies(account_name, cookies):
    """Save session for an account."""
    path = get_session_file(account_name)
    path.write_text(json.dumps(cookies, indent=2))
    print(f"  💾 Session saved for account '{account_name}'")


def list_saved_accounts():
    """List all saved account names."""
    if not COOKIES_BASE_DIR.exists():
        return []
    return [f.stem for f in COOKIES_BASE_DIR.glob("*.json")]


def auto_account():
    """Use the configured default account, falling back to the only saved one."""
    if DEFAULT_ACCOUNT:
        return DEFAULT_ACCOUNT
    saved = list_saved_accounts()
    return saved[0] if saved else "default"


# ── BROWSER ───────────────────────────────────────────────────────────────────

def screenshot(page, name):
    path = Path(__file__).parent / f"debug_{name}.png"
    page.screenshot(path=str(path))
    print(f"  📸 Screenshot: {path.name}")


def ensure_logged_in(page, account_name):
    """Navigate to community and ensure logged in."""
    page.goto(f"https://www.skool.com/{COMMUNITY_SLUG}", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2000)

    if "login" in page.url.lower() or page.locator("text=Log in").count() > 0:
        if HEADLESS:
            # No human watching on the server — can't wait for a manual login.
            # The session must already be valid (refresh it with one HEADLESS=false
            # run locally, then update the SKOOL_SESSION_COOKIES env var).
            raise RuntimeError(
                f"Not logged in to account '{account_name}' and running headless/unattended — "
                "the saved Skool session has expired. Run once locally with HEADLESS=false to "
                "log in again, then copy the refreshed cookies into SKOOL_SESSION_COOKIES."
            )
        print(f"\n⚠️  Not logged in to account '{account_name}'.")
        print("   Log in in the browser, then press Enter here.")
        input("   → Press Enter once logged in: ")
        save_cookies(account_name, page.context.cookies())
        page.goto(f"https://www.skool.com/{COMMUNITY_SLUG}", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2000)

    print(f"  ✅ Logged in as {account_name}")


def _category_unselected(page):
    """True if the 'Select a category' placeholder is still visible (i.e. nothing chosen)."""
    return page.evaluate("""() => {
        const w = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
        let n;
        while (n = w.nextNode()) {
            if ((n.innerText || '').trim() === 'Select a category') {
                const r = n.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) return true;
            }
        }
        return false;
    }""")


def _dump_category_structure(page, category):
    """Save the real DOM structure of the category option so the selector can be fixed."""
    try:
        dump = page.evaluate("""(target) => {
            const out = [];
            const w = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
            let n;
            while (n = w.nextNode()) {
                const t = (n.innerText || '').trim();
                const r = n.getBoundingClientRect();
                if (r.width > 0 && r.height > 0 &&
                    t.startsWith(target) && t.length < target.length + 12) {
                    out.push({
                        tag: n.tagName, role: n.getAttribute('role'),
                        cls: n.className, children: n.children.length,
                        rectTop: Math.round(r.top), rectLeft: Math.round(r.left),
                        outer: n.outerHTML.slice(0, 500)
                    });
                }
            }
            return JSON.stringify(out, null, 2);
        }""", category)
        (Path(__file__).parent / "category_dump.json").write_text(dump, encoding="utf-8")
        print("  📑 Saved dropdown structure to category_dump.json")
    except Exception:
        pass


def select_category(page, category):
    """Open the category dropdown and click the option, then verify it registered."""
    print(f"  Selecting category '{category}'...")

    # 1. Open the dropdown with a native click (proven to open it reliably)
    try:
        page.get_by_text("Select a category", exact=True).first.click(timeout=5000)
    except Exception:
        print("  ⚠️  Could not open the category dropdown")
        return False

    page.wait_for_timeout(1200)

    # 2. Click the option. Skool renders the dropdown as a pop-up layer appended at
    #    the END of the page, so the real option is the LAST visible text match
    #    (earlier matches are category chips on feed posts behind the modal).
    try:
        loc = page.get_by_text(category, exact=False)
        n = loc.count()
        for i in range(n - 1, -1, -1):          # scan bottom-up
            el = loc.nth(i)
            try:
                if el.is_visible():
                    el.click(timeout=3000)
                    break
            except Exception:
                continue
    except Exception:
        pass

    page.wait_for_timeout(1200)

    # 3. Verify it actually registered
    if not _category_unselected(page):
        print("  ✅ Category selected (verified)")
        return True

    # Failed — capture the real structure so it can be fixed permanently
    print("  ❌ Category click did not register")
    _dump_category_structure(page, category)
    screenshot(page, "05_category")
    return False


def fill_post_form(page, post, image_paths):
    """Fill in the post form with title, body, images, category."""

    print("  Clicking 'Write something'...")
    try:
        page.locator("text=Write something").first.click()
        page.wait_for_timeout(1500)
    except PlaywrightTimeout:
        screenshot(page, "01_write_something")
        return False

    print("  Filling title...")
    try:
        title_input = page.locator("input[placeholder*='itle']").first
        title_input.wait_for(timeout=5000)
        title_input.fill(post["title"])
    except PlaywrightTimeout:
        screenshot(page, "02_title")
        return False

    print("  Filling body text...")
    try:
        body = page.locator("div[contenteditable='true']").first
        body.wait_for(timeout=5000)
        body.click()
        page.evaluate(
            "(text) => { document.execCommand('selectAll'); document.execCommand('insertText', false, text); }",
            post["post_text"]
        )
        page.wait_for_timeout(500)
    except PlaywrightTimeout:
        screenshot(page, "03_body")
        return False

    if image_paths:
        print(f"  Uploading {len(image_paths)} image(s)...")
        try:
            file_input = page.locator("input[type='file']").first
            file_input.set_input_files(image_paths)
            page.wait_for_timeout(3000)
        except Exception as e:
            print(f"  ⚠️  Image upload: {e}")

    # Category from sheet
    category = post.get("category", "").strip()
    if category:
        if not select_category(page, category):
            print(f"  ⚠️  Auto-select missed — select '{category}' in the browser before posting.")

    return True


def title_marker(post):
    """First TITLE_MATCH_CHARS characters of the title — used to find the post on the
    feed. The start of a title is always visible (only the end gets truncated)."""
    return (post.get("title", "") if post else "").strip()[:TITLE_MATCH_CHARS]


def open_post_by_title(page, marker):
    """Find a post on the feed by the start of its title and open it (detail view).
    Returns True if a post was opened."""
    page.goto(f"https://www.skool.com/{COMMUNITY_SLUG}", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    loc = page.get_by_text(marker, exact=False)
    n = loc.count()
    for i in range(n):
        el = loc.nth(i)
        try:
            if el.is_visible():
                el.click()
                page.wait_for_timeout(2500)
                return True
        except Exception:
            continue
    return False


def open_post_dotmenu(page):
    """Open the post's '...' menu. We don't know its exact selector, so we tag the
    small text-less icon buttons in the TOP-RIGHT area (where '...' sits) and fire
    real mouse events on each — no scrolling, so the page doesn't bounce — until the
    menu appears (detected by 'Copy link' becoming visible). Returns True if opened."""

    # Tag candidate buttons, sorted topmost then rightmost ('...' is rightmost up top).
    count = page.evaluate("""() => {
        const W = window.innerWidth;
        const all = Array.from(document.querySelectorAll("button, [role='button']"));
        const cands = [];
        for (const el of all) {
            if ((el.innerText || '').trim().length > 2) continue;   // '...' has no text
            const r = el.getBoundingClientRect();
            if (r.width === 0 || r.width > 70 || r.height > 70) continue;
            if (!(r.top > 60 && r.top < 700)) continue;             // top area, not nav
            if (r.left < W * 0.5) continue;                         // right side
            cands.push(el);
        }
        cands.sort((a, b) => {
            const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
            return ra.top - rb.top || rb.left - ra.left;
        });
        cands.forEach((n, i) => n.setAttribute('data-dot-cand', i));
        return cands.length;
    }""")

    for i in range(count):
        fired = page.evaluate("""(i) => {
            const el = document.querySelector('[data-dot-cand="' + i + '"]');
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const o = {bubbles: true, cancelable: true, view: window,
                       clientX: r.left + r.width / 2, clientY: r.top + r.height / 2};
            el.dispatchEvent(new PointerEvent('pointerdown', o));
            el.dispatchEvent(new MouseEvent('mousedown', o));
            el.dispatchEvent(new PointerEvent('pointerup', o));
            el.dispatchEvent(new MouseEvent('mouseup', o));
            el.dispatchEvent(new MouseEvent('click', o));
            return true;
        }""", i)
        if not fired:
            continue
        page.wait_for_timeout(500)
        copy = page.get_by_text("Copy link", exact=False).first
        if copy.count() > 0 and copy.is_visible():
            return True
        page.keyboard.press("Escape")     # wrong button — close any popup, try next
        page.wait_for_timeout(200)
    return False


def click_menu_item(page, text):
    """Click a visible menu item whose text contains `text`."""
    loc = page.get_by_text(text, exact=False)
    for i in range(loc.count()):
        el = loc.nth(i)
        try:
            if el.is_visible():
                el.click()
                page.wait_for_timeout(1500)
                return True
        except Exception:
            continue
    return False


def unpin_previous_post(page, prev_post):
    """Open yesterday's post and unpin it. If it isn't pinned anymore, or can't be
    found, just move on — today's post still gets pinned afterward."""
    if not prev_post:
        print("  ℹ️  No previous post recorded in the sheet — nothing to unpin")
        return

    marker = title_marker(prev_post)
    print(f"  Opening yesterday's post ('{marker}') to unpin...")

    if not open_post_by_title(page, marker):
        print("  ℹ️  Yesterday's post not found — nothing to unpin")
        return

    if not open_post_dotmenu(page):
        print("  ⚠️  Could not open the '...' menu on yesterday's post")
        screenshot(page, "08_unpin_menu")
        return

    if click_menu_item(page, "Unpin from feed"):
        print("  ✅ Yesterday's post unpinned")
    else:
        # No 'Unpin from feed' option means it's already unpinned — fine.
        print("  ℹ️  No 'Unpin from feed' option — already unpinned")
        page.keyboard.press("Escape")


def pin_new_post(page, post):
    """Open today's post and pin it to the feed."""
    print("  Opening today's post to pin...")
    marker = title_marker(post)

    if not open_post_by_title(page, marker):
        print("  ⚠️  Could not find today's post to pin")
        screenshot(page, "07_pin_not_found")
        return

    if not open_post_dotmenu(page):
        print("  ⚠️  Could not open the '...' menu on today's post")
        screenshot(page, "09_pin_menu")
        return

    # 'Pin to feed' — NOT 'Pin to course page'.
    if click_menu_item(page, "Pin to feed"):
        print("  ✅ Today's post pinned")
    else:
        print("  ⚠️  Could not find 'Pin to feed' option")
        screenshot(page, "09_pin_menu")
        page.keyboard.press("Escape")


# ── MAIN ──────────────────────────────────────────────────────────────────────

def main():

    print("📋 Reading Google Sheet...")
    sheet_mgr = SheetManager()
    rows = sheet_mgr.read_all()

    post, row_number = next_queued(rows)
    if not post:
        print("ℹ️  No queued posts. Nothing to do.")
        return "SKIPPED: no queued posts"

    prev_post = previous_posted(rows, row_number)   # yesterday's post (to unpin)

    print("\n" + "=" * 60)
    print("🔍  POST PREVIEW:")
    print("=" * 60)
    print(f"  DATE     : {post['date']}")
    print(f"  TITLE    : {post['title']}")
    print(f"  CATEGORY : {post.get('category', 'N/A')}")
    print(f"\n  BODY:\n")
    for line in post["post_text"].splitlines():
        print(f"    {line}")
    print("=" * 60)

    # Images — derived from the post's affiliate links (or image_links override)
    print("\n📥 Getting images...")
    image_paths = acquire_images(post)
    print(f"  → {len(image_paths)} image(s) ready")

    account_name = auto_account()
    print(f"\n👤 Using account: {account_name}")

    with sync_playwright() as p:
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
        if HEADLESS:
            launch_args.append("--window-size=1920,1080")
        else:
            launch_args.append("--start-maximized")
        browser = p.chromium.launch(headless=HEADLESS, slow_mo=0 if HEADLESS else 400, args=launch_args)
        context = browser.new_context(
            permissions=["clipboard-read", "clipboard-write"],
            viewport={"width": 1920, "height": 1080} if HEADLESS else None,
            no_viewport=not HEADLESS,   # locally: use the full maximized window, not a fixed viewport
        )

        cookies = load_cookies(account_name)
        if cookies:
            context.add_cookies(cookies)
            print(f"\n✅ Loaded session for '{account_name}'")

        page = context.new_page()
        ensure_logged_in(page, account_name)

        # 1. Unpin yesterday's post FIRST (before creating the new one)
        print("\n📌 Unpinning yesterday's post...")
        unpin_previous_post(page, prev_post)

        # 2. Create today's post (back on the feed)
        page.goto(f"https://www.skool.com/{COMMUNITY_SLUG}", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
        print("\n📝 Filling form...")
        ok = fill_post_form(page, post, image_paths)

        if not ok:
            print("\n❌ Stopped due to error.")
            browser.close()
            return "FAILED: could not fill the post form"

        # Submit — no manual review step in the unattended version; the form
        # was already verified working during the supervised manual runs.
        print("\n  Posting...")
        try:
            btn = page.locator("button:has-text('Post'), button:has-text('Submit')").first
            btn.wait_for(timeout=5000)
            btn.click()
            page.wait_for_timeout(3000)
            print("  ✅ Posted!")
        except PlaywrightTimeout:
            print("  ❌ Could not find Post button.")
            browser.close()
            return "FAILED: could not find the Post button"

        # 3. Pin today's post
        print("\n📌 Pinning today's post...")
        pin_new_post(page, post)

        # 4. Update sheet
        print("\n📝 Updating sheet...")
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sheet_mgr.update_row(row_number, {
            "status": "posted",
            "posted_at": timestamp
        })

        print("\n" + "=" * 60)
        print("🎉  SUCCESS!")
        print(f"  ✅ Posted")
        print(f"  ✅ Sheet updated")
        print(f"  ✅ Pin/unpin handled")
        print("=" * 60)

        browser.close()
        return f"SUCCESS: posted '{post['title']}'"


if __name__ == "__main__":
    try:
        result = main()
    except Exception as e:
        result = f"FAILED: unexpected error: {e}"
    print(f"\n{result}")
    log_run(result)
    if result.startswith("FAILED"):
        sys.exit(1)
