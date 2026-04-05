from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path


# ── Persistent logger ────────────────────────────────────────────────────────

class PwLogger:
    """Writes timestamped lines to stdout AND a persistent log file."""

    def __init__(self, log_path: Path) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._f = log_path.open("a", encoding="utf-8", buffering=1)
        self.log_path = log_path

    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        line = f"[{ts}] {msg}"
        print(line, flush=True)
        self._f.write(line + "\n")

    def close(self) -> None:
        self._f.close()

    def save_html(self, html: str, label: str) -> Path:
        """Save an HTML snapshot next to the log file."""
        snap = self.log_path.parent / f"{self.log_path.stem}_{label}.html"
        snap.write_text(html, encoding="utf-8")
        self.log(f"HTML snapshot saved → {snap}")
        return snap


# ── URL helpers ───────────────────────────────────────────────────────────────

def extract_urls_from_html(html: str, limit: int) -> list[str]:
    patterns = [
        r"https://www\.tiktok\.com/@[^/\"']+/video/\d+",
        r"/@[^/\"']+/video/\d+",
    ]
    urls: list[str] = []
    for pattern in patterns:
        for match in re.findall(pattern, html):
            url = match if match.startswith("https://") else f"https://www.tiktok.com{match}"
            if url not in urls:
                urls.append(url)
            if len(urls) >= limit:
                return urls
    return urls


# ── Core scraper ──────────────────────────────────────────────────────────────

def scrape_with_playwright(
    page_url: str,
    limit: int,
    max_scroll_rounds: int,
    sleep_ms: int,
    stale_rounds: int = 5,
    user_data_dir: str = "",
    log_path: Path | None = None,
) -> tuple[list[str], dict]:
    from playwright.sync_api import sync_playwright  # type: ignore

    if log_path is None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_path = Path("artifacts") / "playwright_logs" / f"{ts}_scrape.log"

    L = PwLogger(log_path)
    L.log(f"START page_url={page_url} limit={limit} max_scroll_rounds={max_scroll_rounds} "
          f"sleep_ms={sleep_ms} user_data_dir={user_data_dir or '(none)'}")

    seen: set[str] = set()
    urls: list[str] = []
    debug: dict = {
        "status": "started",
        "page_url": page_url,
        "log_file": str(log_path),
        "scroll_rounds_requested": max_scroll_rounds,
        "scroll_rounds_executed": 0,
        "last_html_chars": 0,
        "last_anchor_count": 0,
        "candidate_total": 0,
        "selected_url_count": 0,
        "sample_candidates": [],
        "errors": [],
        "videos_tab_clicked": False,
        "api_video_url_count": 0,
    }

    with sync_playwright() as p:
        # ── Browser / context setup ──────────────────────────────────────────
        if user_data_dir:
            _pw_kwargs: dict = dict(
                user_data_dir=user_data_dir,
                headless=True,
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0 Safari/537.36"
                ),
                viewport={"width": 1440, "height": 1600},
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                context = p.chromium.launch_persistent_context(channel="chrome", **_pw_kwargs)
                L.log("browser=chrome (persistent session)")
            except Exception as e:
                L.log(f"chrome not found ({e}), falling back to chromium")
                context = p.chromium.launch_persistent_context(**_pw_kwargs)
                L.log("browser=chromium (persistent session)")
            browser = None
        else:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0 Safari/537.36"
                ),
                viewport={"width": 1440, "height": 1600},
            )
            L.log("browser=chromium (no session)")

        # ── Network response logging + Top-tab URL capture ───────────────────
        _api_responses: list[dict] = []
        _api_video_urls: list[str] = []  # URLs extracted from Top-tab API responses

        def _extract_urls_from_search_json(data: dict) -> list[str]:
            """Pull video URLs out of TikTok's search API JSON payload."""
            found: list[str] = []
            items = data.get("data") or data.get("item_list") or []
            if isinstance(items, dict):
                items = list(items.values())
            for item in items:
                # General search response: each item has a type and an "item" sub-dict
                if isinstance(item, dict):
                    video_item = item.get("item") or item
                    vid_id = (
                        video_item.get("id")
                        or video_item.get("aweme_id")
                        or (video_item.get("video") or {}).get("id")
                    )
                    author = (
                        (video_item.get("author") or {}).get("uniqueId")
                        or (video_item.get("author") or {}).get("unique_id")
                    )
                    if vid_id and author:
                        found.append(f"https://www.tiktok.com/@{author}/video/{vid_id}")
            return found

        def _on_response(response) -> None:  # type: ignore[no-untyped-def]
            url = response.url
            status = response.status
            # Log TikTok API calls and anything that looks like search data
            if any(x in url for x in ("tiktok.com/api/", "tiktok.com/node/", "/search", "/video")):
                entry = {"status": status, "url": url}
                _api_responses.append(entry)
                L.log(f"RESPONSE status={status} url={url[:120]}")
            # Capture Top-tab video URLs from search API JSON
            if status == 200 and "api/search/" in url:
                try:
                    data = response.json()
                    new_urls = _extract_urls_from_search_json(data)
                    if new_urls:
                        _api_video_urls.extend(new_urls)
                        L.log(f"API_CAPTURE {len(new_urls)} urls from {url[:80]}")
                except Exception as e:
                    L.log(f"API_CAPTURE_ERR url={url[:80]} err={e}")

        def _on_request(request) -> None:  # type: ignore[no-untyped-def]
            url = request.url
            if any(x in url for x in ("tiktok.com/api/", "/search", "tiktok.com/node/")):
                L.log(f"REQUEST  method={request.method} url={url[:120]}")

        def _on_console(msg) -> None:  # type: ignore[no-untyped-def]
            if msg.type in ("error", "warning"):
                L.log(f"CONSOLE  type={msg.type} text={msg.text[:200]}")

        def _on_page_error(err) -> None:  # type: ignore[no-untyped-def]
            L.log(f"PAGE_ERR {err}")

        page = context.new_page()
        page.on("response", _on_response)
        page.on("request", _on_request)
        page.on("console", _on_console)
        page.on("pageerror", _on_page_error)
        page.add_init_script("delete Object.getPrototypeOf(navigator).webdriver")

        # ── Initial navigation ───────────────────────────────────────────────
        L.log(f"GOTO {page_url}")
        response = page.goto(page_url, wait_until="networkidle", timeout=90_000)
        debug["http_status"] = response.status if response is not None else None
        debug["final_page_url"] = page.url
        debug["page_title"] = page.title()
        L.log(f"GOTO_DONE status={debug['http_status']} final_url={debug['final_page_url']} "
              f"title={debug['page_title']!r}")

        def _dom_snapshot(label: str) -> dict:
            """Capture and log current DOM state."""
            _html = page.content()
            _hrefs = page.eval_on_selector_all("a", "els => els.map(e => e.href).filter(Boolean)")
            _video_hrefs = [h for h in _hrefs if "/video/" in h and "tiktok.com/@" in h]
            _e2e_attrs = page.eval_on_selector_all(
                "[data-e2e]",
                "els => [...new Set(els.map(e => e.getAttribute('data-e2e')))]"
            )
            _scripts_with_video = page.eval_on_selector_all(
                "script",
                "els => els.map(e => e.textContent).filter(t => t && t.includes('/video/'))",
            )
            _json_urls: list[str] = []
            for _s in _scripts_with_video[:5]:
                _json_urls += re.findall(r'https://www\.tiktok\.com/@[^/"\' ]+/video/\d+', _s)
            _json_urls = list(dict.fromkeys(_json_urls))

            snap = {
                "label": label,
                "html_chars": len(_html),
                "anchor_count": len(_hrefs),
                "video_anchor_count": len(_video_hrefs),
                "video_anchor_sample": _video_hrefs[:10],
                "all_anchor_sample": _hrefs[:20],
                "data_e2e_attrs": _e2e_attrs,
                "scripts_with_video": len(_scripts_with_video),
                "json_video_urls": _json_urls[:20],
                "current_url": page.url,
                "page_title": page.title(),
            }
            L.log(
                f"DOM[{label}] url={page.url[:80]} html={len(_html)} "
                f"anchors={len(_hrefs)} video_anchors={len(_video_hrefs)} "
                f"json_urls={len(_json_urls)} e2e_attrs={_e2e_attrs[:10]}"
            )
            L.log(f"DOM[{label}] anchor_sample={_hrefs[:8]}")
            if _json_urls:
                L.log(f"DOM[{label}] json_video_sample={_json_urls[:5]}")
            L.save_html(_html, label)
            return snap

        debug["dom_after_goto"] = _dom_snapshot("after_goto")

        # ── Wait for tab bar ─────────────────────────────────────────────────
        L.log("WAIT tab bar selectors")
        _tab_bar_selectors = [
            "[data-e2e='search-top-tab']",
            "[data-e2e='search-tab-videos']",
            "div[class*='TabBar']",
            "a[href*='/search/video']",
            "a[href*='?q='][href*='type=']",
        ]
        _tab_bar_found = False
        for _sel in _tab_bar_selectors:
            try:
                page.wait_for_selector(_sel, timeout=6_000)
                L.log(f"TAB_BAR found selector={_sel}")
                _tab_bar_found = True
                break
            except Exception:
                L.log(f"TAB_BAR not found selector={_sel}")

        if not _tab_bar_found:
            L.log("TAB_BAR not found via any selector — waiting 4s")
            page.wait_for_timeout(4_000)

        debug["dom_after_tab_bar_wait"] = _dom_snapshot("after_tab_bar_wait")

        # ── Click Videos tab ─────────────────────────────────────────────────
        L.log("CLICK attempting Videos tab")
        _videos_tab_clicked = False

        def _try_click(sel: str, method: str) -> bool:
            nonlocal _videos_tab_clicked
            try:
                if method == "locator":
                    el = page.locator(sel).first
                    count = el.count()
                    L.log(f"CLICK_TRY method=locator sel={sel!r} count={count}")
                    if count > 0:
                        # Log element details before clicking
                        try:
                            outer = page.eval_on_selector(sel, "e => e.outerHTML")
                            L.log(f"CLICK_EL outerHTML={outer[:300]}")
                        except Exception:
                            pass
                        el.click(timeout=5_000)
                        L.log(f"CLICK_OK method=locator sel={sel!r}")
                        _videos_tab_clicked = True
                        return True
                elif method == "role":
                    el = page.get_by_role("tab", name=sel)
                    count = el.count()
                    L.log(f"CLICK_TRY method=role name={sel!r} count={count}")
                    if count > 0:
                        el.first.click(timeout=5_000)
                        L.log(f"CLICK_OK method=role name={sel!r}")
                        _videos_tab_clicked = True
                        return True
                elif method == "text":
                    el = page.locator(f"text={sel}").first
                    count = el.count()
                    L.log(f"CLICK_TRY method=text text={sel!r} count={count}")
                    if count > 0:
                        try:
                            outer = page.eval_on_selector(f"text={sel}", "e => e.outerHTML")
                            L.log(f"CLICK_EL outerHTML={outer[:300]}")
                        except Exception:
                            pass
                        el.click(timeout=5_000)
                        L.log(f"CLICK_OK method=text text={sel!r}")
                        _videos_tab_clicked = True
                        return True
            except Exception as e:
                L.log(f"CLICK_FAIL method={method} sel={sel!r} err={e}")
            return False

        # Enumerate all <a> tags and look for Videos-related ones
        try:
            _all_as = page.eval_on_selector_all(
                "a",
                "els => els.map(e => ({href: e.href, text: e.innerText, e2e: e.getAttribute('data-e2e')}))"
            )
            L.log(f"ALL_ANCHORS count={len(_all_as)}")
            for _a in _all_as[:30]:
                L.log(f"  ANCHOR href={_a.get('href','')[:80]} text={str(_a.get('text',''))[:40]!r} e2e={_a.get('e2e','')}")
        except Exception as e:
            L.log(f"ALL_ANCHORS err={e}")

        for _tab_sel in [
            "[data-e2e='search-tab-videos']",
            "[data-e2e='search-video-tab']",
            "a[href*='type=1']",
            "a[href*='/search/video']",
        ]:
            if _try_click(_tab_sel, "locator"):
                break

        if not _videos_tab_clicked:
            _try_click("Videos", "role")

        if not _videos_tab_clicked:
            _try_click("Videos", "text")

        L.log(f"CLICK_RESULT videos_tab_clicked={_videos_tab_clicked}")
        debug["videos_tab_clicked"] = _videos_tab_clicked

        if _videos_tab_clicked:
            L.log("WAIT 3s after tab click for content reload")
            page.wait_for_timeout(3_000)

        debug["dom_after_tab_click"] = _dom_snapshot("after_tab_click")

        # ── Wait for video links ─────────────────────────────────────────────
        L.log("WAIT for video content selectors")
        _content_found = False
        for _sel in ["a[href*='/video/']", "[data-e2e='search-video-item']", "[data-e2e='video-item']"]:
            try:
                page.wait_for_selector(_sel, timeout=8_000)
                L.log(f"CONTENT_READY selector={_sel}")
                _content_found = True
                break
            except Exception:
                L.log(f"CONTENT_MISS selector={_sel}")

        if not _content_found:
            L.log("CONTENT not found via selectors — waiting 4s")
            page.wait_for_timeout(4_000)

        debug["dom_after_content_wait"] = _dom_snapshot("after_content_wait")
        debug["api_responses"] = _api_responses[:50]

        # ── Merge Top-tab API-captured URLs ──────────────────────────────────
        if _api_video_urls:
            L.log(f"API_MERGE adding {len(_api_video_urls)} top-tab URLs from API capture")
            for _u in _api_video_urls:
                if _u not in seen:
                    seen.add(_u)
                    urls.append(_u)
            L.log(f"API_MERGE total after merge: {len(urls)}")
        debug["api_video_url_count"] = len(_api_video_urls)

        # ── Scroll loop ──────────────────────────────────────────────────────
        rounds_without_new = 0

        for i in range(max_scroll_rounds):
            html = page.content()
            debug["last_html_chars"] = len(html)
            anchor_hrefs = page.eval_on_selector_all(
                "a",
                "els => els.map(e => e.href).filter(Boolean)",
            )
            debug["last_anchor_count"] = len(anchor_hrefs)
            candidates = extract_urls_from_html(html, limit * 10)
            for href in anchor_hrefs:
                if isinstance(href, str) and "/video/" in href and "tiktok.com/@" in href:
                    candidates.append(href)

            scripts_with_video = page.eval_on_selector_all(
                "script",
                "els => els.map(e => e.textContent).filter(t => t && t.includes('/video/'))",
            )
            for script_text in scripts_with_video:
                for m in re.findall(r'https://www\.tiktok\.com/@[^/"\' ]+/video/\d+', script_text):
                    candidates.append(m)

            deduped: list[str] = []
            deduped_set: set[str] = set()
            for c in candidates:
                if c not in deduped_set:
                    deduped.append(c)
                    deduped_set.add(c)

            debug["candidate_total"] = len(deduped)
            debug["sample_candidates"] = deduped[:10]

            new_this_round = 0
            for url in deduped:
                if url not in seen:
                    seen.add(url)
                    urls.append(url)
                    new_this_round += 1

            debug["scroll_rounds_executed"] = i + 1
            L.log(
                f"SCROLL round={i+1}/{max_scroll_rounds} html={len(html)} "
                f"anchors={len(anchor_hrefs)} candidates={len(deduped)} "
                f"new={new_this_round} total={len(urls)}"
            )

            if len(urls) >= limit:
                L.log(f"LIMIT reached limit={limit}")
                break

            if new_this_round == 0:
                rounds_without_new += 1
                if rounds_without_new >= stale_rounds:
                    L.log(f"STALE {stale_rounds} consecutive rounds with no new URLs — stopping")
                    break
            else:
                rounds_without_new = 0

            page.mouse.wheel(0, 3200)
            page.wait_for_timeout(sleep_ms)
            time.sleep(0.1)

        debug["api_responses"] = _api_responses[:100]
        context.close()
        if browser:
            browser.close()

    urls = urls[:limit]
    debug["selected_url_count"] = len(urls)
    debug["status"] = "ok" if urls else "no_urls"
    L.log(f"DONE selected={len(urls)} status={debug['status']}")
    L.log(f"Log file: {log_path}")
    L.close()
    return urls, debug


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hashtag", required=False, default="booktok")
    parser.add_argument("--search-url", required=False, default="")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--out", required=True)
    parser.add_argument("--debug-file", required=False, default="")
    parser.add_argument("--scroll-rounds", type=int, default=0,
                        help="Max scroll rounds (0 = auto: 4 per 10 URLs requested)")
    parser.add_argument("--sleep-ms", type=int, default=1200)
    parser.add_argument("--user-data-dir", required=False, default="",
                        help="Path to a Chromium user data dir with a saved TikTok login session")
    parser.add_argument("--log-dir", required=False, default="",
                        help="Directory for persistent .log + HTML snapshot files")
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    debug_path = Path(args.debug_file) if args.debug_file else None

    page_url = args.search_url or f"https://www.tiktok.com/search?q={args.hashtag}"

    max_scroll_rounds = args.scroll_rounds or max(8, (args.limit // 10) * 4)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.log_dir:
        log_path = Path(args.log_dir) / f"{ts}_playwright_scrape.log"
    else:
        log_path = Path("artifacts") / "playwright_logs" / f"{ts}_playwright_scrape.log"

    print(f"[PW] limit={args.limit} max_scroll_rounds={max_scroll_rounds}")
    print(f"[PW] log_path={log_path}")
    if args.user_data_dir:
        print(f"[PW] user_data_dir={args.user_data_dir}")

    try:
        urls, debug = scrape_with_playwright(
            page_url=page_url,
            limit=args.limit,
            max_scroll_rounds=max_scroll_rounds,
            sleep_ms=args.sleep_ms,
            user_data_dir=args.user_data_dir,
            log_path=log_path,
        )
    except Exception as exc:
        debug = {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "log_file": str(log_path),
        }
        print(f"[PW] error={debug['error']}", file=sys.stderr)
        out_path.write_text("", encoding="utf-8")
        if debug_path:
            debug_path.write_text(json.dumps(debug, indent=2), encoding="utf-8")
        return 1

    out_path.write_text("\n".join(urls) + ("\n" if urls else ""), encoding="utf-8")
    if debug_path:
        debug_path.write_text(json.dumps(debug, indent=2), encoding="utf-8")
    print(f"[PW] selected_url_count={len(urls)}")
    if urls:
        for i, u in enumerate(urls[:10], start=1):
            print(f"[PW] selected[{i}]={u}")
    return 0 if urls else 1


if __name__ == "__main__":
    raise SystemExit(main())
