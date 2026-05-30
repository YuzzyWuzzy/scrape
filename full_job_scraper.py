import asyncio
import tempfile
import aiohttp
from playwright.async_api import async_playwright
from playwright_stealth import Stealth
import random
import csv
import os
from pathlib import Path
from datetime import datetime

# ================== CONFIG ==================
SEARCH_QUERY = "software engineer"
LOCATIONS = ["New York, NY", "London, UK", "Toronto, Canada", "Berlin, Germany", "Sydney, Australia", "Singapore", "Amsterdam, Netherlands"]
NUM_PAGES = 4

PROXIES = [
    {"server": "http://isp.decodo.com:10008", "username": "spowft4yw8", "password": "5o5dTLmveFzq+nc16E"},
]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
]

CAPTCHA_API_KEY = "1ddaf98b5d20d0ea9cfe91952d304c1b"  # Replace with your key

CSV_FILE = "all_job_data.csv"
DEBUG_DIR = Path("./debug_jobs")
DEBUG_DIR.mkdir(exist_ok=True)


async def log(message):
    print(f"{datetime.now().strftime('%H:%M:%S')} | {message}")


async def dump_debug(page, name):
    """Save HTML + screenshot when a scraper returns 0 results for diagnosis."""
    safe = name.replace(" ", "_").replace(",", "")
    shot = str(DEBUG_DIR / f"DEBUG_{safe}.png")
    html_file = str(DEBUG_DIR / f"DEBUG_{safe}.html")
    try:
        await page.screenshot(path=shot, full_page=True)
        html = await page.content()
        with open(html_file, "w", encoding="utf-8") as f:
            f.write(html)
        title = await page.title()
        url = page.url
        await log(f"  🔍 Debug dump → title: '{title}' | url: {url}")
        await log(f"  🔍 Screenshot: {shot}")
        await log(f"  🔍 HTML: {html_file}")
    except Exception as e:
        await log(f"  🔍 Debug dump failed: {e}")


def save_jobs(jobs):
    # Fix: check size too so an empty file still gets a header
    write_header = not os.path.isfile(CSV_FILE) or os.path.getsize(CSV_FILE) == 0
    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(["Timestamp", "Source", "Job Title", "Company", "Location", "Salary", "Description", "URL", "Posted"])
        for job in jobs:
            writer.writerow([
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                job.get("source", ""),
                job.get("title", ""),
                job.get("company", ""),
                job.get("location", ""),
                job.get("salary", ""),
                job.get("description", "")[:500],
                job.get("url", ""),
                job.get("posted", ""),
            ])


async def solve_turnstile(page_url: str, sitekey: str) -> str | None:
    """
    Submit a Cloudflare Turnstile challenge to 2captcha and return the token.
    Polls until solved (usually 5-20s). Returns None on failure.
    """
    await log(f"[2captcha] Submitting Turnstile for {page_url}")
    submit_url = "https://2captcha.com/in.php"
    params = {
        "key": CAPTCHA_API_KEY,
        "method": "turnstile",
        "sitekey": sitekey,
        "pageurl": page_url,
        "json": 1,
    }

    async with aiohttp.ClientSession() as session:
        # Submit task
        try:
            async with session.get(submit_url, params=params) as resp:
                data = await resp.json(content_type=None)
                if data.get("status") != 1:
                    await log(f"[2captcha] Submit failed: {data}")
                    return None
                task_id = data["request"]
                await log(f"[2captcha] Task ID: {task_id} — waiting for solution...")
        except Exception as e:
            await log(f"[2captcha] Submit error: {e}")
            return None

        # Poll for result
        result_url = "https://2captcha.com/res.php"
        for attempt in range(24):  # up to ~120s
            await asyncio.sleep(5)
            try:
                async with session.get(result_url, params={"key": CAPTCHA_API_KEY, "action": "get", "id": task_id, "json": 1}) as resp:
                    data = await resp.json(content_type=None)
                    if data.get("status") == 1:
                        token = data["request"]
                        await log(f"[2captcha] ✅ Turnstile solved")
                        return token
                    if data.get("request") != "CAPCHA_NOT_READY":
                        await log(f"[2captcha] Unexpected response: {data}")
                        return None
            except Exception as e:
                await log(f"[2captcha] Poll error: {e}")
                return None

        await log("[2captcha] ⏱ Timed out waiting for solution")
        return None


# ================== SCRAPERS ==================

async def scrape_indeed(page, location):
    """
    URL-based pagination using &start= parameter — bypasses the login wall
    that appears when clicking the Next button (which fires tracking scripts).
    Formula: start = (page_number - 1) * 10
    Same proxy IP used across all pages to avoid mid-session IP switching.
    """
    jobs = []
    # NOTE: For sticky sessions on Decodo, append session ID to proxy credentials:
    # e.g. username: spowft4yw8-session-{random_id} to pin the same IP across pages.
    # Without sticky sessions Indeed may flag the IP change between page requests.
    base_url = (
        f"https://www.indeed.com/jobs"
        f"?q={SEARCH_QUERY.replace(' ', '+')}"
        f"&l={location.replace(' ', '+')}"
        f"&sort=date"
    )

    for page_num in range(NUM_PAGES):
        start = page_num * 10
        url = f"{base_url}&start={start}"

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            # Randomised delay — humanises the request pattern
            # Indeed flags mathematical regularity (start=0,10,20 in <2s)
            await asyncio.sleep(random.uniform(5, 12))
        except Exception as e:
            await log(f"[Indeed] Failed page {page_num + 1} for {location}: {e}")
            break

        # Detect login wall — if redirected to signin, stop immediately
        if "indeed.com/account" in page.url or "indeed.com/auth" in page.url:
            await log(f"[Indeed] ⚠ Login wall on page {page_num + 1} — stopping pagination")
            break

        await page.screenshot(path=str(DEBUG_DIR / f"indeed_{location.replace(', ', '_')}_p{page_num}.png"))

        cards = await page.locator('[data-testid="slider_container"]').all()
        if not cards:
            cards = await page.locator('.job_seen_beacon').all()

        await log(f"[Indeed] {location} page {page_num + 1} (start={start}): found {len(cards)} cards")

        if not cards:
            await log(f"[Indeed] No cards found — stopping")
            break

        for card in cards:
            try:
                title = company = loc = salary = href = ""

                for sel in ['[data-testid="jobTitle"] span', '[data-testid="job-title"]', '.jobTitle span']:
                    try:
                        title = await card.locator(sel).first.inner_text(timeout=2000)
                        if title: break
                    except Exception: pass

                for sel in ['[data-testid="company-name"]', '.companyName', '[class*="companyName"]']:
                    try:
                        company = await card.locator(sel).first.inner_text(timeout=2000)
                        if company: break
                    except Exception: pass

                for sel in ['[data-testid="text-location"]', '.companyLocation', '[class*="companyLocation"]']:
                    try:
                        loc = await card.locator(sel).first.inner_text(timeout=2000)
                        if loc: break
                    except Exception: pass

                for sel in ['[data-testid="attribute_snippet_testid"]', '.salary-snippet', '[class*="salary"]']:
                    try:
                        salary = await card.locator(sel).first.inner_text(timeout=1000)
                        if salary: break
                    except Exception: pass

                try:
                    raw_href = await card.locator("a").first.get_attribute("href", timeout=2000)
                    if raw_href:
                        href = "https://www.indeed.com" + raw_href if raw_href.startswith("/") else raw_href
                except Exception: pass

                if not title: continue

                jobs.append({
                    "source": "Indeed",
                    "title": title.strip(),
                    "company": company.strip(),
                    "location": loc.strip(),
                    "salary": salary.strip(),
                    "description": "",
                    "url": href,
                    "posted": datetime.now().strftime("%Y-%m-%d"),
                })

            except Exception as e:
                await log(f"[Indeed] Card parse error: {e}")
                continue

    return jobs


async def scrape_linkedin(page, location):
    """
    LinkedIn blocks unauthenticated access heavily.
    Uses the public jobs listing endpoint which requires no login for basic results.
    Selector fallbacks included for structural changes.
    """
    jobs = []
    url = (
        f"https://www.linkedin.com/jobs/search/"
        f"?keywords={SEARCH_QUERY.replace(' ', '%20')}"
        f"&location={location.replace(' ', '%20')}"
        f"&f_TPR=r86400"  # Past 24 hours filter to get fresher results
    )

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(4, 6))
    except Exception as e:
        await log(f"[LinkedIn] Failed to load page for {location}: {e}")
        return jobs

    await page.screenshot(path=str(DEBUG_DIR / f"linkedin_{location.replace(', ', '_')}.png"))

    # LinkedIn sometimes shows a sign-in wall — detect and warn
    if await page.locator('input[name="session_key"]').count() > 0:
        await log(f"[LinkedIn] ⚠ Login wall detected for {location} — skipping. Consider using authenticated session.")
        return jobs

    # Scroll to lazy-load more cards
    for _ in range(3):
        await page.keyboard.press("End")
        await asyncio.sleep(1.5)

    cards = await page.locator('.job-search-card').all()
    if not cards:
        cards = await page.locator('[data-entity-urn]').all()

    await log(f"[LinkedIn] {location}: found {len(cards)} cards")

    for card in cards[:20]:
        try:
            title = ""
            company = ""
            loc = ""
            href = ""

            for sel in ['.base-search-card__title', 'h3', '[class*="job-title"]']:
                try:
                    title = await card.locator(sel).first.inner_text(timeout=2000)
                    if title:
                        break
                except Exception:
                    pass

            for sel in ['.base-search-card__subtitle', 'h4', '[class*="company"]']:
                try:
                    company = await card.locator(sel).first.inner_text(timeout=2000)
                    if company:
                        break
                except Exception:
                    pass

            for sel in ['.job-search-card__location', '[class*="location"]']:
                try:
                    loc = await card.locator(sel).first.inner_text(timeout=2000)
                    if loc:
                        break
                except Exception:
                    pass

            try:
                href = await card.locator("a").first.get_attribute("href", timeout=2000) or ""
            except Exception:
                pass

            salary = ""
            for sel in ['.job-search-card__salary-info', '[class*="salary"]', '[class*="compensation"]']:
                try:
                    salary = await card.locator(sel).first.inner_text(timeout=1000)
                    if salary:
                        break
                except Exception:
                    pass

            if not title:
                continue

            jobs.append({
                "source": "LinkedIn",
                "title": title.strip(),
                "company": company.strip(),
                "location": loc.strip(),
                "salary": salary.strip(),
                "description": "",
                "url": href,
                "posted": datetime.now().strftime("%Y-%m-%d"),
            })

        except Exception as e:
            await log(f"[LinkedIn] Card parse error: {e}")
            continue

    return jobs


async def scrape_glassdoor(page, location):
    """
    Glassdoor requires login for full results. This scraper handles the
    sign-in gate gracefully and uses updated selectors for the React UI.
    """
    jobs = []
    url = (
        f"https://www.glassdoor.com/Job/jobs.htm"
        f"?sc.keyword={SEARCH_QUERY.replace(' ', '+')}"
        f"&locT=C&locId=1147401"  # Default fallback; location filter is approximate
    )

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        await log(f"[Glassdoor] Failed to load page for {location}: {e}")
        return jobs

    # Wait for Cloudflare to resolve BEFORE checking anything else
    try:
        await page.wait_for_function(
            "() => !document.title.includes('Just a moment') && "
            "!document.title.includes('Verifying') && "
            "!document.title.includes('Performing') && "
            "document.title.length > 0",
            timeout=20000
        )
    except Exception:
        pass  # Fall through to explicit title check below

    # Poll the title for up to 15s — the page may briefly flicker between states
    blocked_signals = ['Just a moment', 'Verifying', 'Performing', 'Humans only', 'Security check']
    current_title = ""
    for _ in range(15):
        current_title = await page.title()
        if not any(s in current_title for s in blocked_signals):
            break
        await asyncio.sleep(1)

    await log(f"[Glassdoor] Page title: '{current_title}'")

    if any(s in current_title for s in blocked_signals):
        await log(f"[Glassdoor] ⚠ Still on challenge page after wait — skipping")
        await page.screenshot(path=str(DEBUG_DIR / f"glassdoor_{location.replace(', ', '_')}_blocked.png"))
        return jobs

    await asyncio.sleep(random.uniform(1, 2))
    await page.screenshot(path=str(DEBUG_DIR / f"glassdoor_{location.replace(', ', '_')}.png"))

    # Use Glassdoor-specific login selectors only — not generic ones like input[name='email']
    # that appear on Cloudflare challenge pages too
    if await page.locator('[data-test="login-form"]').count() > 0 or \
       await page.locator('[class*="LoginForm"]').count() > 0 or \
       await page.locator('form[action*="login"]').count() > 0:
        await log(f"[Glassdoor] ⚠ Login wall detected for {location} — skipping.")
        return jobs

    # Close any modal popups
    for close_sel in ['button[alt="Close"]', '[data-test="modal-close"]', '.modal_closeIcon', 'button.CloseButton']:
        try:
            btn = page.locator(close_sel).first
            if await btn.count() > 0:
                await btn.click()
                await asyncio.sleep(1)
                break
        except Exception:
            pass

    # Updated selectors for Glassdoor's current React structure
    cards = await page.locator('[data-test="jobListing"]').all()
    if not cards:
        cards = await page.locator('.react-job-listing, [class*="jobListing"]').all()

    await log(f"[Glassdoor] {location}: found {len(cards)} cards")

    for card in cards[:15]:
        try:
            title = ""
            company = ""
            loc = ""
            href = ""

            for sel in ['[data-test="job-title"]', '.job-title', '[class*="JobCard_jobTitle"]', 'a[class*="jobTitle"]']:
                try:
                    title = await card.locator(sel).first.inner_text(timeout=2000)
                    if title:
                        break
                except Exception:
                    pass

            for sel in ['[class*="EmployerProfile_employerName"]', '.employer-name', '[data-test="employer-name"]']:
                try:
                    company = await card.locator(sel).first.inner_text(timeout=2000)
                    if company:
                        break
                except Exception:
                    pass

            for sel in ['[data-test="emp-location"]', '.location', '[class*="location"]']:
                try:
                    loc = await card.locator(sel).first.inner_text(timeout=2000)
                    if loc:
                        break
                except Exception:
                    pass

            try:
                raw_href = await card.locator("a").first.get_attribute("href", timeout=2000)
                if raw_href:
                    href = "https://www.glassdoor.com" + raw_href if raw_href.startswith("/") else raw_href
            except Exception:
                pass

            salary = ""
            for sel in ['[data-test="detailSalary"]', '[class*="salaryEstimate"]', '[class*="salary"]', '[class*="Salary"]']:
                try:
                    salary = await card.locator(sel).first.inner_text(timeout=1000)
                    if salary:
                        break
                except Exception:
                    pass

            if not title:
                continue

            jobs.append({
                "source": "Glassdoor",
                "title": title.strip(),
                "company": company.strip(),
                "location": loc.strip() if loc else location,
                "salary": salary.strip(),
                "description": "",
                "url": href,
                "posted": datetime.now().strftime("%Y-%m-%d"),
            })

        except Exception as e:
            await log(f"[Glassdoor] Card parse error: {e}")
            continue

    return jobs


async def scrape_dice(page, location):
    """
    Cookie modal dismissed before scraping.
    Description snippet captured from card.
    Pagination added across NUM_PAGES.
    """
    jobs = []
    url = (
        f"https://www.dice.com/jobs"
        f"?q={SEARCH_QUERY.replace(' ', '%20')}"
        f"&location={location.replace(' ', '%20')}"
        f"&radius=30&radiusUnit=mi&pageSize=20&language=en"
    )

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(4, 6))
    except Exception as e:
        await log(f"[Dice] Failed to load page for {location}: {e}")
        return jobs

    # Dice renders consent UI into #cmpwrapper dynamically after page load
    # Wait for actual content to appear inside it, then JS-click accept
    try:
        await page.wait_for_selector('#cmpwrapper a, #cmpwrapper button', timeout=8000)
        clicked = await page.evaluate(
            "(()=>{"
            "const els=Array.from(document.querySelectorAll('#cmpwrapper a,#cmpwrapper button'));"
            "for(const el of els){"
            "const t=(el.innerText||el.textContent||'').toLowerCase();"
            "if(t.includes('accept all')||(t.includes('accept')&&!t.includes('reject'))){"
            "el.click();return true;}}"
            "return false;})()"
        )
        if clicked:
            await asyncio.sleep(1.5)
            await log(f"[Dice] Dismissed consentmanager modal via JS")
        else:
            for sel in ['a:has-text("Accept all")', 'button:has-text("Accept all")',
                        'a:has-text("Accept All")', 'button:has-text("Accept All")']:
                try:
                    btn = page.locator(sel).first
                    if await btn.count() > 0:
                        await btn.click()
                        await asyncio.sleep(1.5)
                        await log(f"[Dice] Dismissed consentmanager modal via locator")
                        break
                except Exception:
                    pass
    except Exception:
        pass  # Modal may not appear on every visit

    for page_num in range(NUM_PAGES):
        await page.screenshot(path=str(DEBUG_DIR / f"dice_{location.replace(', ', '_')}_p{page_num}.png"))

        # Wait for cards to render — new Dice uses data-testid="job-card"
        try:
            await page.wait_for_selector('[data-testid="job-card"]', timeout=10000)
        except Exception:
            await log(f"[Dice] Timeout waiting for cards in {location} page {page_num + 1}")
            break

        cards = await page.locator('[data-testid="job-card"]').all()
        await log(f"[Dice] {location} page {page_num + 1}: found {len(cards)} cards")

        for card in cards:
            try:
                # Title from aria-label on the card link
                title = ""
                href = ""
                try:
                    link = card.locator('[data-testid="job-search-job-card-link"]').first
                    aria = await link.get_attribute("aria-label", timeout=2000) or ""
                    # aria-label format: "View Details for JOB TITLE (id)"
                    import re as _re
                    m = _re.match(r"View Details for (.+?) \(", aria)
                    title = m.group(1).strip() if m else ""
                    raw_href = await link.get_attribute("href") or ""
                    href = "https://www.dice.com" + raw_href if raw_href.startswith("/") else raw_href
                except Exception:
                    pass

                # Company — p.mb-0 inside the company logo/name section
                company = ""
                try:
                    company = await card.locator('p.mb-0').first.inner_text(timeout=2000)
                except Exception:
                    pass

                # Location — p.text-sm.font-normal.text-zinc-600
                loc = ""
                try:
                    loc = await card.locator('p.text-sm.font-normal.text-zinc-600').first.inner_text(timeout=2000)
                except Exception:
                    pass

                # Salary — p inside aria-labelledby="salary-label"
                salary = ""
                try:
                    salary = await card.locator('[aria-labelledby="salary-label"] p').first.inner_text(timeout=1000)
                except Exception:
                    pass

                if not title:
                    continue

                jobs.append({
                    "source": "Dice",
                    "title": title.strip(),
                    "company": company.strip(),
                    "location": loc.strip() if loc else location,
                    "salary": salary.strip(),
                    "description": "",
                    "url": href,
                    "posted": datetime.now().strftime("%Y-%m-%d"),
                })

            except Exception as e:
                await log(f"[Dice] Card parse error: {e}")
                continue

        # Paginate
        try:
            next_btn = page.locator('button[data-cy="pagination-next"], li.pagination-next a, button:has-text("Next")')
            if await next_btn.count() > 0 and await next_btn.first.is_enabled():
                await next_btn.first.click()
                await asyncio.sleep(random.uniform(2, 4))
            else:
                await log(f"[Dice] No more pages after page {page_num + 1}")
                break
        except Exception as e:
            await log(f"[Dice] Pagination stopped: {e}")
            break

    return jobs


async def scrape_ziprecruiter(page, location):
    """
    Waits for Cloudflare challenge to resolve before scraping.
    Pagination added across NUM_PAGES.
    """
    jobs = []
    url = (
        f"https://www.ziprecruiter.com/jobs-search"
        f"?q={SEARCH_QUERY.replace(' ', '+')}"
        f"&l={location.replace(' ', '+')}"
    )

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        await log(f"[ZipRecruiter] Failed to load page for {location}: {e}")
        return jobs

    # Detect Cloudflare Turnstile and solve via 2captcha if present
    try:
        await page.wait_for_function(
            "() => !document.title.includes('Just a moment') && !document.title.includes('Verifying') && !document.title.includes('Performing')",
            timeout=8000
        )
        await asyncio.sleep(random.uniform(2, 3))
    except Exception:
        # Turnstile uses render=explicit — iframe is injected into DOM via JS after load
        # Must wait for it to appear dynamically before trying to interact with it
        await log(f"[ZipRecruiter] Cloudflare Turnstile detected — attempting shadow DOM click")
        try:
            await asyncio.sleep(3)
            clicked = await page.evaluate("(()=>{function findInShadow(root){for(const f of root.querySelectorAll('iframe')){if(f.title&&f.title.includes('Cloudflare security challenge'))return f;}for(const el of root.querySelectorAll('*')){if(el.shadowRoot){const found=findInShadow(el.shadowRoot);if(found)return found;}}return null;}const iframe=findInShadow(document);if(iframe){const rect=iframe.getBoundingClientRect();document.elementFromPoint(rect.left+30,rect.top+rect.height/2)?.click();try{iframe.contentDocument?.querySelector('input[type=checkbox]')?.click();}catch(e){}return true;}return false;})()")
            if clicked:
                await log(f"[ZipRecruiter] Clicked via shadow DOM JS")
            else:
                # Fallback: frame_locator with title
                cf_frame = page.frame_locator('iframe[title*="Cloudflare security challenge"]')
                await cf_frame.locator('input[type="checkbox"]').click(force=True, timeout=5000)
                await log(f"[ZipRecruiter] Clicked via frame_locator fallback")
            await asyncio.sleep(4)
            await page.wait_for_function(
                "() => !document.title.includes('Just a moment') && "
                "!document.title.includes('Verifying') && "
                "!document.title.includes('Performing')",
                timeout=15000
            )
            await asyncio.sleep(random.uniform(1, 2))
            await log(f"[ZipRecruiter] ✅ Turnstile passed")
        except Exception as e:
            await log(f"[ZipRecruiter] ⚠ Turnstile failed: {e} — skipping")
            return jobs

    for page_num in range(NUM_PAGES):
        await page.screenshot(path=str(DEBUG_DIR / f"zip_{location.replace(', ', '_')}_p{page_num}.png"))

        cards = await page.locator('[data-testid="job-card"], .job_result, article[class*="job"]').all()
        await log(f"[ZipRecruiter] {location} page {page_num + 1}: found {len(cards)} cards")

        for card in cards:
            try:
                title = ""
                company = ""
                loc = ""
                href = ""

                for sel in [
                    '[data-testid="job-title"]',
                    '.job_title',
                    'h2 a',
                    '[class*="jobTitle"]',
                    'a[class*="title"]',
                ]:
                    try:
                        el = card.locator(sel).first
                        title = await el.inner_text(timeout=2000)
                        if title:
                            raw = await el.get_attribute("href") or ""
                            href = raw if raw.startswith("http") else ("https://www.ziprecruiter.com" + raw)
                            break
                    except Exception:
                        pass

                for sel in ['[data-testid="company-name"]', '.company_name', '[class*="company"]']:
                    try:
                        company = await card.locator(sel).first.inner_text(timeout=2000)
                        if company:
                            break
                    except Exception:
                        pass

                for sel in ['[data-testid="location"]', '.location', '[class*="location"]']:
                    try:
                        loc = await card.locator(sel).first.inner_text(timeout=2000)
                        if loc:
                            break
                    except Exception:
                        pass

                salary = ""
                for sel in ['[data-testid="job-card-salary"]', '.compensation', '[class*="salary"]', '[class*="compensation"]']:
                    try:
                        salary = await card.locator(sel).first.inner_text(timeout=1000)
                        if salary:
                            break
                    except Exception:
                        pass

                if not title:
                    continue

                jobs.append({
                    "source": "ZipRecruiter",
                    "title": title.strip(),
                    "company": company.strip(),
                    "location": loc.strip() if loc else location,
                    "salary": salary.strip(),
                    "description": "",
                    "url": href,
                    "posted": datetime.now().strftime("%Y-%m-%d"),
                })

            except Exception as e:
                await log(f"[ZipRecruiter] Card parse error: {e}")
                continue

        # Paginate
        try:
            next_btn = page.locator('a[data-testid="next-page"], a[rel="next"], button:has-text("Next")')
            if await next_btn.count() > 0:
                await next_btn.first.click()
                await page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(random.uniform(2, 4))
            else:
                await log(f"[ZipRecruiter] No more pages after page {page_num + 1}")
                break
        except Exception as e:
            await log(f"[ZipRecruiter] Pagination stopped: {e}")
            break

    return jobs




# ================== ADDITIONAL SCRAPERS ==================

async def scrape_reed(page, location):
    """Reed.co.uk — UK largest independent job board. UK locations only."""
    jobs = []
    if "UK" not in location:
        return jobs  # Reed is UK only

    loc_param = location.replace(", UK", "").replace(" ", "-").lower()
    query = SEARCH_QUERY.replace(" ", "-")
    url = f"https://www.reed.co.uk/jobs/{query}-jobs-in-{loc_param}"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(3, 5))
    except Exception as e:
        await log(f"[Reed] Failed to load for {location}: {e}")
        return jobs

    # Dismiss cookie consent modal
    for sel in ['button:has-text("Accept All")', 'button:has-text("Accept all")',
                'button:has-text("Reject All")', '[id*="accept"]']:
        try:
            btn = page.locator(sel).first
            if await btn.count() > 0:
                await btn.click()
                await asyncio.sleep(1)
                await log(f"[Reed] Dismissed cookie modal")
                break
        except Exception:
            pass

    title_val = await page.title()
    await log(f"[Reed] Page title: '{title_val}'")
    if "blocked" in title_val.lower() or "error" in title_val.lower():
        return jobs

    for page_num in range(NUM_PAGES):
        await page.screenshot(path=str(DEBUG_DIR / f"reed_{location.replace(', ', '_')}_p{page_num}.png"))
        cards = await page.locator('article[data-qa="job-card"]').all()
        if not cards:
            cards = await page.locator('.job-result').all()
        await log(f"[Reed] {location} page {page_num + 1}: found {len(cards)} cards")

        for card in cards:
            try:
                title = company = loc = salary = href = ""
                for sel in ['[data-qa="job-card-title"]', 'h3 a', '.job-result__details h3']:
                    try:
                        el = card.locator(sel).first
                        title = await el.inner_text(timeout=2000)
                        raw = await el.get_attribute("href") or ""
                        href = "https://www.reed.co.uk" + raw if raw.startswith("/") else raw
                        if title: break
                    except Exception: pass

                for sel in ['[data-qa="job-card-recruiter"]', '.employer-name', '[class*="employer"]']:
                    try:
                        company = await card.locator(sel).first.inner_text(timeout=2000)
                        if company: break
                    except Exception: pass

                for sel in ['[data-qa="job-card-location"]', '.location', '[class*="location"]']:
                    try:
                        loc = await card.locator(sel).first.inner_text(timeout=2000)
                        if loc: break
                    except Exception: pass

                for sel in ['[data-qa="job-card-salary"]', '.salary', '[class*="salary"]']:
                    try:
                        salary = await card.locator(sel).first.inner_text(timeout=1000)
                        if salary: break
                    except Exception: pass

                if not title: continue
                jobs.append({"source": "Reed", "title": title.strip(), "company": company.strip(),
                    "location": loc.strip() if loc else location, "salary": salary.strip(),
                    "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
            except Exception as e:
                await log(f"[Reed] Card error: {e}")

        try:
            nxt = page.locator('a[data-qa="pagination-next"], a[rel="next"]')
            if await nxt.count() > 0:
                await nxt.first.click()
                await page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(random.uniform(2, 4))
            else:
                break
        except Exception:
            break
    return jobs


async def scrape_totaljobs(page, location):
    """Totaljobs.com — second largest UK board. UK locations only."""
    jobs = []
    if "UK" not in location:
        return jobs
    query = SEARCH_QUERY.replace(" ", "+")
    loc_param = location.replace(", UK", "").replace(" ", "+")
    url = f"https://www.totaljobs.com/jobs/{SEARCH_QUERY.replace(' ', '-')}/in-{location.replace(', UK', '').replace(' ', '-').lower()}"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(3, 5))
    except Exception as e:
        await log(f"[TotalJobs] Failed for {location}: {e}")
        return jobs

    title_val = await page.title()
    await log(f"[TotalJobs] Page title: '{title_val}'")

    for page_num in range(NUM_PAGES):
        cards = await page.locator('article.job-card, [class*="job-card"]').all()
        await log(f"[TotalJobs] {location} page {page_num + 1}: found {len(cards)} cards")

        for card in cards:
            try:
                title = company = loc = salary = href = ""
                for sel in ['h2 a', '.job-card__title a', '[class*="title"] a']:
                    try:
                        el = card.locator(sel).first
                        title = await el.inner_text(timeout=2000)
                        raw = await el.get_attribute("href") or ""
                        href = "https://www.totaljobs.com" + raw if raw.startswith("/") else raw
                        if title: break
                    except Exception: pass

                for sel in ['[class*="company"]', '[class*="employer"]', '.job-card__company']:
                    try:
                        company = await card.locator(sel).first.inner_text(timeout=2000)
                        if company: break
                    except Exception: pass

                for sel in ['[class*="location"]', '.job-card__location']:
                    try:
                        loc = await card.locator(sel).first.inner_text(timeout=2000)
                        if loc: break
                    except Exception: pass

                for sel in ['[class*="salary"]', '.job-card__salary']:
                    try:
                        salary = await card.locator(sel).first.inner_text(timeout=1000)
                        if salary: break
                    except Exception: pass

                if not title: continue
                jobs.append({"source": "TotalJobs", "title": title.strip(), "company": company.strip(),
                    "location": loc.strip() if loc else location, "salary": salary.strip(),
                    "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
            except Exception as e:
                await log(f"[TotalJobs] Card error: {e}")

        try:
            nxt = page.locator('a[aria-label="Next page"], a[rel="next"]')
            if await nxt.count() > 0:
                await nxt.first.click()
                await page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(random.uniform(2, 4))
            else:
                break
        except Exception:
            break
    return jobs


async def scrape_cvlibrary(page, location):
    """CV-Library — major UK board, strong in IT, engineering, healthcare. UK only."""
    jobs = []
    if "UK" not in location:
        return jobs
    query = SEARCH_QUERY.replace(" ", "+")
    loc_clean = location.replace(", UK", "").replace(" ", "+")
    url = f"https://www.cv-library.co.uk/search-jobs?q={query}&geo={loc_clean}&us=1"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(3, 5))
    except Exception as e:
        await log(f"[CV-Library] Failed for {location}: {e}")
        return jobs

    title_val = await page.title()
    await log(f"[CV-Library] Page title: '{title_val}'")

    for page_num in range(NUM_PAGES):
        cards = await page.locator('.job-result, [class*="job-result"]').all()
        await log(f"[CV-Library] {location} page {page_num + 1}: found {len(cards)} cards")

        for card in cards:
            try:
                title = company = loc = salary = href = ""
                for sel in ['h2 a', '.job-result__title a', 'a[class*="title"]']:
                    try:
                        el = card.locator(sel).first
                        title = await el.inner_text(timeout=2000)
                        raw = await el.get_attribute("href") or ""
                        href = "https://www.cv-library.co.uk" + raw if raw.startswith("/") else raw
                        if title: break
                    except Exception: pass

                for sel in ['[class*="company"]', '[class*="employer"]']:
                    try:
                        company = await card.locator(sel).first.inner_text(timeout=2000)
                        if company: break
                    except Exception: pass

                for sel in ['[class*="location"]']:
                    try:
                        loc = await card.locator(sel).first.inner_text(timeout=2000)
                        if loc: break
                    except Exception: pass

                for sel in ['[class*="salary"]']:
                    try:
                        salary = await card.locator(sel).first.inner_text(timeout=1000)
                        if salary: break
                    except Exception: pass

                if not title: continue
                jobs.append({"source": "CV-Library", "title": title.strip(), "company": company.strip(),
                    "location": loc.strip() if loc else location, "salary": salary.strip(),
                    "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
            except Exception as e:
                await log(f"[CV-Library] Card error: {e}")

        try:
            nxt = page.locator('a[rel="next"], .pagination__next a')
            if await nxt.count() > 0:
                await nxt.first.click()
                await page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(random.uniform(2, 4))
            else:
                break
        except Exception:
            break
    return jobs


async def scrape_nhs_jobs(page, location):
    """NHS Jobs — every NHS England vacancy. No bot protection, clean structure, goldmine."""
    jobs = []
    query = SEARCH_QUERY.replace(" ", "%20")
    loc_clean = location.replace(", UK", "").replace(" ", "%20")
    url = f"https://www.jobs.nhs.uk/candidate/search/results?keyword={query}&location={loc_clean}&distance=15&language=en"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(2, 4))
    except Exception as e:
        await log(f"[NHS Jobs] Failed for {location}: {e}")
        return jobs

    title_val = await page.title()
    await log(f"[NHS Jobs] Page title: '{title_val}'")

    for page_num in range(NUM_PAGES):
        # NHS Jobs uses structured data — try JSON-LD first
        try:
            ld_jobs = await page.evaluate("""
                () => {
                    const scripts = Array.from(document.querySelectorAll('script[type="application/ld+json"]'));
                    for (const s of scripts) {
                        try {
                            const data = JSON.parse(s.textContent);
                            if (Array.isArray(data)) return data;
                            if (data['@type'] === 'JobPosting') return [data];
                            if (data['@graph']) return data['@graph'].filter(x => x['@type'] === 'JobPosting');
                        } catch(e) {}
                    }
                    return [];
                }
            """)
            if ld_jobs:
                for job in ld_jobs:
                    jobs.append({
                        "source": "NHS Jobs",
                        "title": job.get("title", ""),
                        "company": job.get("hiringOrganization", {}).get("name", "NHS"),
                        "location": job.get("jobLocation", {}).get("address", {}).get("addressLocality", location),
                        "salary": job.get("baseSalary", {}).get("value", {}).get("value", "") if isinstance(job.get("baseSalary"), dict) else "",
                        "description": str(job.get("description", ""))[:500],
                        "url": job.get("url", ""),
                        "posted": job.get("datePosted", datetime.now().strftime("%Y-%m-%d")),
                    })
                await log(f"[NHS Jobs] {location} page {page_num + 1}: {len(ld_jobs)} jobs via JSON-LD")
        except Exception:
            pass

        # Fallback to HTML cards
        if not jobs:
            cards = await page.locator('[class*="job-listing"], li[class*="vacancy"]').all()
            await log(f"[NHS Jobs] {location} page {page_num + 1}: found {len(cards)} HTML cards")
            for card in cards:
                try:
                    title = company = loc = salary = href = ""
                    for sel in ['h2 a', 'h3 a', '[class*="title"] a']:
                        try:
                            el = card.locator(sel).first
                            title = await el.inner_text(timeout=2000)
                            raw = await el.get_attribute("href") or ""
                            href = "https://www.jobs.nhs.uk" + raw if raw.startswith("/") else raw
                            if title: break
                        except Exception: pass

                    for sel in ['[class*="employer"]', '[class*="trust"]', '[class*="organisation"]']:
                        try:
                            company = await card.locator(sel).first.inner_text(timeout=2000)
                            if company: break
                        except Exception: pass

                    for sel in ['[class*="location"]', '[class*="address"]']:
                        try:
                            loc = await card.locator(sel).first.inner_text(timeout=2000)
                            if loc: break
                        except Exception: pass

                    for sel in ['[class*="salary"]', '[class*="pay"]']:
                        try:
                            salary = await card.locator(sel).first.inner_text(timeout=1000)
                            if salary: break
                        except Exception: pass

                    if not title: continue
                    jobs.append({"source": "NHS Jobs", "title": title.strip(), "company": company.strip() or "NHS",
                        "location": loc.strip() if loc else location, "salary": salary.strip(),
                        "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
                except Exception as e:
                    await log(f"[NHS Jobs] Card error: {e}")

        try:
            nxt = page.locator('a[rel="next"], [aria-label="Next page"]')
            if await nxt.count() > 0:
                await nxt.first.click()
                await page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(random.uniform(2, 3))
            else:
                break
        except Exception:
            break
    return jobs


async def scrape_wellfound(page, location):
    """Wellfound (AngelList) — best salary data of any tech board, startup roles US/global."""
    jobs = []
    loc_map = {
        "New York, NY": "new-york",
        "London, UK": "london",
        "Toronto, Canada": "toronto",
        "Berlin, Germany": "berlin",
        "Sydney, Australia": "sydney",
        "Singapore": "singapore",
        "Amsterdam, Netherlands": "amsterdam",
    }
    loc_slug = loc_map.get(location, location.split(",")[0].lower().replace(" ", "-"))
    role_slug = SEARCH_QUERY.replace(" ", "-").lower()
    url = f"https://wellfound.com/role/l/{role_slug}/{loc_slug}"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(4, 6))
    except Exception as e:
        await log(f"[Wellfound] Failed for {location}: {e}")
        return jobs

    title_val = await page.title()
    await log(f"[Wellfound] Page title: '{title_val}'")
    if "sign" in title_val.lower() or "login" in title_val.lower():
        await log(f"[Wellfound] ⚠ Login wall for {location}")
        return jobs

    # Scroll to load more
    for _ in range(3):
        await page.keyboard.press("End")
        await asyncio.sleep(1.5)

    cards = await page.locator('[class*="JobListing"], [data-test="job-listing"]').all()
    await log(f"[Wellfound] {location}: found {len(cards)} cards")

    for card in cards[:30]:
        try:
            title = company = loc = salary = href = ""
            for sel in ['[class*="role"] a', 'h2 a', 'a[class*="title"]']:
                try:
                    el = card.locator(sel).first
                    title = await el.inner_text(timeout=2000)
                    raw = await el.get_attribute("href") or ""
                    href = "https://wellfound.com" + raw if raw.startswith("/") else raw
                    if title: break
                except Exception: pass

            for sel in ['[class*="company"] a', '[class*="startup"]']:
                try:
                    company = await card.locator(sel).first.inner_text(timeout=2000)
                    if company: break
                except Exception: pass

            for sel in ['[class*="location"]']:
                try:
                    loc = await card.locator(sel).first.inner_text(timeout=2000)
                    if loc: break
                except Exception: pass

            for sel in ['[class*="salary"]', '[class*="compensation"]']:
                try:
                    salary = await card.locator(sel).first.inner_text(timeout=1000)
                    if salary: break
                except Exception: pass

            if not title: continue
            jobs.append({"source": "Wellfound", "title": title.strip(), "company": company.strip(),
                "location": loc.strip() if loc else location, "salary": salary.strip(),
                "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
        except Exception as e:
            await log(f"[Wellfound] Card error: {e}")
    return jobs


async def scrape_efinancialcareers(page, location):
    """eFinancialCareers — finance roles UK/US. Excellent salary data."""
    jobs = []
    loc_map = {
        "New York, NY": "new-york",
        "London, UK": "london",
        "Toronto, Canada": "toronto",
        "Singapore": "singapore",
        "Amsterdam, Netherlands": "amsterdam",
    }
    loc_slug = loc_map.get(location, "")
    if not loc_slug:
        return jobs  # eFC only covers major financial centres

    query = SEARCH_QUERY.replace(" ", "%20")
    url = f"https://www.efinancialcareers.co.uk/search?title={query}&location={loc_slug}&radius=20"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(3, 5))
    except Exception as e:
        await log(f"[eFinancialCareers] Failed for {location}: {e}")
        return jobs

    title_val = await page.title()
    await log(f"[eFinancialCareers] Page title: '{title_val}'")

    cards = await page.locator('[class*="job-item"], article[class*="job"]').all()
    await log(f"[eFinancialCareers] {location}: found {len(cards)} cards")

    for card in cards[:20]:
        try:
            title = company = loc = salary = href = ""
            for sel in ['h2 a', 'h3 a', '[class*="title"] a']:
                try:
                    el = card.locator(sel).first
                    title = await el.inner_text(timeout=2000)
                    raw = await el.get_attribute("href") or ""
                    href = "https://www.efinancialcareers.co.uk" + raw if raw.startswith("/") else raw
                    if title: break
                except Exception: pass

            for sel in ['[class*="company"]', '[class*="employer"]']:
                try:
                    company = await card.locator(sel).first.inner_text(timeout=2000)
                    if company: break
                except Exception: pass

            for sel in ['[class*="location"]']:
                try:
                    loc = await card.locator(sel).first.inner_text(timeout=2000)
                    if loc: break
                except Exception: pass

            for sel in ['[class*="salary"]']:
                try:
                    salary = await card.locator(sel).first.inner_text(timeout=1000)
                    if salary: break
                except Exception: pass

            if not title: continue
            jobs.append({"source": "eFinancialCareers", "title": title.strip(), "company": company.strip(),
                "location": loc.strip() if loc else location, "salary": salary.strip(),
                "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
        except Exception as e:
            await log(f"[eFinancialCareers] Card error: {e}")
    return jobs


async def scrape_cwjobs(page, location):
    """CWJobs — UK tech specialist, strong contractor/permanent mix."""
    jobs = []
    if "UK" not in location:
        return jobs  # UK only
    query = SEARCH_QUERY.replace(" ", "+")
    loc_clean = location.replace(", UK", "").replace(" ", "+")
    url = f"https://www.cwjobs.co.uk/jobs/{SEARCH_QUERY.replace(' ', '-')}/in-{location.replace(', UK', '').replace(' ', '-').lower()}"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(3, 5))
    except Exception as e:
        await log(f"[CWJobs] Failed for {location}: {e}")
        return jobs

    title_val = await page.title()
    await log(f"[CWJobs] Page title: '{title_val}'")

    for page_num in range(NUM_PAGES):
        cards = await page.locator('article[class*="job"], [class*="job-result"]').all()
        await log(f"[CWJobs] {location} page {page_num + 1}: found {len(cards)} cards")

        for card in cards:
            try:
                title = company = loc = salary = href = ""
                for sel in ['h2 a', '[class*="title"] a']:
                    try:
                        el = card.locator(sel).first
                        title = await el.inner_text(timeout=2000)
                        raw = await el.get_attribute("href") or ""
                        href = "https://www.cwjobs.co.uk" + raw if raw.startswith("/") else raw
                        if title: break
                    except Exception: pass

                for sel in ['[class*="company"]', '[class*="employer"]']:
                    try:
                        company = await card.locator(sel).first.inner_text(timeout=2000)
                        if company: break
                    except Exception: pass

                for sel in ['[class*="location"]']:
                    try:
                        loc = await card.locator(sel).first.inner_text(timeout=2000)
                        if loc: break
                    except Exception: pass

                for sel in ['[class*="salary"]']:
                    try:
                        salary = await card.locator(sel).first.inner_text(timeout=1000)
                        if salary: break
                    except Exception: pass

                if not title: continue
                jobs.append({"source": "CWJobs", "title": title.strip(), "company": company.strip(),
                    "location": loc.strip() if loc else location, "salary": salary.strip(),
                    "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
            except Exception as e:
                await log(f"[CWJobs] Card error: {e}")

        try:
            nxt = page.locator('a[rel="next"]')
            if await nxt.count() > 0:
                await nxt.first.click()
                await page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(random.uniform(2, 4))
            else:
                break
        except Exception:
            break
    return jobs


async def scrape_linkedin_guest(page, location):
    """
    LinkedIn public guest endpoint — no login required, Google-indexable.
    Replaces the authenticated LinkedIn scraper for job listings.
    """
    jobs = []
    query = SEARCH_QUERY.replace(" ", "%20")
    loc = location.replace(" ", "%20")
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={query}&location={loc}&start=0"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(3, 5))
    except Exception as e:
        await log(f"[LinkedIn Guest] Failed for {location}: {e}")
        return jobs

    title_val = await page.title()
    await log(f"[LinkedIn Guest] Page title: '{title_val}'")
    if "authwall" in page.url or "login" in page.url:
        await log(f"[LinkedIn Guest] ⚠ Redirected to login for {location}")
        return jobs

    for start in range(0, NUM_PAGES * 25, 25):
        if start > 0:
            next_url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={query}&location={loc}&start={start}"
            try:
                await page.goto(next_url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(random.uniform(2, 4))
            except Exception:
                break

        cards = await page.locator('li[class*="jobs-search__results-list"], li').all()
        await log(f"[LinkedIn Guest] {location} start={start}: found {len(cards)} cards")
        if not cards:
            break

        for card in cards:
            try:
                title = company = loc_text = href = ""
                for sel in ['.base-search-card__title', 'h3', 'a[class*="job-title"]']:
                    try:
                        title = await card.locator(sel).first.inner_text(timeout=2000)
                        if title: break
                    except Exception: pass

                for sel in ['.base-search-card__subtitle', 'h4', '[class*="company"]']:
                    try:
                        company = await card.locator(sel).first.inner_text(timeout=2000)
                        if company: break
                    except Exception: pass

                for sel in ['.job-search-card__location', '[class*="location"]']:
                    try:
                        loc_text = await card.locator(sel).first.inner_text(timeout=2000)
                        if loc_text: break
                    except Exception: pass

                try:
                    href = await card.locator("a").first.get_attribute("href", timeout=2000) or ""
                except Exception: pass

                if not title: continue
                jobs.append({"source": "LinkedIn", "title": title.strip(), "company": company.strip(),
                    "location": loc_text.strip() if loc_text else location, "salary": "",
                    "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
            except Exception as e:
                await log(f"[LinkedIn Guest] Card error: {e}")
    return jobs


async def scrape_adzuna(page, location):
    """
    Adzuna — UK/US aggregator pulling from thousands of sources.
    Has a public API (free tier) but HTML scraping also works well.
    """
    jobs = []
    country = "gb" if "UK" in location else "us"
    query = SEARCH_QUERY.replace(" ", "+")
    loc_clean = location.replace(", UK", "").replace(", NY", "").replace(" ", "+")
    url = f"https://www.adzuna.co.uk/search?q={query}&loc={loc_clean}" if country == "gb" else           f"https://www.adzuna.com/search?q={query}&loc={loc_clean}"

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(3, 5))
    except Exception as e:
        await log(f"[Adzuna] Failed for {location}: {e}")
        return jobs

    title_val = await page.title()
    await log(f"[Adzuna] Page title: '{title_val}'")

    # Try JSON-LD structured data first
    try:
        ld_jobs = await page.evaluate("""
            () => {
                const scripts = Array.from(document.querySelectorAll('script[type="application/ld+json"]'));
                const results = [];
                for (const s of scripts) {
                    try {
                        const data = JSON.parse(s.textContent);
                        const items = Array.isArray(data) ? data : (data['@graph'] || [data]);
                        for (const item of items) {
                            if (item['@type'] === 'JobPosting') results.push(item);
                        }
                    } catch(e) {}
                }
                return results;
            }
        """)
        if ld_jobs:
            await log(f"[Adzuna] {location}: {len(ld_jobs)} jobs via JSON-LD")
            for job in ld_jobs:
                jobs.append({
                    "source": "Adzuna",
                    "title": job.get("title", ""),
                    "company": job.get("hiringOrganization", {}).get("name", ""),
                    "location": job.get("jobLocation", {}).get("address", {}).get("addressLocality", location),
                    "salary": "",
                    "description": str(job.get("description", ""))[:500],
                    "url": job.get("url", ""),
                    "posted": job.get("datePosted", datetime.now().strftime("%Y-%m-%d")),
                })
            return jobs
    except Exception:
        pass

    # Fallback HTML scraping
    for page_num in range(NUM_PAGES):
        cards = await page.locator('article[class*="job"], [data-aid="job-result"]').all()
        await log(f"[Adzuna] {location} page {page_num + 1}: found {len(cards)} HTML cards")

        for card in cards:
            try:
                title = company = loc = salary = href = ""
                for sel in ['h2 a', '[class*="title"] a']:
                    try:
                        el = card.locator(sel).first
                        title = await el.inner_text(timeout=2000)
                        raw = await el.get_attribute("href") or ""
                        href = raw if raw.startswith("http") else (f"https://www.adzuna.co.uk{raw}" if country == "gb" else f"https://www.adzuna.com{raw}")
                        if title: break
                    except Exception: pass

                for sel in ['[class*="company"]', '[class*="employer"]']:
                    try:
                        company = await card.locator(sel).first.inner_text(timeout=2000)
                        if company: break
                    except Exception: pass

                for sel in ['[class*="location"]']:
                    try:
                        loc = await card.locator(sel).first.inner_text(timeout=2000)
                        if loc: break
                    except Exception: pass

                for sel in ['[class*="salary"]']:
                    try:
                        salary = await card.locator(sel).first.inner_text(timeout=1000)
                        if salary: break
                    except Exception: pass

                if not title: continue
                jobs.append({"source": "Adzuna", "title": title.strip(), "company": company.strip(),
                    "location": loc.strip() if loc else location, "salary": salary.strip(),
                    "description": "", "url": href, "posted": datetime.now().strftime("%Y-%m-%d")})
            except Exception as e:
                await log(f"[Adzuna] Card error: {e}")

        try:
            nxt = page.locator('a[rel="next"]')
            if await nxt.count() > 0:
                await nxt.first.click()
                await page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(random.uniform(2, 4))
            else:
                break
        except Exception:
            break
    return jobs


# ================== MAIN ==================

async def make_page(p, use_stealth=True):
    """
    Spin up a fresh browser context with a random proxy + user agent.
    Each call gets its own isolated temp profile and proxy.
    Glassdoor skips stealth since patched fingerprints can trigger
    more aggressive Cloudflare checks on that site specifically.
    """
    proxy = random.choice(PROXIES)
    user_agent = random.choice(USER_AGENTS)
    tmp_dir = tempfile.mkdtemp()

    context = await p.chromium.launch_persistent_context(
        user_data_dir=tmp_dir,
        headless=False,
        viewport={"width": 1600, "height": 1000},
        proxy=proxy,
        user_agent=user_agent,
        args=["--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )
    page = context.pages[0] if context.pages else await context.new_page()

    if use_stealth:
        await Stealth().apply_stealth_async(page)

    return context, page, tmp_dir


async def main():
    print("🚀 FULL JOB DATA COLLECTOR Started\n")
    all_jobs = []

    async with async_playwright() as p:
        for location in LOCATIONS:
            await log(f"📍 Scraping location: {location}")
            location_jobs = []

            import shutil as _shutil

            async def run_scraper(scraper_fn, loc, use_stealth=True, label=None):
                """Helper to run a scraper in its own fresh context."""
                lbl = label or scraper_fn.__name__.replace("scrape_", "").title()
                ctx, pg, tmp = await make_page(p, use_stealth=use_stealth)
                try:
                    result = await scraper_fn(pg, loc)
                    await log(f"  ✔ {lbl}: {len(result)} jobs")
                    if not result:
                        await dump_debug(pg, f"{lbl.lower().replace(' ', '_')}_{loc}")
                    return result
                except Exception as e:
                    await log(f"  ✖ {lbl} error: {e}")
                    return []
                finally:
                    await ctx.close()
                    _shutil.rmtree(tmp, ignore_errors=True)

            # ---- Run all scrapers ----
            scrapers = [
                (scrape_indeed,             True,  "Indeed"),
                (scrape_linkedin_guest,     True,  "LinkedIn"),
                (scrape_glassdoor,          False, "Glassdoor"),
                (scrape_dice,               True,  "Dice"),
                (scrape_ziprecruiter,       True,  "ZipRecruiter"),
                (scrape_reed,               True,  "Reed"),
                (scrape_totaljobs,          True,  "TotalJobs"),
                (scrape_cvlibrary,          True,  "CV-Library"),
                (scrape_cwjobs,             True,  "CWJobs"),
                (scrape_nhs_jobs,           True,  "NHS Jobs"),
                (scrape_wellfound,          True,  "Wellfound"),
                (scrape_efinancialcareers,  True,  "eFinancialCareers"),
                (scrape_adzuna,             True,  "Adzuna"),
            ]

            for scraper_fn, use_stealth, label in scrapers:
                jobs = await run_scraper(scraper_fn, location, use_stealth=use_stealth, label=label)
                location_jobs.extend(jobs)
                await asyncio.sleep(random.uniform(3, 6))

            all_jobs.extend(location_jobs)
            await log(f"  📦 {location} total: {len(location_jobs)} jobs")
            if location_jobs:
                save_jobs(location_jobs)
                await log(f"  💾 Saved {len(location_jobs)} jobs to {CSV_FILE}\n")

            # Delay between locations
            delay = random.uniform(25, 45)
            await log(f"  💤 Waiting {delay:.0f}s before next location...")
            await asyncio.sleep(delay)

    if all_jobs:
        await log(f"✅ DONE — {len(all_jobs)} total jobs saved to {CSV_FILE}")
    else:
        await log("⚠ No jobs collected. Check debug screenshots in ./debug_jobs/")


if __name__ == "__main__":
    asyncio.run(main())