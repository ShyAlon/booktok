from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path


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


def scrape_with_playwright(
    page_url: str,
    limit: int,
    scroll_rounds: int,
    sleep_ms: int,
) -> tuple[list[str], dict]:
    from playwright.sync_api import sync_playwright  # type: ignore

    urls: list[str] = []
    debug: dict = {
        "status": "started",
        "page_url": page_url,
        "scroll_rounds_requested": scroll_rounds,
        "scroll_rounds_executed": 0,
        "last_html_chars": 0,
        "last_anchor_count": 0,
        "candidate_total": 0,
        "selected_url_count": 0,
        "sample_candidates": [],
        "errors": [],
    }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0 Safari/537.36"
            ),
            viewport={"width": 1440, "height": 1600},
        )
        page = context.new_page()
        response = page.goto(page_url, wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(2_000)
        debug["http_status"] = response.status if response is not None else None
        debug["final_page_url"] = page.url
        debug["page_title"] = page.title()
        print(f"[PW] goto status={debug['http_status']} final_url={debug['final_page_url']}")
        print(f"[PW] page_title={debug['page_title']}")

        for i in range(scroll_rounds):
            html = page.content()
            debug["last_html_chars"] = len(html)
            anchor_hrefs = page.eval_on_selector_all(
                "a",
                "els => els.map(e => e.href).filter(Boolean)",
            )
            debug["last_anchor_count"] = len(anchor_hrefs)
            candidates = extract_urls_from_html(html, limit * 5)
            for href in anchor_hrefs:
                if isinstance(href, str) and "/video/" in href and "tiktok.com/@" in href:
                    candidates.append(href)
            # de-duplicate while preserving order
            deduped: list[str] = []
            for c in candidates:
                if c not in deduped:
                    deduped.append(c)
            debug["candidate_total"] = len(deduped)
            debug["sample_candidates"] = deduped[:10]
            print(
                f"[PW] round={i+1}/{scroll_rounds} html_chars={len(html)} anchors={len(anchor_hrefs)} candidates={len(deduped)}"
            )

            for url in deduped:
                if url not in urls:
                    urls.append(url)
                if len(urls) >= limit:
                    break
            debug["scroll_rounds_executed"] = i + 1
            if len(urls) >= limit:
                break
            page.mouse.wheel(0, 2400)
            page.wait_for_timeout(sleep_ms)
            time.sleep(0.1)

        context.close()
        browser.close()

    urls = urls[:limit]
    debug["selected_url_count"] = len(urls)
    debug["status"] = "ok" if urls else "no_urls"
    return urls, debug


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hashtag", required=False, default="booktok")
    parser.add_argument("--search-url", required=False, default="")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--out", required=True)
    parser.add_argument("--debug-file", required=False, default="")
    parser.add_argument("--scroll-rounds", type=int, default=8)
    parser.add_argument("--sleep-ms", type=int, default=1200)
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    debug_path = Path(args.debug_file) if args.debug_file else None

    page_url = args.search_url or f"https://www.tiktok.com/search?q={args.hashtag}"

    try:
        urls, debug = scrape_with_playwright(
            page_url=page_url,
            limit=args.limit,
            scroll_rounds=args.scroll_rounds,
            sleep_ms=args.sleep_ms,
        )
    except Exception as exc:
        debug = {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }
        print(f"[PW] error={debug['error']}")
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
