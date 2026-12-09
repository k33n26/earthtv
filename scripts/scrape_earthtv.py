from __future__ import annotations

import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.earthtv.com/en/webcams"
CONFIG_API = "https://livecloud.earthtv.com/api/v1/media.getPlayerConfig"
OUTPUT_FILE = Path("earth/live.m3u")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.earthtv.com/en/webcams",
}


def clean_tag_value(value: str | None) -> str:
    """M3U etiketlerinde tırnak ve virgül kaynaklı bozulmaları önler."""
    if not value:
        return ""
    text = " ".join(value.split())
    text = text.replace('"', "'").replace(",", " ")
    return text.strip()


def guess_region_from_text(text: str) -> str:
    """'Şehir, Ülke' veya 'Konum - Ülke' gibi metinlerden ülke/bölge tahmini yapar."""
    cleaned = " ".join(text.split())
    if "," in cleaned:
        tail = cleaned.split(",")[-1].strip()
        if 2 <= len(tail) <= 50 and not tail.isdigit():
            return clean_tag_value(tail)
    return ""


def extract_region_from_soup(soup: BeautifulSoup, fallback_title: str) -> str:
    selectors = [
        "[data-country]",
        "[data-region]",
        "[data-location]",
        ".country",
        ".region",
        ".location",
        "nav[aria-label*='breadcrumb'] a",
        ".breadcrumb a",
    ]
    for selector in selectors:
        el = soup.select_one(selector)
        if el:
            raw = (
                el.get("data-country")
                or el.get("data-region")
                or el.get("data-location")
                or el.get_text(" ", strip=True)
            )
            cleaned = clean_tag_value(str(raw))
            if cleaned and cleaned.lower() not in {"home", "webcams", "webcam", "live"}:
                return cleaned

    for attr_name in ("property", "name"):
        for meta_key in ("og:title", "og:description", "description"):
            meta = soup.find("meta", attrs={attr_name: meta_key})
            if meta and meta.get("content"):
                region = guess_region_from_text(str(meta["content"]))
                if region:
                    return region

    region = guess_region_from_text(fallback_title)
    if region:
        return region

    return "EarthTV"


def get_webcam_entries(timeout: int = 20) -> list[tuple[str, str, str]]:
    """Döndürür: [(webcam_url, title, hint_region), ...]"""
    with requests.Session() as session:
        resp = session.get(BASE_URL, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    entries: dict[str, tuple[str, str]] = {}

    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if "/en/webcam/" not in href:
            continue

        full_url = urljoin(BASE_URL, href)
        parsed = urlparse(full_url)
        slug = parsed.path.rstrip("/").split("/en/webcam/")[-1]

        if not slug or "/" in slug:
            continue

        title = clean_tag_value(a.get_text(" ", strip=True))
        if not title:
            title = clean_tag_value(slug.replace("-", " ").title())

        hint_region = ""
        card = a.find_parent(["article", "li", "div"])
        if card:
            for attr in ("data-country", "data-region", "data-location"):
                if card.get(attr):
                    hint_region = clean_tag_value(str(card.get(attr)))
                    break
            if not hint_region:
                hint_region = guess_region_from_text(card.get_text(" | ", strip=True))

        entries[full_url] = (title, hint_region)

    return [(url, data[0], data[1]) for url, data in entries.items()]


def fetch_single_stream(
    webcam_url: str, fallback_title: str, hint_region: str, timeout: int = 20
) -> tuple[str, str, str] | None:
    """Başarılıysa (title, group_title, hls_url) döndürür."""
    with requests.Session() as session:
        resp = session.get(webcam_url, headers=HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return None

        token_match = re.search(r"token:\s*['\"]([^'\"]+)['\"]", resp.text)
        if not token_match:
            return None

        token = token_match.group(1)
        api_headers = {
            **HEADERS,
            "Referer": "https://player.earthtv.com/",
        }

        cfg_resp = session.get(
            CONFIG_API,
            params={"playerToken": token},
            headers=api_headers,
            timeout=timeout,
        )
        if cfg_resp.status_code != 200:
            return None

        data = cfg_resp.json()
        if not isinstance(data, dict):
            return None

        if data.get("isLive") is False or data.get("status") == "offline":
            return None

        hls_url = (data.get("streamUris") or {}).get("hls")
        if not (isinstance(hls_url, str) and hls_url.startswith("http")):
            return None

        cam_title = (
            clean_tag_value(str(data.get("title") or data.get("name") or fallback_title))
            or fallback_title
        )

        api_region = clean_tag_value(
            str(
                data.get("country")
                or data.get("region")
                or data.get("location")
                or ""
            )
        )

        page_soup = BeautifulSoup(resp.text, "html.parser")
        page_region = extract_region_from_soup(page_soup, cam_title)

        group_title = api_region or hint_region or page_region or "EarthTV"
        return cam_title, group_title, hls_url


def main() -> int:
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)

    try:
        webcams = get_webcam_entries()
    except Exception as exc:
        print(f"[FATAL] Webcam listesi alınamadı: {exc}", file=sys.stderr)
        return 1

    print(f"Toplam {len(webcams)} webcam bağlantısı bulundu.", file=sys.stderr)

    results: list[tuple[str, str, str]] = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        future_map = {
            executor.submit(fetch_single_stream, url, title, region): (url, title)
            for url, title, region in webcams
        }
        for future in as_completed(future_map):
            url, title = future_map[future]
            try:
                item = future.result()
                if item:
                    cam_title, group_title, hls_url = item
                    results.append((cam_title, group_title, hls_url))
                    print(f"[OK] [{group_title}] {cam_title}", file=sys.stderr)
                else:
                    print(f"[SKIP] {title}", file=sys.stderr)
            except Exception as exc:
                print(f"[ERR] {title} ({url}): {exc}", file=sys.stderr)

    # Grup ve kanal adına göre düzenli sıralama
    results.sort(key=lambda x: (x[1].lower(), x[0].lower()))

    lines = ["#EXTM3U"]
    for cam_title, group_title, hls_url in results:
        lines.append(
            f'#EXTINF:-1 tvg-name="{cam_title}" group-title="{group_title}",{cam_title}'
        )
        lines.append(hls_url)

    OUTPUT_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Toplam {len(results)} canlı yayın {OUTPUT_FILE} dosyasına yazıldı.", file=sys.stderr)

    return 0 if results else 1


if __name__ == "__main__":
    raise SystemExit(main())
