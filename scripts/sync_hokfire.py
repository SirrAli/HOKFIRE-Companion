import io
import json
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from PIL import Image

OUT_DIR = Path("hokfire_sync_output")
ICONS_DIR = OUT_DIR / "icons"
for sub in ("heroes", "items", "arcana", "spells", "abilities", "roles"):
    (ICONS_DIR / sub).mkdir(parents=True, exist_ok=True)

HOK_BASE = "https://www.hokfire.com/"
FANDOM_API = "https://honor-of-kings.fandom.com/api.php"
UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}
GTIMG_HDR = {**UA, "Referer": "https://pvp.qq.com/"}

# Renamed items in Patch 12/16 so Fandom Wiki HD icons still match both old & new names
ITEM_ALIASES = {
    "Overlord's Might": ["Siege Breaker"],
    "Daybreaker's Virtue": ["Daybreaker"],
    "Sage's Tome": ["Tome of Wisdom"],
    "Ardent Dominion": ["Ardent Dominator"],
    "Tempest": ["Dreamforged - Tempest", "Dreamforged Tempest"],
    "Enigma - Moon Goddess": ["Moon Goddess"],
    "Haste - Sunpool": ["Sunpool"],
    "Immovable - Sky Dome": ["Sky Dome"],
    "Amble - Winter": ["Winter"],
    "Ravage - Phantom": ["Phantom"],
}

POS_TO_LANE = {0: "clash", 1: "mid", 2: "farm", 3: "jungle", 4: "roam"}
TRANK_TO_TIER = {0: "S", 1: "A", 2: "B", 3: "C"}
LANE_FIX = {172: "farm"}  # Chicha plays Farm Lane
ARC_RANK = {"R": 0, "B": 1, "G": 2}


def norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def slugify(name: str) -> str:
    s = re.sub(r"['’.]+", "", str(name).lower())
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def fetch_text(session: requests.Session, url: str, headers: dict | None = None, timeout: int = 25) -> tuple[int, str]:
    r = session.get(url, headers=headers or UA, timeout=timeout)
    return r.status_code, r.text


def extract_hokfire_js_bundle(session: requests.Session) -> dict:
    """Download HOKFIRE JS data files and evaluate them cleanly in Node.js vm."""
    js_files = [
        "assets/supabase-config.js",
        "assets/stats.js",
        "assets/hero-abilities.js",
        "assets/hero-builds.js",
        "assets/hero-extra.js",
        "assets/data.js",
    ]
    downloaded = {}
    for rel in js_files:
        url = urljoin(HOK_BASE, rel)
        st, txt = fetch_text(session, url)
        print(f"  JS [{st}] {rel} ({len(txt.encode('utf-8'))} bytes)")
        downloaded[rel] = txt if st == 200 else ""

    node_runner = r"""
const fs = require("fs");
const vm = require("vm");

const files = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const sandbox = {
  console,
  URLSearchParams,
  setTimeout,
  clearTimeout,
  atob: (s) => Buffer.from(s, "base64").toString("binary"),
  btoa: (s) => Buffer.from(s, "binary").toString("base64"),
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
const ctx = vm.createContext(sandbox);

const order = [
  "assets/supabase-config.js",
  "assets/stats.js",
  "assets/hero-abilities.js",
  "assets/hero-builds.js",
  "assets/hero-extra.js",
  "assets/data.js",
];

const extraKeysBefore = new Set(Object.keys(sandbox));
let extraExports = {};

for (const name of order) {
  const code = files[name] || "";
  if (!code.trim()) continue;
  if (name === "assets/hero-extra.js") {
    const before = new Set(Object.keys(sandbox));
    vm.runInContext(code, ctx, { filename: name });
    for (const k of Object.keys(sandbox)) {
      if (!before.has(k)) extraExports[k] = sandbox[k];
    }
  } else if (name === "assets/data.js") {
    const wrapped = code + `
;__EXPORT_DATA_JS__ = {
  LANES: typeof LANES !== "undefined" ? LANES : {},
  COMMON_SKILLS: typeof COMMON_SKILLS !== "undefined" ? COMMON_SKILLS : {},
  ITEM_TYPES: typeof ITEM_TYPES !== "undefined" ? ITEM_TYPES : {},
  ITEMS: typeof ITEMS !== "undefined" ? ITEMS : [],
  ITEM_TIERS: typeof ITEM_TIERS !== "undefined" ? ITEM_TIERS : {},
  ITEM_TIER_INFO: typeof ITEM_TIER_INFO !== "undefined" ? ITEM_TIER_INFO : {},
  ITEM_TIER_HIDDEN: typeof ITEM_TIER_HIDDEN !== "undefined" ? Array.from(ITEM_TIER_HIDDEN) : [],
  ITEM_COMPONENTS: typeof ITEM_COMPONENTS !== "undefined" ? Array.from(ITEM_COMPONENTS) : [],
  ARCANA: typeof ARCANA !== "undefined" ? ARCANA : [],
  HEROES: typeof HEROES !== "undefined" ? HEROES : [],
  TIER_INFO: typeof TIER_INFO !== "undefined" ? TIER_INFO : {},
  HERO_ICON: typeof HERO_ICON !== "undefined" ? HERO_ICON : {},
  HERO_FORMS: typeof HERO_FORMS !== "undefined" ? HERO_FORMS : {},
};`;
    vm.runInContext(wrapped, ctx, { filename: name });
  } else {
    vm.runInContext(code, ctx, { filename: name });
  }
}

const out = {
  supabase_url: sandbox.SUPABASE_URL || "",
  supabase_anon_key: sandbox.SUPABASE_ANON_KEY || "",
  hero_stats_meta: sandbox.HERO_STATS_META || {},
  hero_stats: sandbox.HERO_STATS || [],
  hero_abilities: sandbox.HERO_ABILITIES || {},
  hero_roles: sandbox.HERO_ROLES || {},
  hero_builds: sandbox.HERO_BUILDS || {},
  extra_exports: extraExports,
  data_js: sandbox.__EXPORT_DATA_JS__ || {},
};

fs.writeFileSync(process.argv[3], JSON.stringify(out), "utf8");
"""

    with tempfile.TemporaryDirectory() as tmpdir:
        in_p = Path(tmpdir) / "in.json"
        out_p = Path(tmpdir) / "out.json"
        js_p = Path(tmpdir) / "run.js"
        in_p.write_text(json.dumps(downloaded), encoding="utf-8")
        js_p.write_text(node_runner, encoding="utf-8")
        res = subprocess.run(
            ["node", str(js_p), str(in_p), str(out_p)],
            capture_output=True,
            text=True,
            check=True,
        )
        if res.stderr.strip():
            print("  [node stderr]:", res.stderr.strip()[:400])
        return json.loads(out_p.read_text(encoding="utf-8"))


def fetch_supabase_live(session: requests.Session, supa_url: str, supa_key: str) -> dict:
    hdrs = {
        **UA,
        "apikey": supa_key,
        "Authorization": f"Bearer {supa_key}",
    }
    res = {"tiers": {}, "tiers_updated": {}, "guides": [], "patch_notes": []}

    st, txt = fetch_text(session, f"{supa_url}/rest/v1/tiers?select=kind,data,updated_at", headers=hdrs)
    if st == 200:
        for row in json.loads(txt):
            k = row.get("kind")
            if k:
                res["tiers"][k] = row.get("data")
                res["tiers_updated"][k] = row.get("updated_at")

    st, txt = fetch_text(session, f"{supa_url}/rest/v1/guides?select=*", headers=hdrs)
    if st == 200:
        res["guides"] = json.loads(txt)

    st, txt = fetch_text(
        session,
        f"{supa_url}/rest/v1/patch_notes?select=id,title,pub,pic,preview,changes&order=pub.desc&limit=12",
        headers=hdrs,
    )
    if st == 200:
        res["patch_notes"] = json.loads(txt)

    return res


def index_fandom_images(session: requests.Session, max_pages: int = 12) -> dict:
    """Fetch complete Fandom Wiki image catalog via MediaWiki allimages API (~4-6 calls)."""
    all_imgs = []
    aicontinue = None
    for page_idx in range(max_pages):
        params = {
            "action": "query",
            "list": "allimages",
            "ailimit": 500,
            "aiprop": "url|size|mime",
            "format": "json",
        }
        if aicontinue:
            params["aicontinue"] = aicontinue
        try:
            r = session.get(FANDOM_API, params=params, headers=UA, timeout=25)
            data = r.json()
        except Exception as e:
            print(f"  [fandom allimages error page {page_idx}]: {e}")
            break
        batch = data.get("query", {}).get("allimages", [])
        all_imgs.extend(batch)
        aicontinue = (data.get("continue") or {}).get("aicontinue")
        if not aicontinue:
            break

    by_norm_stem = {}
    role_candidates = []
    for im in all_imgs:
        name = im.get("name", "")
        url = im.get("url", "")
        w = im.get("width") or 0
        h = im.get("height") or 0
        mime = (im.get("mime") or "").lower()
        if not url or not w or not h:
            continue
        clean_url = re.sub(r"/scale-to-width-down/\d+", "", url)
        stem = os.path.splitext(name)[0]
        nk = norm_key(stem)
        rec = {
            "name": name,
            "stem": stem,
            "url": clean_url,
            "width": w,
            "height": h,
            "pixels": w * h,
            "mime": mime,
            "is_squareish": abs(w - h) <= max(w, h) * 0.25,
            "is_png_or_webp": ("png" in mime) or ("webp" in mime),
        }
        prev = by_norm_stem.get(nk)
        # Prefer square PNG/WebP with higher resolution
        if not prev or (rec["is_png_or_webp"], rec["is_squareish"], rec["pixels"]) > (
            prev["is_png_or_webp"],
            prev["is_squareish"],
            prev["pixels"],
        ):
            by_norm_stem[nk] = rec

        low = name.lower()
        if any(
            kw in low
            for kw in ("clash", "jungle", "mid", "farm", "roam", "marksman", "fighter", "mage", "assassin", "tank", "support", "lane", "role", "class")
        ) and rec["is_squareish"] and w <= 512:
            role_candidates.append(rec)

    print(f"  Indexed {len(all_imgs)} Fandom Wiki images ({len(by_norm_stem)} unique normalized names)")
    return {"total": len(all_imgs), "by_norm": by_norm_stem, "role_candidates": role_candidates}


def find_fandom_item_icon(item_name: str, fandom_by_norm: dict) -> dict | None:
    names_to_try = [item_name] + ITEM_ALIASES.get(item_name, [])
    candidates = []
    for nm in names_to_try:
        base = norm_key(nm)
        for key in (base, base + "icon", "item" + base, base + "item", base + "hok"):
            rec = fandom_by_norm.get(key)
            if rec and rec["is_squareish"] and rec["is_png_or_webp"] and 64 < rec["width"] <= 512:
                candidates.append(rec)
    if not candidates:
        return None
    candidates.sort(key=lambda r: r["pixels"], reverse=True)
    return candidates[0]


def find_fandom_hero_icon(hero_name: str, fandom_by_norm: dict) -> dict | None:
    base = norm_key(hero_name)
    candidates = []
    for key in (base + "icon", base + "avatar", base + "head", base):
        rec = fandom_by_norm.get(key)
        if rec and rec["is_squareish"] and rec["is_png_or_webp"] and 90 <= rec["width"] <= 512:
            # Avoid accidentally matching splash art if exact base name
            if key == base and rec["width"] > 300:
                continue
            candidates.append(rec)
    if not candidates:
        return None
    candidates.sort(key=lambda r: r["pixels"], reverse=True)
    return candidates[0]


def find_fandom_role_icon(role_key: str, fandom_by_norm: dict) -> dict | None:
    aliases = {
        "clash": ["clashlane", "clash", "clashlaneicon", "clashicon", "roleclash", "laneclash"],
        "jungle": ["jungle", "jungling", "jungler", "jungleicon", "junglingicon", "rolejungle", "lanejungle"],
        "mid": ["midlane", "mid", "midlaneicon", "midicon", "rolemid", "lanemid"],
        "farm": ["farmlane", "farm", "farmlaneicon", "farmicon", "rolefarm", "lanefarm"],
        "roam": ["roam", "roaming", "roamicon", "roamingicon", "roleroam", "laneroam"],
        "marksman": ["marksmanicon", "marksman", "rolemarksman", "classmarksman"],
        "fighter": ["fightericon", "fighter", "rolefighter", "classfighter"],
        "mage": ["mageicon", "mage", "rolemage", "classmage"],
        "assassin": ["assassinicon", "assassin", "roleassassin", "classassassin"],
        "tank": ["tankicon", "tank", "roletank", "classtank"],
        "support": ["supporticon", "support", "rolesupport", "classsupport"],
    }
    candidates = []
    for key in aliases.get(role_key, [role_key]):
        rec = fandom_by_norm.get(key)
        if rec and rec["is_squareish"] and rec["is_png_or_webp"] and 48 < rec["width"] <= 512:
            candidates.append(rec)
    if not candidates:
        return None
    candidates.sort(key=lambda r: r["pixels"], reverse=True)
    return candidates[0]


def download_best_lossless_png(
    sources: list[tuple[str, str, dict | None]],
    dest_path: Path,
    pick_highest_res: bool = True,
    preserve_alpha: bool = True,
) -> dict:
    """
    Download from candidate (source_label, url, headers) tuples.
    If pick_highest_res=True, evaluates candidates and keeps the highest-resolution valid image.
    Saves strictly as lossless PNG with zero downscaling.
    """
    best = None
    errors = []

    for label, url, hdrs in sources:
        if not url:
            continue
        try:
            r = requests.get(url, headers=hdrs or UA, timeout=20)
            if r.status_code != 200 or not r.content:
                errors.append(f"{label}:HTTP_{r.status_code}")
                continue
            img = Image.open(io.BytesIO(r.content))
            img.load()
            w, h = img.size
            orig_fmt = img.format or "UNKNOWN"
            # Score: pixel count primary, PNG/WEBP over JPEG secondary
            is_lossless_src = 1 if orig_fmt.upper() in ("PNG", "WEBP") else 0
            score = (w * h, is_lossless_src, len(r.content))
            cand = {
                "label": label,
                "url": url,
                "img": img,
                "width": w,
                "height": h,
                "orig_format": orig_fmt,
                "orig_mode": img.mode,
                "score": score,
            }
            if best is None or cand["score"] > best["score"]:
                best = cand
            if not pick_highest_res:
                break
            # Fast-path: if we already got >= 136x136 lossless PNG, no need to probe smaller fallbacks
            if w >= 136 and h >= 136 and is_lossless_src:
                break
        except Exception as e:
            errors.append(f"{label}:{type(e).__name__}")

    if not best:
        return {"ok": False, "path": str(dest_path.relative_to(OUT_DIR)), "errors": errors}

    img = best["img"]
    if preserve_alpha:
        if img.mode != "RGBA":
            img = img.convert("RGBA")
    else:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            img = img.convert("RGBA")
        elif img.mode != "RGB":
            img = img.convert("RGB")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest_path, format="PNG", compress_level=6)
    size_bytes = dest_path.stat().st_size

    return {
        "ok": True,
        "path": str(dest_path.relative_to(OUT_DIR)).replace("\\", "/"),
        "source": best["label"],
        "url": best["url"],
        "width": best["width"],
        "height": best["height"],
        "orig_format": best["orig_format"],
        "saved_mode": img.mode,
        "bytes": size_bytes,
    }


def normalize_arcana_list(names: list, quantities: list | None, arcana_by_name: dict) -> list[dict]:
    """Resolve canonical Arcana id/color/desc and compute exact quantities (10 per color)."""
    entries = []
    qtys = quantities if isinstance(quantities, list) else []
    for idx, item in enumerate(names or []):
        nm = item["name"] if isinstance(item, dict) else str(item)
        canon = arcana_by_name.get(nm)
        if not canon:
            continue
        raw_q = qtys[idx] if idx < len(qtys) else (item.get("qty", 0) if isinstance(item, dict) else 0)
        try:
            q = int(raw_q or 0)
        except Exception:
            q = 0
        entries.append(
            {
                "name": canon["name"],
                "id": canon["id"],
                "color": canon["c"],
                "qty": q,
                "desc": canon.get("desc", ""),
            }
        )

    # Auto-fill 0 quantities per color group so each color sums to 10
    for color in ("R", "B", "G"):
        grp = [e for e in entries if e["color"] == color]
        if not grp:
            continue
        zeros = [e for e in grp if e["qty"] <= 0]
        if zeros:
            used = sum(e["qty"] for e in grp if e["qty"] > 0)
            rem = max(0, 10 - used)
            if rem > 0:
                base_q, extra = divmod(rem, len(zeros))
                for i, e in enumerate(zeros):
                    e["qty"] = base_q + (1 if i < extra else 0)

    entries.sort(key=lambda e: ARC_RANK.get(e["color"], 9))
    return entries


def split_lines(val) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [ln.strip(" -•\t") for ln in val.splitlines() if ln.strip()]
    return []


def build_official_guide_obj(g_row: dict, arcana_by_name: dict) -> dict:
    d = g_row.get("data") or {}
    raw_start = d.get("s")
    if isinstance(raw_start, list):
        start_items = [
            x if isinstance(x, dict) else {"name": str(x), "note": ""}
            for x in raw_start
            if x
        ]
    elif isinstance(raw_start, str) and raw_start.strip():
        start_items = [{"name": raw_start.strip(), "note": ""}]
    else:
        start_items = []

    sit = []
    for row in d.get("t") or []:
        if isinstance(row, list) and len(row) >= 3:
            sit.append({"from": row[0], "to": row[1], "vs": row[2]})
        elif isinstance(row, dict):
            sit.append(row)

    so = d.get("so") or {}
    return {
        "lane": g_row.get("lane") or d.get("l") or "",
        "official": True,
        "updated_at": g_row.get("updated_at"),
        "difficulty": d.get("d") or 2,
        "startItems": start_items,
        "coreItems": d.get("c") or [],
        "boots": d.get("b") or "",
        "fullBuild": d.get("f") or [],
        "situational": sit,
        "arcana": normalize_arcana_list(d.get("a") or [], d.get("an") or [], arcana_by_name),
        "commonSkill": d.get("k") or "",
        "skillOrder": {
            "priority": so.get("priority", ""),
            "grid": so.get("grid") or [],
        },
        "pros": split_lines(d.get("pr")),
        "cons": split_lines(d.get("wk")),
        "counters": {
            "strongAgainst": d.get("sa") or [],
            "weakAgainst": d.get("wa") or [],
            "synergies": d.get("syn") or [],
        },
        "playstyle": d.get("bd") or "",
    }


def main():
    session = requests.Session()

    print("[1/5] Extracting HOKFIRE JS data via Node.js...")
    js_bundle = extract_hokfire_js_bundle(session)
    data_js = js_bundle["data_js"]
    supa_url = (js_bundle["supabase_url"] or "https://dvdzmjovcpdofvhspoay.supabase.co").rstrip("/")
    supa_key = js_bundle["supabase_anon_key"] or ""
    supa_storage = f"{supa_url}/storage/v1/object/public/hero-img"

    print("[2/5] Fetching live Supabase tables (tiers, herostats, guides, patch_notes)...")
    supa_live = fetch_supabase_live(session, supa_url, supa_key)
    live_item_tiers = supa_live["tiers"].get("items") or {}
    live_hero_tiers = supa_live["tiers"].get("heroes") or {}
    live_herostats = supa_live["tiers"].get("herostats") or {}
    live_stats_list = live_herostats.get("list") or []
    live_prev_list = live_herostats.get("prev") or []
    live_stats_meta = live_herostats.get("meta") or {}

    live_stats_by_id = {int(s["id"]): s for s in live_stats_list if s.get("id") is not None}
    live_prev_by_id = {int(s["id"]): s for s in live_prev_list if s.get("id") is not None}

    guides_by_slug = {}
    for g in supa_live["guides"]:
        slug = g.get("hero_slug")
        if slug:
            guides_by_slug.setdefault(slug, []).append(g)

    print(
        f"  Live stats: {len(live_stats_by_id)} heroes (updated {live_stats_meta.get('updated')}) | "
        f"Official guides: {len(supa_live['guides'])} | Hero tiers: {len(live_hero_tiers)}"
    )

    print("[3/5] Indexing Honor of Kings Fandom Wiki for Max-HD icons...")
    fandom = index_fandom_images(session)
    fandom_by_norm = fandom["by_norm"]

    # Build Items, Arcana, Spells catalogues
    items_raw = data_js.get("ITEMS") or []
    item_tiers_default = data_js.get("ITEM_TIERS") or {}
    item_components = set(data_js.get("ITEM_COMPONENTS") or [])
    item_tier_hidden = set(data_js.get("ITEM_TIER_HIDDEN") or [])

    items_out = []
    seen_item_ids = set()
    for it in items_raw:
        iid = int(it["id"])
        if iid in seen_item_ids:
            continue
        seen_item_ids.add(iid)
        name = it["name"]
        cost = it.get("cost")
        completed = (cost >= 1500) if cost is not None else (name not in item_components)
        tier = live_item_tiers.get(str(iid)) or item_tiers_default.get(name) or "C"
        items_out.append(
            {
                "id": iid,
                "name": name,
                "type": it.get("type", "Attack"),
                "cost": cost,
                "desc": it.get("desc", ""),
                "tier": tier,
                "completed": completed,
                "tier_list_eligible": completed and it.get("type") not in ("Jungle", "Support") and name not in item_tier_hidden,
                "icon": f"icons/items/item_{iid}.png",
            }
        )
    items_out.sort(key=lambda x: (x["type"], x["name"]))

    arcana_raw = data_js.get("ARCANA") or []
    arcana_out = []
    arcana_by_name = {}
    for a in arcana_raw:
        entry = {
            "id": int(a["id"]),
            "name": a["name"],
            "color": a["c"],
            "desc": a.get("desc", ""),
            "icon": f"icons/arcana/arcana_{int(a['id'])}.png",
        }
        arcana_out.append(entry)
        arcana_by_name[a["name"]] = a

    common_skills_raw = data_js.get("COMMON_SKILLS") or {}
    spells_out = []
    for sp_name, sp_desc in common_skills_raw.items():
        sp_slug = sp_name.lower()
        spells_out.append(
            {
                "name": sp_name,
                "slug": sp_slug,
                "desc": sp_desc,
                "icon": f"icons/spells/spell_{sp_slug}.png",
            }
        )

    # Build Heroes roster (merge JS data.js + live herostats + official Supabase guides)
    heroes_js = data_js.get("HEROES") or []
    hero_forms = data_js.get("HERO_FORMS") or {}
    hero_icon_fallback_map = data_js.get("HERO_ICON") or {}
    hero_abilities_map = js_bundle.get("hero_abilities") or {}
    hero_roles_map = js_bundle.get("hero_roles") or {}

    heroes_by_id = {}
    for h in heroes_js:
        if h.get("cdnId") is not None:
            heroes_by_id[int(h["cdnId"])] = h

    # Add any brand-new heroes present in live herostats that aren't in data.js yet
    for hid, st in live_stats_by_id.items():
        if hid not in heroes_by_id:
            lane = LANE_FIX.get(hid) or POS_TO_LANE.get(st.get("position"), "clash")
            heroes_by_id[hid] = {
                "slug": slugify(st["name"]),
                "cdnId": hid,
                "name": st["name"],
                "title": "",
                "lane": lane,
                "lanes": [lane],
                "role": hero_roles_map.get(str(hid), ""),
                "difficulty": 1,
                "color": ["#2a3a5c", "#1b2740"],
                "tier": TRANK_TO_TIER.get(st.get("tRank"), "B"),
                "abilities": hero_abilities_map.get(str(hid), []),
            }

    heroes_out = []
    for hid, h in sorted(heroes_by_id.items(), key=lambda kv: kv[1]["name"]):
        slug = h["slug"]
        st = live_stats_by_id.get(hid) or {}
        pv = live_prev_by_id.get(hid) or {}

        # Base lane & multi-lane list
        base_lane = LANE_FIX.get(hid) or h.get("lane") or POS_TO_LANE.get(st.get("position"), "clash")
        tier_map = live_hero_tiers.get(slug) or {}
        official_rows = guides_by_slug.get(slug) or []

        lanes_ordered = []
        for ln in [base_lane] + (h.get("lanes") or []) + [r.get("lane") for r in official_rows] + list(tier_map.keys()):
            if ln and ln not in lanes_ordered:
                lanes_ordered.append(ln)

        # Primary tier (published tier list takes priority, matching HOKFIRE home page)
        guided_lanes = [r.get("lane") for r in official_rows if r.get("lane")]
        disp_lanes = guided_lanes if guided_lanes else lanes_ordered
        tier_lane = base_lane if base_lane in disp_lanes else disp_lanes[0]
        primary_tier = tier_map.get(tier_lane) or (next(iter(tier_map.values())) if tier_map else None) or h.get("tier") or TRANK_TO_TIER.get(st.get("tRank"), "B")

        # Default/placeholder build from data.js + hero-builds.js
        builds_by_lane = {}
        if h.get("fullBuild"):
            builds_by_lane[base_lane] = {
                "lane": base_lane,
                "official": bool(h.get("official")),
                "placeholder": bool(h.get("placeholder")),
                "difficulty": h.get("difficulty") or 2,
                "startItems": h.get("startItems") or [],
                "coreItems": h.get("coreItems") or [],
                "boots": h.get("boots") or "",
                "fullBuild": h.get("fullBuild") or [],
                "situational": h.get("situational") or [],
                "arcana": normalize_arcana_list(h.get("arcana") or [], None, arcana_by_name),
                "commonSkill": h.get("commonSkill") or "",
                "skillOrder": h.get("skillOrder") or {"priority": "", "grid": []},
                "pros": split_lines(h.get("pros")),
                "cons": split_lines(h.get("cons")),
                "counters": {
                    "strongAgainst": (h.get("counters") or {}).get("strongAgainst") or [],
                    "weakAgainst": (h.get("counters") or {}).get("weakAgainst") or [],
                    "synergies": (h.get("counters") or {}).get("synergizes") or [],
                },
                "playstyle": h.get("playstyle") or "",
            }

        # Overlay official published Supabase guides
        for g_row in official_rows:
            g_lane = g_row.get("lane") or base_lane
            builds_by_lane[g_lane] = build_official_guide_obj(g_row, arcana_by_name)

        # Abilities with local icon paths
        abilities_out = []
        for idx, ab in enumerate(h.get("abilities") or []):
            ab_idx = ab.get("idx", idx)
            abilities_out.append(
                {
                    "key": ab.get("key") or ("P" if idx == 0 else ("U" if idx == 3 else str(idx))),
                    "idx": ab_idx,
                    "type": ab.get("type") or "",
                    "name": ab.get("name") or "",
                    "desc": ab.get("desc") or "",
                    "icon": f"icons/abilities/ability_{hid}_{ab_idx}.png",
                }
            )

        # Stats block
        win_rate = st.get("winRate")
        prev_win = pv.get("winRate")
        stats_block = {
            "winRate": round(win_rate * 100, 2) if win_rate is not None else None,
            "winRateDelta": round((win_rate - prev_win) * 100, 2) if (win_rate is not None and prev_win is not None) else None,
            "pickRate": round(st["showRate"] * 100, 2) if st.get("showRate") is not None else None,
            "banRate": round(st["banRate"] * 100, 2) if st.get("banRate") is not None else None,
            "avgKills": st.get("killNum"),
            "avgDamage": st.get("output"),
            "earlyWin": round(st["beginPhase"] * 100, 2) if st.get("beginPhase") is not None else None,
            "midWin": round(st["midPhase"] * 100, 2) if st.get("midPhase") is not None else None,
            "lateWin": round(st["endPhase"] * 100, 2) if st.get("endPhase") is not None else None,
        }

        heroes_out.append(
            {
                "id": hid,
                "slug": slug,
                "name": h["name"],
                "title": h.get("title") or "",
                "role": hero_roles_map.get(str(hid)) or h.get("role") or "",
                "primary_lane": base_lane,
                "lanes": lanes_ordered,
                "tier": primary_tier,
                "tiers_by_lane": tier_map,
                "color": h.get("color") or ["#2a3a5c", "#1b2740"],
                "has_official_guide": len(official_rows) > 0,
                "official_guide_lanes": guided_lanes,
                "stats": stats_block,
                "builds": builds_by_lane,
                "abilities": abilities_out,
                "forms": hero_forms.get(str(hid)),
                "icon": f"icons/heroes/hero_{slug}.png",
                "_camp_icon": st.get("icon") or hero_icon_fallback_map.get(str(hid)) or "",
            }
        )

    # 4) Download ALL Icons in Maximum Available Quality (Lossless PNG)
    print("[4/5] Downloading ALL icons in maximum available resolution (multi-threaded)...")
    tasks = []  # (category, key, sources, dest_path, pick_highest_res, preserve_alpha)

    # 4a) Heroes
    for h in heroes_out:
        hid = h["id"]
        slug = h["slug"]
        srcs = []
        if h["_camp_icon"]:
            srcs.append(("camp_official", h["_camp_icon"], UA))
        f_rec = find_fandom_hero_icon(h["name"], fandom_by_norm)
        if f_rec:
            srcs.append(("fandom_wiki", f_rec["url"], UA))
        srcs.append(("hokfire_supa", f"{supa_storage}/heroes/{hid}.jpg", UA))
        srcs.append(("gtimg_head", f"https://game.gtimg.cn/images/yxzj/img201606/heroimg/{hid}/{hid}.jpg", GTIMG_HDR))
        tasks.append(("heroes", slug, srcs, ICONS_DIR / "heroes" / f"hero_{slug}.png", True, False))

    # 4b) Items
    for it in items_out:
        iid = it["id"]
        srcs = []
        f_rec = find_fandom_item_icon(it["name"], fandom_by_norm)
        if f_rec:
            srcs.append(("fandom_wiki", f_rec["url"], UA))
        srcs.append(("hokfire_supa", f"{supa_storage}/items/{iid}.png", UA))
        tasks.append(("items", str(iid), srcs, ICONS_DIR / "items" / f"item_{iid}.png", True, True))

    # 4c) Arcana (HOKFIRE is 128x128 RGBA PNG - highest quality)
    for a in arcana_out:
        aid = a["id"]
        srcs = [
            ("hokfire_supa", f"{supa_storage}/arcana/{aid}.png", UA),
            ("gtimg_arcana", f"https://game.gtimg.cn/images/yxzj/img201606/mingwen/{aid}.png", GTIMG_HDR),
        ]
        tasks.append(("arcana", str(aid), srcs, ICONS_DIR / "arcana" / f"arcana_{aid}.png", False, True))

    # 4d) Common Skills / Spells (HOKFIRE is 128x128 RGBA WebP -> saved as lossless PNG)
    for sp in spells_out:
        sp_slug = sp["slug"]
        srcs = [
            ("hokfire_supa", f"{supa_storage}/skills/{sp_slug}.png", UA),
            ("hokfire_static", f"{HOK_BASE}assets/img/skills/{sp_slug}.png", UA),
        ]
        tasks.append(("spells", sp_slug, srcs, ICONS_DIR / "spells" / f"spell_{sp_slug}.png", False, True))

    # 4e) Abilities (+ Multi-Form icons for Li Xin & Chicha)
    for h in heroes_out:
        hid = h["id"]
        for ab in h["abilities"]:
            idx = ab["idx"]
            srcs = [
                ("hokfire_supa", f"{supa_storage}/abilities/{hid}-{idx}.png", UA),
                ("camp_skill", f"https://camp.honorofkings.com/Global/Common/UGUI/SystemRes/902_HeroSkillIcon/{hid}{idx}0.png", UA),
                ("gtimg_skill", f"https://game.gtimg.cn/images/yxzj/img201606/heroimg/{hid}/{hid}{idx}0.png", GTIMG_HDR),
            ]
            tasks.append(("abilities", f"{hid}_{idx}", srcs, ICONS_DIR / "abilities" / f"ability_{hid}_{idx}.png", False, True))

        if h.get("forms"):
            for fm in h["forms"].get("forms") or []:
                code = fm.get("code")
                if not code:
                    continue
                for idx in range(len(h["abilities"])):
                    srcs = [("hokfire_supa", f"{supa_storage}/abilities/{hid}-{idx}{code}.png", UA)]
                    tasks.append(
                        ("abilities_forms", f"{hid}_{idx}{code}", srcs, ICONS_DIR / "abilities" / f"ability_{hid}_{idx}{code}.png", False, True)
                    )

    # 4f) Roles & Lanes
    role_keys = ["clash", "jungle", "mid", "farm", "roam", "marksman", "fighter", "mage", "assassin", "tank", "support"]
    for rk in role_keys:
        srcs = []
        f_rec = find_fandom_role_icon(rk, fandom_by_norm)
        if f_rec:
            srcs.append(("fandom_wiki", f_rec["url"], UA))
        srcs.append(("hokfire_static", f"{HOK_BASE}assets/img/roles/{rk}.png", UA))
        tasks.append(("roles", rk, srcs, ICONS_DIR / "roles" / f"role_{rk}.png", True, True))

    print(f"  Total icon jobs queued: {len(tasks)}")
    icon_results = {cat: {} for cat in ("heroes", "items", "arcana", "spells", "abilities", "abilities_forms", "roles")}

    with ThreadPoolExecutor(max_workers=12) as pool:
        fut_map = {
            pool.submit(download_best_lossless_png, srcs, dest, hi_res, alpha): (cat, key)
            for (cat, key, srcs, dest, hi_res, alpha) in tasks
        }
        done = 0
        for fut in as_completed(fut_map):
            cat, key = fut_map[fut]
            icon_results[cat][key] = fut.result()
            done += 1
            if done % 100 == 0 or done == len(tasks):
                print(f"  Progress: {done}/{len(tasks)} icons processed")

    # Attach clean icon metadata and drop temporary helper keys
    for h in heroes_out:
        h.pop("_camp_icon", None)
        res = icon_results["heroes"].get(h["slug"], {})
        h["icon_res"] = f"{res.get('width', 0)}x{res.get('height', 0)}" if res.get("ok") else None

    for it in items_out:
        res = icon_results["items"].get(str(it["id"]), {})
        it["icon_res"] = f"{res.get('width', 0)}x{res.get('height', 0)}" if res.get("ok") else None

    # 5) Write master_hok.json & sync_report.json
    print("[5/5] Writing master_hok.json and sync_report.json...")
    master = {
        "meta": {
            "app": "HOKFIRE Companion",
            "source": "hokfire.com + Honor of Kings Camp + Fandom Wiki HD",
            "synced_at": datetime.now(timezone.utc).isoformat(),
            "stats_updated": live_stats_meta.get("updated"),
            "stats_bracket": live_stats_meta.get("bracket", "Diamond and above"),
            "tiers_updated": supa_live["tiers_updated"],
            "counts": {
                "heroes": len(heroes_out),
                "heroes_with_official_guides": sum(1 for h in heroes_out if h["has_official_guide"]),
                "heroes_with_any_build": sum(1 for h in heroes_out if h["builds"]),
                "items": len(items_out),
                "arcana": len(arcana_out),
                "spells": len(spells_out),
            },
            "theme": {
                "bg": "#0b1120",
                "bg2": "#121a2e",
                "bg3": "#1b2540",
                "line": "#2b3a5a",
                "gold": "#f1c75e",
                "gold2": "#c99a36",
                "fire": "#ee6a2c",
                "blue": "#3aa6e0",
                "crimson": "#d63d3d",
                "green": "#46c08a",
            },
        },
        "lanes": data_js.get("LANES") or {},
        "tier_info": data_js.get("TIER_INFO") or {},
        "item_tier_info": data_js.get("ITEM_TIER_INFO") or {},
        "item_types": data_js.get("ITEM_TYPES") or {},
        "common_skills": spells_out,
        "items": items_out,
        "arcana": arcana_out,
        "heroes": heroes_out,
        "patch_notes": supa_live["patch_notes"],
    }

    (OUT_DIR / "master_hok.json").write_text(
        json.dumps(master, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    # Build concise resolution & coverage report
    summary = {}
    for cat, mapping in icon_results.items():
        ok_items = [v for v in mapping.values() if v.get("ok")]
        failed = {k: v.get("errors") for k, v in mapping.items() if not v.get("ok")}
        res_hist = {}
        src_hist = {}
        total_bytes = 0
        for v in ok_items:
            rk = f"{v['width']}x{v['height']}"
            res_hist[rk] = res_hist.get(rk, 0) + 1
            src_hist[v["source"]] = src_hist.get(v["source"], 0) + 1
            total_bytes += v.get("bytes", 0)
        summary[cat] = {
            "total": len(mapping),
            "ok": len(ok_items),
            "failed_count": len(failed),
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "by_source": src_hist,
            "by_resolution": res_hist,
            "failed_keys": list(failed.keys())[:30],
        }

    report = {
        "meta": master["meta"],
        "extra_js_globals_found": list((js_bundle.get("extra_exports") or {}).keys()),
        "fandom_indexed_images": fandom["total"],
        "fandom_role_candidates_sample": [
            {"name": r["name"], "res": f"{r['width']}x{r['height']}", "url": r["url"]}
            for r in fandom["role_candidates"][:40]
        ],
        "icons_summary": summary,
        "heroes_missing_build": [h["slug"] for h in heroes_out if not h["builds"]],
        "sample_hero_official": next((h for h in heroes_out if h["slug"] == "chicha"), heroes_out[0] if heroes_out else None),
        "sample_hero_auto": next((h for h in heroes_out if not h["has_official_guide"] and h["builds"]), None),
    }

    (OUT_DIR / "sync_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    print("\n================ HOKFIRE FULL SYNC SUMMARY ================")
    print(f"Heroes: {len(heroes_out)} | With builds: {master['meta']['counts']['heroes_with_any_build']} | Official guides: {master['meta']['counts']['heroes_with_official_guides']}")
    print(f"Items: {len(items_out)} | Arcana: {len(arcana_out)} | Spells: {len(spells_out)}")
    for cat, st_info in summary.items():
        print(
            f"  [{cat}] {st_info['ok']}/{st_info['total']} OK "
            f"({st_info['total_mb']} MB) | sources={st_info['by_source']} | res={st_info['by_resolution']}"
        )
    if report["heroes_missing_build"]:
        print("  Heroes missing build:", report["heroes_missing_build"])
    print("===========================================================")


if __name__ == "__main__":
    main()
