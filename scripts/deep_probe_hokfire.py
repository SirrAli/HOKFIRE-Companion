import io
import json
import re
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from PIL import Image

OUT = Path("deep_probe_output")
RAW = OUT / "raw_data"
SAMPLES = OUT / "hd_samples"
for d in (OUT, RAW, SAMPLES):
    d.mkdir(parents=True, exist_ok=True)

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}
HOK_BASE = "https://www.hokfire.com/"
SUPA_STORAGE = "https://dvdzmjovcpdofvhspoay.supabase.co/storage/v1/object/public/hero-img"


def fetch_text(url: str, headers: dict | None = None, timeout: int = 25):
    r = requests.get(url, headers=headers or UA, timeout=timeout)
    return r.status_code, r.text, dict(r.headers)


def probe_img(url: str, save_name: str | None = None, extra_headers: dict | None = None) -> dict:
    info = {"url": url, "ok": False}
    hdrs = dict(UA)
    if extra_headers:
        hdrs.update(extra_headers)
    try:
        r = requests.get(url, headers=hdrs, timeout=20)
        info["status"] = r.status_code
        info["content_type"] = r.headers.get("content-type", "")
        info["bytes"] = len(r.content)
        if r.status_code == 200 and r.content:
            if "svg" in info["content_type"].lower() or url.lower().endswith(".svg"):
                info["ok"] = True
                info["format"] = "SVG"
                if save_name:
                    (SAMPLES / f"{save_name}.svg").write_bytes(r.content)
                return info
            img = Image.open(io.BytesIO(r.content))
            info.update(
                {
                    "ok": True,
                    "format": img.format,
                    "width": img.width,
                    "height": img.height,
                    "mode": img.mode,
                }
            )
            if save_name:
                ext = (img.format or "png").lower()
                if ext == "jpeg":
                    ext = "jpg"
                (SAMPLES / f"{save_name}.{ext}").write_bytes(r.content)
    except Exception as e:
        info["error"] = str(e)
    return info


def main():
    report = {
        "assets": {},
        "extra_page_scripts": {},
        "supabase_discovery": {},
        "hero_image_comparison": [],
        "item_image_comparison": [],
        "arcana_image_comparison": [],
        "spell_image_comparison": [],
        "role_icon_candidates": {"hokfire": [], "fandom": []},
        "fandom_item_samples": [],
    }

    # 1) Download core HOKFIRE JS & CSS assets
    print("[1/5] Downloading core HOKFIRE JS/CSS files...")
    asset_files = [
        "assets/supabase-config.js",
        "assets/auth.js",
        "assets/data.js",
        "assets/hero-abilities.js",
        "assets/stats.js",
        "assets/styles.css",
    ]
    supa_cfg_text = ""
    auth_js_text = ""
    for rel in asset_files:
        url = urljoin(HOK_BASE, rel)
        try:
            st, txt, _ = fetch_text(url)
            fname = rel.replace("/", "_")
            if st == 200:
                (RAW / fname).write_text(txt, encoding="utf-8")
            report["assets"][rel] = {
                "url": url,
                "status": st,
                "bytes": len(txt.encode("utf-8")),
                "preview": txt[:400],
            }
            if rel.endswith("supabase-config.js"):
                supa_cfg_text = txt
            elif rel.endswith("auth.js"):
                auth_js_text = txt
        except Exception as e:
            report["assets"][rel] = {"url": url, "error": str(e)}

    # 2) Inspect other pages for extra scripts / endpoints
    print("[2/5] Checking tier-list, item-tier-list, draft, guide/agudo pages...")
    for page_path in ["tier-list", "item-tier-list", "stats", "draft", "guide/agudo"]:
        try:
            st, html, _ = fetch_text(urljoin(HOK_BASE, page_path))
            soup = BeautifulSoup(html, "html.parser")
            srcs = [s.get("src") for s in soup.find_all("script") if s.get("src")]
            inline_hits = []
            for s in soup.find_all("script"):
                if not s.get("src") and s.string:
                    hits = sorted(
                        set(
                            re.findall(
                                r"getTiers\(['\"]([^'\"]+)['\"]\)|listGuides|getGuide|from\(['\"]([^'\"]+)['\"]\)",
                                s.string,
                            )
                        )
                    )
                    if hits:
                        inline_hits.extend([a or b for a, b in hits])
            report["extra_page_scripts"][page_path] = {
                "status": st,
                "scripts": srcs,
                "detected_queries": sorted(set(inline_hits)),
            }
        except Exception as e:
            report["extra_page_scripts"][page_path] = {"error": str(e)}

    # 3) Extract Supabase URL & anon/publishable key, dump ALL tiers & guides
    print("[3/5] Querying public Supabase REST tables...")
    supa_url_m = re.search(r"https://[a-z0-9]+\.supabase\.co", supa_cfg_text)
    key_m = re.search(
        r"(sb_publishable_[A-Za-z0-9_-]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)",
        supa_cfg_text,
    )
    supa_url = supa_url_m.group(0) if supa_url_m else "https://dvdzmjovcpdofvhspoay.supabase.co"
    supa_key = key_m.group(1) if key_m else ""
    supa_headers = dict(UA)
    if supa_key:
        supa_headers["apikey"] = supa_key
        supa_headers["Authorization"] = f"Bearer {supa_key}"

    report["supabase_discovery"] = {
        "url": supa_url,
        "key_found": bool(supa_key),
        "key_prefix": supa_key[:14] + "..." if supa_key else "",
        "auth_tables_mentioned": sorted(set(re.findall(r"\.from\(['\"]([^'\"]+)['\"]\)", auth_js_text))),
        "queries": {},
    }

    camp_icon_map = {}
    for label, path in [
        ("tiers_all_meta", "/rest/v1/tiers?select=kind,updated_at"),
        ("tiers_all_full", "/rest/v1/tiers?select=kind,data,updated_at"),
        ("guides_index", "/rest/v1/guides?select=hero_slug,lane,updated_at"),
        ("guides_full", "/rest/v1/guides?select=*"),
    ]:
        try:
            st, txt, _ = fetch_text(supa_url + path, headers=supa_headers)
            entry = {"status": st, "bytes": len(txt.encode("utf-8"))}
            if st == 200:
                (RAW / f"supa_{label}.json").write_text(txt, encoding="utf-8")
                parsed = json.loads(txt)
                entry["row_count"] = len(parsed) if isinstance(parsed, list) else None
                if label == "tiers_all_meta" and isinstance(parsed, list):
                    entry["rows"] = parsed
                elif label == "guides_index" and isinstance(parsed, list):
                    entry["sample"] = parsed[:10]
                elif label == "tiers_all_full" and isinstance(parsed, list):
                    for row in parsed:
                        if row.get("kind") == "herostats":
                            for h in (row.get("data") or {}).get("list", []):
                                if h.get("id") and h.get("icon"):
                                    camp_icon_map[int(h["id"])] = h["icon"]
                elif label == "guides_full" and isinstance(parsed, list) and parsed:
                    entry["sample_keys"] = list(parsed[0].keys())
            else:
                entry["error_preview"] = txt[:300]
            report["supabase_discovery"]["queries"][label] = entry
        except Exception as e:
            report["supabase_discovery"]["queries"][label] = {"error": str(e)}

    # 4) Benchmark HD Image Sources across CN & Global-exclusive heroes, items, arcana, spells
    print("[4/5] Benchmarking HD image resolutions across CDNs...")
    test_heroes = [
        (533, "agudo"),
        (142, "angela"),
        (169, "hou_yi"),
        (128, "fatih"),
        (547, "luara"),
        (558, "umbrosa"),
        (584, "flowborn_mm"),
        (631, "florentino"),
        (646, "butterfly"),
        (172, "chicha"),
    ]
    gtimg_hdr = {"Referer": "https://pvp.qq.com/"}

    for hid, slug in test_heroes:
        row = {"id": hid, "slug": slug, "sources": {}}
        row["sources"]["hokfire_jpg"] = probe_img(f"{SUPA_STORAGE}/heroes/{hid}.jpg")
        row["sources"]["hokfire_png"] = probe_img(f"{SUPA_STORAGE}/heroes/{hid}.png")
        if hid in camp_icon_map:
            row["sources"]["camp_official"] = probe_img(
                camp_icon_map[hid], save_name=f"hero_{hid}_camp" if hid in (533, 631, 646) else None
            )
        row["sources"]["gtimg_head"] = probe_img(
            f"https://game.gtimg.cn/images/yxzj/img201606/heroimg/{hid}/{hid}.jpg",
            extra_headers=gtimg_hdr,
            save_name=f"hero_{hid}_gtimg_head" if hid in (533, 142) else None,
        )
        row["sources"]["gtimg_bigskin1"] = probe_img(
            f"https://game.gtimg.cn/images/yxzj/img201606/skin/hero-info/{hid}/{hid}-bigskin-1.jpg",
            extra_headers=gtimg_hdr,
            save_name=f"hero_{hid}_bigskin1" if hid == 533 else None,
        )
        row["sources"]["gtimg_mobileskin1"] = probe_img(
            f"https://game.gtimg.cn/images/yxzj/img201606/skin/hero-info/{hid}/{hid}-mobileskin-1.jpg",
            extra_headers=gtimg_hdr,
            save_name=f"hero_{hid}_mobileskin1" if hid == 533 else None,
        )
        report["hero_image_comparison"].append(row)

    # Items
    for iid in [1523, 1135, 1114, 1533, 1425, 1126]:
        report["item_image_comparison"].append(
            {
                "id": iid,
                "hokfire_png": probe_img(f"{SUPA_STORAGE}/items/{iid}.png"),
                "gtimg_jpg": probe_img(
                    f"https://game.gtimg.cn/images/yxzj/img201606/itemimg/{iid}.jpg",
                    extra_headers=gtimg_hdr,
                    save_name=f"item_{iid}_gtimg" if iid in (1126, 1523) else None,
                ),
            }
        )

    # Arcana
    for aid in [1512, 2501, 2520]:
        report["arcana_image_comparison"].append(
            {
                "id": aid,
                "hokfire_png": probe_img(
                    f"{SUPA_STORAGE}/arcana/{aid}.png", save_name=f"arcana_{aid}_hokfire"
                ),
                "gtimg_png": probe_img(
                    f"https://game.gtimg.cn/images/yxzj/img201606/mingwen/{aid}.png",
                    extra_headers=gtimg_hdr,
                    save_name=f"arcana_{aid}_gtimg",
                ),
            }
        )

    # Spells (common skills)
    for sp_slug, gt_id in [("smite", "80104"), ("flash", "80115"), ("purify", "80107"), ("execute", "80108")]:
        report["spell_image_comparison"].append(
            {
                "slug": sp_slug,
                "hokfire": probe_img(
                    f"{SUPA_STORAGE}/skills/{sp_slug}.png",
                    save_name=f"spell_{sp_slug}_hokfire" if sp_slug == "flash" else None,
                ),
                "gtimg": probe_img(
                    f"https://game.gtimg.cn/images/yxzj/img201606/summoner/{gt_id}.jpg",
                    extra_headers=gtimg_hdr,
                    save_name=f"spell_{sp_slug}_gtimg" if sp_slug == "flash" else None,
                ),
            }
        )

    # 5) Role icons (HOKFIRE + Fandom templates/wiki) & sample Fandom item icons
    print("[5/5] Checking Fandom Wiki role & item icons...")
    for rname in ["clash", "jungle", "mid", "farm", "roam", "marksman", "fighter", "mage", "assassin", "tank", "support"]:
        u = f"{HOK_BASE}assets/img/roles/{rname}.png"
        report["role_icon_candidates"]["hokfire"].append({"role": rname, **probe_img(u)})

    fandom_api = "https://honor-of-kings.fandom.com/api.php"
    try:
        titles = [
            "Template:Assassin",
            "Template:Fighter",
            "Template:Mage",
            "Template:Marksman",
            "Template:Support",
            "Template:Tank",
            "Heroes(By Lane)",
        ]
        r = requests.get(
            fandom_api,
            params={
                "action": "query",
                "titles": "|".join(titles),
                "prop": "images",
                "imlimit": 100,
                "format": "json",
            },
            headers=UA,
            timeout=20,
        ).json()
        img_titles = set()
        for page in r.get("query", {}).get("pages", {}).values():
            for im in page.get("images", []):
                img_titles.add(im["title"])

        # Filter probable role/lane icons first
        role_kw = ("assassin", "fighter", "mage", "marksman", "support", "tank", "clash", "jungle", "mid", "farm", "roam", "role", "lane", "icon")
        picked = sorted([t for t in img_titles if any(k in t.lower() for k in role_kw)])[:40]
        if picked:
            r2 = requests.get(
                fandom_api,
                params={
                    "action": "query",
                    "titles": "|".join(picked[:30]),
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "format": "json",
                },
                headers=UA,
                timeout=20,
            ).json()
            for page in r2.get("query", {}).get("pages", {}).values():
                ii = (page.get("imageinfo") or [{}])[0]
                if ii.get("url"):
                    clean_url = re.sub(r"/scale-to-width-down/\d+", "", ii["url"])
                    report["role_icon_candidates"]["fandom"].append(
                        {
                            "title": page.get("title"),
                            "url": clean_url,
                            "width": ii.get("width"),
                            "height": ii.get("height"),
                            "mime": ii.get("mime"),
                        }
                    )
        # Search Fandom files for sample items
        r3 = requests.get(
            fandom_api,
            params={
                "action": "query",
                "list": "search",
                "srnamespace": 6,
                "srsearch": "Doomsday OR Boots of Dexterity OR Relentless Blade OR Sparkforged Dagger",
                "srlimit": 15,
                "format": "json",
            },
            headers=UA,
            timeout=20,
        ).json()
        ftitles = [s["title"] for s in r3.get("query", {}).get("search", [])]
        if ftitles:
            r4 = requests.get(
                fandom_api,
                params={
                    "action": "query",
                    "titles": "|".join(ftitles[:15]),
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "format": "json",
                },
                headers=UA,
                timeout=20,
            ).json()
            for page in r4.get("query", {}).get("pages", {}).values():
                ii = (page.get("imageinfo") or [{}])[0]
                if ii.get("url"):
                    report["fandom_item_samples"].append(
                        {
                            "title": page.get("title"),
                            "url": re.sub(r"/scale-to-width-down/\d+", "", ii["url"]),
                            "width": ii.get("width"),
                            "height": ii.get("height"),
                            "mime": ii.get("mime"),
                        }
                    )
    except Exception as e:
        report["fandom_error"] = str(e)

    (OUT / "deep_probe_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    print("\n================ DEEP PROBE SUMMARY ================")
    for rel, info in report["assets"].items():
        print(f"  Asset {rel}: status={info.get('status')} bytes={info.get('bytes')}")
    print("  Supabase key found:", report["supabase_discovery"]["key_found"])
    print("  Auth tables:", report["supabase_discovery"]["auth_tables_mentioned"])
    for k, v in report["supabase_discovery"]["queries"].items():
        print(f"  Supa [{k}]: status={v.get('status')} rows={v.get('row_count')} bytes={v.get('bytes')}")
    print("  Hero portrait comparison (sample):")
    for h in report["hero_image_comparison"]:
        s = h["sources"]
        def fmt(d):
            return f"{d.get('width')}x{d.get('height')}({d.get('format')})" if d and d.get("ok") else "FAIL"
        print(
            f"    {h['id']} ({h['slug']}): "
            f"hok={fmt(s.get('hokfire_jpg'))} | "
            f"camp={fmt(s.get('camp_official'))} | "
            f"gt_head={fmt(s.get('gtimg_head'))} | "
            f"gt_mob={fmt(s.get('gtimg_mobileskin1'))}"
        )
    print("  Item comparison (sample):")
    for it in report["item_image_comparison"][:4]:
        print(
            f"    {it['id']}: hok={it['hokfire_png'].get('width')}x{it['hokfire_png'].get('height')} "
            f"| gt={it['gtimg_jpg'].get('width')}x{it['gtimg_jpg'].get('height')}({it['gtimg_jpg'].get('ok')})"
        )
    print("  Arcana comparison:")
    for ac in report["arcana_image_comparison"]:
        print(
            f"    {ac['id']}: hok={ac['hokfire_png'].get('width')}x{ac['hokfire_png'].get('height')}({ac['hokfire_png'].get('format')}) "
            f"| gt={ac['gtimg_png'].get('width')}x{ac['gtimg_png'].get('height')}({ac['gtimg_png'].get('ok')})"
        )
    print("  Fandom role icon candidates:", len(report["role_icon_candidates"]["fandom"]))
    print("  Fandom item candidates:", len(report["fandom_item_samples"]))
    print("====================================================")


if __name__ == "__main__":
    main()
