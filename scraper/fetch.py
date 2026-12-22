"""HTTP fetching (polite: robots.txt, per-host delay, timeouts) and HTML cleaning."""
from __future__ import annotations

import logging
import re
import time
import urllib.robotparser
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .models import Page

log = logging.getLogger("scraper.fetch")

EMAIL_RX = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}\b")
BADGE_RX = re.compile(r"soc|iso|gdpr|hipaa|aicpa|pci", re.I)
JUNK_EMAIL_RX = re.compile(
    r"\.(png|jpe?g|gif|svg|webp|css|js)$|@(example|sentry|wixpress|domain|email)\.|^(your|name|first|john|jane)[._@]",
    re.I,
)


class FetchError(Exception):
    pass


class Fetcher:
    def __init__(self, user_agent: str, timeout: float = 15, delay: float = 1.0):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept-Language": "en"})
        self.user_agent = user_agent
        self.timeout = timeout
        self.delay = delay
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._last_hit: dict[str, float] = {}

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        rp = self._robots.get(origin)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self.session.get(origin + "/robots.txt", timeout=self.timeout)
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except requests.RequestException:
                rp.parse([])
            self._robots[origin] = rp
        return rp.can_fetch(self.user_agent, url)

    def _throttle(self, host: str) -> None:
        wait = self._last_hit.get(host, 0) + self.delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_hit[host] = time.monotonic()

    def get(self, url: str, check_robots: bool = True,
            accept: str = "text/html,application/xhtml+xml") -> requests.Response:
        if check_robots and not self.allowed(url):
            raise FetchError(f"blocked by robots.txt: {url}")
        self._throttle(urlparse(url).netloc)
        try:
            r = self.session.get(url, timeout=self.timeout, allow_redirects=True, headers={"Accept": accept})
        except requests.RequestException as e:
            raise FetchError(f"{url}: {e.__class__.__name__}") from e
        if r.status_code >= 400:
            raise FetchError(f"{url}: HTTP {r.status_code}")
        return r


def extract_emails(text: str, links: list) -> list[str]:
    found = []
    for href, _ in links:
        if href.lower().startswith("mailto:"):
            found.append(unquote(href[7:].split("?")[0]))
    found += EMAIL_RX.findall(text)
    out = []
    for e in found:
        e = e.strip().strip(".").lower()
        if e and "@" in e and not JUNK_EMAIL_RX.search(e) and e not in out:
            out.append(e)
    return out


def parse_html(html: str, url: str, kind: str) -> Page:
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            links.append((href, ""))
            continue
        href = urljoin(url, href).split("#")[0]
        if href.startswith("http"):
            links.append((href, a.get_text(" ", strip=True)[:80]))
    for tag in soup.find_all(["iframe", "script"], src=True):   # embedded job boards
        links.append((urljoin(url, tag["src"]), ""))
    badges = [img["alt"] for img in soup.find_all("img", alt=True) if BADGE_RX.search(img["alt"])]
    for tag in soup(["script", "style", "noscript", "svg", "template", "iframe"]):
        tag.decompose()
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    if badges:
        text += " [badges: " + "; ".join(badges) + "]"
    if urlparse(url).netloc.startswith("trust.") and len(text) < 400:        # filled in by the browser: at least say who runs it
        vendor = next((v for v in ("Vanta", "Drata", "SafeBase", "Secureframe") if v.lower() in html.lower()), "")
        text += f" [trust center run by {vendor}]" if vendor else ""
    return Page(url=url, kind=kind, title=title, text=text, links=links, emails=extract_emails(text, links))
