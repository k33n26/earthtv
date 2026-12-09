from __future__ import annotations

import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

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
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

CITY_TO_COUNTRY: dict[str, str] = {
    "washington d.c.": "United States",
    "washington dc": "United States",
    "new york": "United States",
    "las vegas": "United States",
    "philadelphia": "United States",
    "hanover": "Germany",
    "berlin": "Germany",
    "dresden": "Germany",
    "amsterdam": "Netherlands",
    "rotterdam": "Netherlands",
    "amman": "Jordan",
    "oyama": "Japan",
    "fuji": "Japan",
    "narva": "Estonia",
    "bucharest": "Romania",
    "zanzibar": "Tanzania",
    "cancun": "Mexico",
    "mexico city": "Mexico",
    "guadalajara": "Mexico",
    "marseille": "France",
    "kaunas": "Lithuania",
    "flumserberg": "Switzerland",
    "istanbul": "Turkey",
}

KNOWN_COUNTRIES: list[str] = sorted(
    set(CITY_TO_COUNTRY.values())
    | {
        "United States",
        "Germany",
        "Netherlands",
        "Jordan",
        "Japan",
        "Estonia",
        "Romania",
        "Tanzania",
        "Mexico",
        "France",
        "Lithuania",
        "Switzerland",
        "United Kingdom",
        "Canada",
        "Italy",
        "Spain",
        "Turkey",
    }
)


def clean_tag_value(value: str | None) -> str:
    """M3U etiketlerinde tırnak ve virgül kaynaklı bozulmaları önler."""
    if not value:
        return ""
    text = " ".join(value.split())
    text = text.replace('"', "'").replace(",", " ")
    return text.strip()


def guess_region_from_text(text: str) -> str:
    """'Şehir, Ülke' gibi metinlerden virgül sonrasını ülke/bölge olarak ayıklar."""
    cleaned = " ".join(text.split())
    if "," in cleaned:
        tail = cleaned.split(",")[-1].strip()
        if 2 <= len(tail) <= 50 and not tail.isdigit():
            return clean_tag_value(tail)
    return ""


def extract_country_name(
    title: str,
    page_text: str = "",
    api_region: str = "",
    hint_region: str = "",
) -> str:
    """Başlık, sayfa metni veya API/ipucu verisinden ülke adını çıkarır."""
    haystack = f"{title} {hint_region} {api_region} {page_text}".lower()

    # 1. Bilinen ülke adlarını doğrudan ara
    for country in KNOWN_COUNTRIES:
        if re.search(rf"\b{re.escape(country.lower())}\b", haystack):
            return clean_tag_value(country)

    # 2. Başlık, ipucu veya sayfa metninde şehir/konum eşleştirmesi yap
    for city_key, country_name in CITY_TO_COUNTRY.items():
        if re.search(rf"\b{re.escape(city_key)}\b", haystack):
            return clean_tag_value(country_name)

    # 3. 'Şehir, Ülke' biçimindeki virgül sonrasını kontrol et
    for raw in (api_region, hint_region, title):
        guessed = guess_region_from_text(raw)
        if guessed and guessed.lower() not in {"earthtv", "live"}:
            return guessed

    return "EarthTV"


def extract_token(html: str) -> str | None:
    """Sayfa kaynağından oynatıcı token değerini ayıklar."""
    patterns = [
        r"""['"]?token['"]?\s*[:=]\s*['"]([A-Za-z0-9._-]{10,})['"]""",
        r"""playerToken=([A-Za-z0-9._-]{10,})""",
        r"""data-token=['"]([A-Za-z0-9._-]{10,})['"]""",
    ]
    for pat in patterns:
        m = re.search(pat, html)
        if m:
            return m.group(1)

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["iframe", "script", "div"]):
        for attr in ("src", "data-src", "data-player-token", "data-token"):
            val = tag.get(attr)
            if not val:
                continue
            sval = str(val)
            if attr in ("data-player-token", "data-token") and len(sval) >= 10:
                return sval
            if "token=" in sval:
                parsed = urlparse(sval)
                qs = parse_qs(parsed.query)
                if "token" in qs and qs["token"]:
                    return qs["token"][0]
                if "playerToken" in qs and qs["playerToken"]:
                    return qs["playerToken"][0]

    return None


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
) -> tuple[tuple[str, str, str] | None, str]:
    """Döndürür: ((cam_title, group_title, hls_url) veya None, durum_notu)"""
    with requests.Session() as session:
        resp = session.get(webcam_url, headers=HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return None, f"page-http-{resp.status_code}"

        token = extract_token(resp.text)
        if not token:
            return None, "no-token"

        api_headers = {
            **HEADERS,
            "Referer": "https://player.earthtv.com/",
            "Origin": "https://player.earthtv.com",
        }

        cfg_resp = session.get(
            CONFIG_API,
            params={"playerToken": token},
            headers=api_headers,
            timeout=timeout,
        )
        if cfg_resp.status_code != 200:
            return None, f"config-http-{cfg_resp.status_code}"

        try:
            data = cfg_resp.json()
        except ValueError:
            return None, "invalid-json"

        if not isinstance(data, dict):
            return None, "non-dict-json"

        if data.get("isLive") is False or data.get("status") == "offline":
            return None, "offline"

        hls_url = (data.get("streamUris") or {}).get("hls")
        if not (isinstance(hls_url, str) and hls_url.startswith("http")):
            return None, f"no-hls (keys={list(data.keys())[:6]})"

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
        page_text = page_soup.get_text(" ", strip=True)

        group_title = extract_country_name(
            title=cam_title,
            page_text=page_text,
            api_region=api_region,
            hint_region=hint_region,
        )
        return (cam_title, group_title, hls_url), "ok"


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
                item, reason = future.result()
                if item:
                    cam_title, group_title, hls_url = item
                    results.append((cam_title, group_title, hls_url))
                    print(f"[OK] [{group_title}] {cam_title}", file=sys.stderr)
                else:
                    print(f"[SKIP: {reason}] {title}", file=sys.stderr)
            except Exception as exc:
                print(f"[ERR] {title} ({url}): {exc}", file=sys.stderr)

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
