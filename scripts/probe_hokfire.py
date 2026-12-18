import io
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image
from playwright.sync_api import sync_playwright

OUT_DIR = Path("probe_output")
JSON_DIR = OUT_DIR / "captured_json"
ICONS_DIR = OUT_DIR / "sample_icons"
for d in (OUT_DIR, JSON_DIR, ICONS_DIR):
    d.mkdir(parents=True, exist_ok=True)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}


def unwrap_original_image_url(url: str, base_url: str = "https://hokfire.com") -> str:
    """Try to strip Next.js / Cloudflare / Fandom downscaling wrappers to get original HD image."""
    if not url or url.startswith("data:"):
        return url
    full = urljoin(base_url, url)
    parsed = urlparse(full)

    # Next.js /_next/image?url=...&w=...&q=...
    if "/_next/image" in parsed.path:
        qs = parse_qs(parsed.query)
        if "url" in qs and qs["url"]:
            return urljoin(base_url, unquote(qs["url"][0]))

    # Cloudflare /cdn-cgi/image/.../https://...
    if "/cdn-cgi/image/" in parsed.path:
        m = re.search(r"/cdn-cgi/image/[^/]+/(.+)", parsed.path)
        if m:
            inner = m.group(1)
            return inner if inner.startswith("http") else urljoin(base_url, "/" + inner)

    # Fandom /revision/latest/scale-to-width-down/XXX -> /revision/latest
    if "static.wikia.nocookie.net" in parsed.netloc and "/scale-to-width-down/" in full:
        return re.sub(r"/scale-to-width-down/\d+", "", full)

    return full


def probe_image_quality(url: str, save_name: str | None = None) -> dict:
    info = {"url": url, "ok": False}
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        info["status"] = r.status_code
        info["content_type"] = r.headers.get("content-type", "")
        info["bytes"] = len(r.content)
        if r.status_code == 200 and r.content:
            if "svg" in info["content_type"] or url.lower().endswith(".svg"):
                info["ok"] = True
                info["format"] = "SVG"
                if save_name:
                    (ICONS_DIR / f"{save_name}.svg").write_bytes(r.content)
            else:
                img = Image.open(io.BytesIO(r.content))
                info["ok"] = True
                info["format"] = img.format
                info["width"] = img.width
                info["height"] = img.height
                info["mode"] = img.mode
                if save_name:
                    ext = (img.format or "png").lower()
                    (ICONS_DIR / f"{save_name}.{ext}").write_bytes(r.content)
    except Exception as e:
        info["error"] = str(e)
    return info


def extract_embedded_json(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for idx, tag in enumerate(soup.find_all("script")):
        script_id = tag.get("id", "")
        script_type = tag.get("type", "")
        text = (tag.string or "").strip()
        if not text:
            continue
        if script_id == "__NEXT_DATA__" or "json" in script_type or "__NUXT__" in text[:120]:
            found.append(
                {
                    "index": idx,
                    "id": script_id,
                    "type": script_type,
                    "length": len(text),
                    "preview": text[:400],
                }
            )
            if script_id == "__NEXT_DATA__":
                (JSON_DIR / "next_data.json").write_text(text, encoding="utf-8")
    return found


def probe_fandom_role_icons() -> dict:
    api = "https://honor-of-kings.fandom.com/api.php"
    result = {"role_icons": [], "error": None}
    try:
        params = {
            "action": "query",
            "list": "categorymembers",
            "cmtitle": "Category:Role_Icon",
            "cmlimit": 50,
            "format": "json",
        }
        r = requests.get(api, params=params, headers=HEADERS, timeout=20)
        data = r.json()
        members = data.get("query", {}).get("categorymembers", [])
        file_titles = [m["title"] for m in members if m.get("title", "").startswith("File:")]

        if file_titles:
            p2 = {
                "action": "query",
                "titles": "|".join(file_titles[:30]),
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "format": "json",
            }
            r2 = requests.get(api, params=p2, headers=HEADERS, timeout=20).json()
            pages = r2.get("query", {}).get("pages", {})
            for page in pages.values():
                ii = (page.get("imageinfo") or [{}])[0]
                if ii.get("url"):
                    result["role_icons"].append(
                        {
                            "title": page.get("title"),
                            "url": unwrap_original_image_url(ii["url"]),
                            "width": ii.get("width"),
                            "height": ii.get("height"),
                            "mime": ii.get("mime"),
                        }
                    )
        result["raw_member_count"] = len(members)
        result["sample_members"] = [m.get("title") for m in members[:15]]
    except Exception as e:
        result["error"] = str(e)
    return result


def main():
    sample_hero_override = os.getenv("SAMPLE_HERO_URL", "").strip()
    report = {
        "home": {},
        "nav_links": [],
        "hero_links_sample": [],
        "hero_links_count": 0,
        "sample_hero_page": {},
        "captured_json_endpoints": [],
        "image_quality_samples": [],
        "fandom_probe": {},
    }

    captured_urls = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 900},
        )
        page = context.new_page()

        def handle_response(resp):
            try:
                ct = resp.headers.get("content-type", "")
                url = resp.url
                if "application/json" in ct or url.endswith(".json"):
                    if url in captured_urls:
                        return
                    captured_urls.add(url)
                    body = resp.text()
                    fname = f"api_{len(captured_urls):02d}.json"
                    (JSON_DIR / fname).write_text(body, encoding="utf-8")
                    report["captured_json_endpoints"].append(
                        {
                            "file": fname,
                            "url": url,
                            "status": resp.status,
                            "size": len(body),
                            "preview": body[:300],
                        }
                    )
            except Exception:
                pass

        page.on("response", handle_response)

        # 1) Visit Home Page
        print("[1/4] Opening https://hokfire.com ...")
        resp = page.goto("https://hokfire.com", wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(2500)

        home_html = page.content()
        (OUT_DIR / "home.html").write_text(home_html, encoding="utf-8")
        report["home"] = {
            "final_url": page.url,
            "status": resp.status if resp else None,
            "title": page.title(),
            "html_bytes": len(home_html),
            "embedded_json": extract_embedded_json(home_html),
        }

        soup = BeautifulSoup(home_html, "html.parser")

        # Collect nav & hero links
        all_links = []
        for a in soup.find_all("a", href=True):
            href = urljoin("https://hokfire.com", a["href"])
            text = " ".join(a.get_text(" ", strip=True).split())
            all_links.append({"href": href, "text": text[:80]})

        # Nav links
        seen_nav = set()
        for lk in all_links:
            if any(k in lk["text"].lower() for k in ("hero", "tier", "item", "stat", "patch", "arcana", "build")):
                if lk["href"] not in seen_nav:
                    seen_nav.add(lk["href"])
                    report["nav_links"].append(lk)

        # Hero detail links (heuristic: internal links excluding root/nav)
        hero_links = []
        seen_hero = set()
        for lk in all_links:
            parsed = urlparse(lk["href"])
            if "hokfire.com" not in parsed.netloc:
                continue
            path = parsed.path.strip("/")
            if not path or path in ("tier-list", "item-tier-list", "stats", "patch-notes", "heroes"):
                continue
            if any(seg in path.lower() for seg in ("hero", "build", "guide")) or "/" in path:
                if lk["href"] not in seen_hero:
                    seen_hero.add(lk["href"])
                    hero_links.append(lk)

        report["hero_links_count"] = len(hero_links)
        report["hero_links_sample"] = hero_links[:25]

        # Collect home image URLs
        home_imgs = []
        for img in soup.find_all("img"):
            src = img.get("src") or img.get("data-src") or ""
            if src:
                home_imgs.append(
                    {
                        "alt": img.get("alt", ""),
                        "raw_src": src,
                        "unwrapped_src": unwrap_original_image_url(src),
                    }
                )
        report["home"]["img_count"] = len(home_imgs)
        report["home"]["img_samples"] = home_imgs[:20]

        # 2) Visit Sample Hero Page
        target_hero_url = sample_hero_override or (hero_links[0]["href"] if hero_links else "")
        if target_hero_url:
            print(f"[2/4] Opening sample hero page: {target_hero_url}")
            h_resp = page.goto(target_hero_url, wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(2500)
            hero_html = page.content()
            (OUT_DIR / "sample_hero.html").write_text(hero_html, encoding="utf-8")

            h_soup = BeautifulSoup(hero_html, "html.parser")
            h_imgs = []
            seen_img = set()
            for img in h_soup.find_all("img"):
                src = img.get("src") or img.get("data-src") or ""
                if not src or src in seen_img:
                    continue
                seen_img.add(src)
                h_imgs.append(
                    {
                        "alt": img.get("alt", ""),
                        "raw_src": src,
                        "unwrapped_src": unwrap_original_image_url(src),
                    }
                )

            headings = [
                {"tag": h.name, "text": " ".join(h.get_text(" ", strip=True).split())[:100]}
                for h in h_soup.find_all(["h1", "h2", "h3", "h4"])
            ]

            report["sample_hero_page"] = {
                "url": page.url,
                "status": h_resp.status if h_resp else None,
                "title": page.title(),
                "html_bytes": len(hero_html),
                "headings": headings[:40],
                "img_count": len(h_imgs),
                "img_samples": h_imgs[:40],
                "embedded_json": extract_embedded_json(hero_html),
            }

        browser.close()

    # 3) Test actual image quality (compare raw vs unwrapped HD)
    print("[3/4] Testing original image resolutions...")
    sample_candidates = []
    for item in report["home"].get("img_samples", [])[:5]:
        sample_candidates.append(("home", item))
    for item in report["sample_hero_page"].get("img_samples", [])[:10]:
        sample_candidates.append(("hero", item))

    for idx, (tag, item) in enumerate(sample_candidates, 1):
        raw_u = urljoin("https://hokfire.com", item["raw_src"])
        hd_u = item["unwrapped_src"]
        entry = {
            "source": tag,
            "alt": item["alt"],
            "raw_probe": probe_image_quality(raw_u),
            "hd_probe": probe_image_quality(hd_u, save_name=f"{idx:02d}_{tag}")
            if hd_u != raw_u
            else None,
        }
        if hd_u == raw_u and entry["raw_probe"].get("ok"):
            # Save the raw image too
            probe_image_quality(raw_u, save_name=f"{idx:02d}_{tag}")
        report["image_quality_samples"].append(entry)

    # 4) Probe Fandom Role Icons
    print("[4/4] Probing Honor of Kings Fandom Wiki Role Icons...")
    report["fandom_probe"] = probe_fandom_role_icons()

    report_path = OUT_DIR / "probe_report.json"
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    # Print clean summary to GitHub Actions logs
    print("\n================ PROBE SUMMARY ================")
    print("Home status:", report["home"].get("status"), "| Title:", report["home"].get("title"))
    print("Home HTML bytes:", report["home"].get("html_bytes"))
    print("Captured JSON APIs:", len(report["captured_json_endpoints"]))
    for api in report["captured_json_endpoints"]:
        print(f"  - [{api['status']}] {api['url']} ({api['size']} bytes)")
    print("Nav links found:", len(report["nav_links"]))
    print("Hero links found:", report["hero_links_count"])
    if report["sample_hero_page"]:
        print(
            "Sample Hero:",
            report["sample_hero_page"].get("url"),
            "| Images:",
            report["sample_hero_page"].get("img_count"),
        )
    print("Sample Image Resolutions:")
    for s in report["image_quality_samples"][:10]:
        rp = s["raw_probe"]
        hp = s["hd_probe"]
        print(
            f"  - [{s['source']}] alt='{s['alt'][:25]}' "
            f"raw={rp.get('width')}x{rp.get('height')} ({rp.get('format')}, {rp.get('bytes')}B)"
            + (
                f" | hd={hp.get('width')}x{hp.get('height')} ({hp.get('format')}, {hp.get('bytes')}B)"
                if hp
                else ""
            )
        )
    print("Fandom Role Icons found:", len(report["fandom_probe"].get("role_icons", [])))
    print("===============================================")


if __name__ == "__main__":
    main()
