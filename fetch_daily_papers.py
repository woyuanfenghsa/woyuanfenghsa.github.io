#!/usr/bin/env python3
from __future__ import annotations

"""
Daily arXiv Paper Radar for Zhewei Liu (刘哲维)
------------------------------------------------
Dual-source, zero-lag daily arXiv paper fetcher & project-relevance scorer:
1. Official zero-lag daily listings (`arxiv.org/list/cs.CV/new`, `cs.GR/new`)
   - Captures EVERY new + cross-listed paper the moment arXiv announces it
   - Uses arXiv's official announcement date so Monday releases show up under Monday
2. Broad + targeted arXiv Atom API queries (`export.arxiv.org/api/query`)
   - Ensures multi-day backfill and coverage across cs.CV, cs.GR, cs.LG, eess.IV
   - Retries on empty responses or transient network errors

Only updates daily-papers.js when new papers or meaningful data changes occur
(no noisy empty commits on weekends / US holidays when arXiv does not publish).
Uses Python 3 standard library only.
"""

import datetime
import html as html_lib
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
OUTPUT_FILE = ROOT_DIR / "daily-papers.js"
MAX_DAYS_TO_KEEP = 60
MAX_PAPERS_PER_DAY = 45
MIN_SCORE_THRESHOLD = 28

USER_AGENT = "ZheweiPaperRadar/2.0 (https://woyuanfenghsa.github.io; automated daily arXiv digest)"

NEW_LIST_CATEGORIES = ["cs.CV", "cs.GR"]

# Broad + focused arXiv API queries for multi-day coverage & backfill
ARXIV_QUERIES = [
    {
        "name": "cv_recent_broad",
        "query": "cat:cs.CV",
        "max_results": 220,
    },
    {
        "name": "core_paradigms",
        "query": (
            '(cat:cs.CV OR cat:cs.LG) AND ('
            'ti:diffusion OR ti:"flow matching" OR ti:rectified OR ti:distillation '
            'OR ti:GRPO OR ti:DPO OR ti:RLHF OR ti:"few-step" OR ti:consistency '
            'OR ti:DiT OR ti:VAE OR abs:"few-step" OR abs:"flow matching" '
            'OR abs:"step distillation" OR abs:"distribution matching distillation")'
        ),
        "max_results": 180,
    },
    {
        "name": "restoration_lighting_color",
        "query": (
            '(cat:cs.CV OR cat:cs.GR OR cat:eess.IV) AND ('
            'relighting OR relightable OR "light control" OR "lighting control" '
            'OR "color transfer" OR "color grading" OR "tone mapping" OR "color harmonization" '
            'OR "image restoration" OR "video restoration" OR "super-resolution" '
            'OR "super resolution" OR deblurring OR "low-light" OR "shadow generation" OR "shadow removal")'
        ),
        "max_results": 150,
    },
    {
        "name": "expression_portrait_video",
        "query": (
            '(cat:cs.CV OR cat:cs.GR) AND ('
            '"facial expression" OR "expression editing" OR "portrait animation" '
            'OR "talking head" OR "face reenactment" OR "portrait relighting" '
            'OR "head avatar" OR "video diffusion" OR "video generation" OR "video editing")'
        ),
        "max_results": 150,
    },
]

# ---------- Relevance Scoring Rules ----------

VISUAL_CONTEXT_GUARD = re.compile(
    r"\b("
    r"image|images|video|videos|visual|vision|photo|photographic|portrait|portraits|"
    r"face|faces|facial|head avatar|talking head|relight|relighting|relightable|"
    r"illumination|lighting|shadow|shading|color transfer|color grading|tone mapping|"
    r"colorization|harmonization|super[- ]resolution|image restoration|video restoration|"
    r"deblurring|dehazing|deraining|inpainting|low[- ]light|upscaling|texture|"
    r"text[- ]to[- ]image|text[- ]to[- ]video|image[- ]to[- ]video|t2i|t2v|i2v|v2v|"
    r"pixel[- ]space|video vae|image tokenizer|video tokenizer|frame interpolation|"
    r"flux|sdxl|sd3|wan2|sora|qwen[- ]image|diffusion transformer|dit|mmdit"
    r")\b",
    re.I,
)

HARD_EXCLUDE = re.compile(
    r"\b("
    r"text[- ]to[- ]speech|\btts\b|speech synthesis|voice cloning|audio generation|"
    r"embodied|robotic manipulation|robot policy|vision[- ]language[- ]action|\bvla\b|quadruped|humanoid|"
    r"autonomous driving|self[- ]driving|occupancy prediction|lidar|bevfusion|"
    r"mri|ct scan|ultrasound|radiology|pathology|histopathology|x[- ]ray|fundus|retinal|endoscopy|ecg|eeg|"
    r"protein|molecule|molecular|drug discovery|crystal|materials|seismic|sar image|"
    r"hyperspectral|remote sensing|satellite|infrared and visible|thermal image|"
    r"mathematical reasoning|code generation|sql generation|large language models?"
    r")\b",
    re.I,
)

CORE_RULES = [
    {
        "tag": "少步蒸馏",
        "weight": 44,
        "title_bonus": 12,
        "patterns": [
            r"\bfew[- ]step\b",
            r"\bone[- ]step\b",
            r"\b1[- ]step\b",
            r"\b4[- ]step\b",
            r"\bstep distillation\b",
            r"\bconsistency (model|distillation|trajectory)\b",
            r"\bdistribution matching distillation\b",
            r"\bdmd2?\b",
            r"\bmean ?flow\b",
            r"\bshortcut model",
            r"\bflow[- ]?map\b",
            r"\btrajectory distillation\b",
            r"\bprogressive distillation\b",
            r"\badversarial (diffusion )?distillation\b",
            r"\bscore distillation\b",
            r"\bon[- ]policy distillation\b",
            r"\bself[- ]forcing\b|\bmass forcing\b|\bdraft forcing\b",
            r"\b(diffusion|video|image) distillation\b",
            r"\bdistill(ed|ing|ation)?\b.{0,30}\b(diffusion|flow|generator|video|image)\b",
            r"\b(diffusion|flow|generator|video|image)\b.{0,30}\bdistill(ed|ing|ation)\b",
            r"\bfast sampling\b|\baccelerat(ed|ing|ion)\b.{0,25}\b(diffusion|flow|sampling)\b",
        ],
    },
    {
        "tag": "强化学习",
        "weight": 44,
        "title_bonus": 12,
        "patterns": [
            r"\bgrpo\b",
            r"\bflow[- ]?grpo\b",
            r"\bdancegrpo\b",
            r"\bdpo\b",
            r"\bdiffusion[- ]?dpo\b",
            r"\brlhf\b",
            r"\bppo\b",
            r"\breinforcement learning\b",
            r"\bpost[- ]training\b.{0,30}\b(diffusion|flow|video|image|generat)",
            r"\b(diffusion|flow|video|image|generat).{0,30}\bpost[- ]training\b",
            r"\breward model",
            r"\breward (learning|finetuning|fine[- ]tuning|optimization|shaping)\b",
            r"\bpreference (optimization|alignment|tuning|learning)\b",
            r"\bpolicy gradient\b",
            r"\badvantage[- ]weighted\b",
            r"\bdiffusionnft\b",
            r"\badjoint matching\b",
            r"\breward[- ](guided|aligned|feedback|driven|finetun|adversarial)",
            r"\btest[- ]time scaling\b.{0,30}\b(diffusion|flow|video|image|generat)",
            r"\bhuman preference\b.{0,30}\b(diffusion|flow|video|image|generat)",
        ],
    },
    {
        "tag": "训练范式",
        "weight": 38,
        "title_bonus": 10,
        "patterns": [
            r"\bflow matching\b",
            r"\brectified flow\b",
            r"\bdiffusion transformer\b|\bmmdit\b",
            r"\btraining paradigm\b|\btraining[- ]free\b.{0,20}\b(diffusion|flow)",
            r"\brepresentation alignment\b|\brepa\b",
            r"\bnoise schedul",
            r"\bpixel[- ]space diffusion\b|\bpixel diffusion\b",
            r"\bvideo vae\b|\bcausal vae\b|\bimage tokenizer\b|\bvideo tokenizer\b|\bstreaming.{0,15}vae\b",
            r"\bclassifier[- ]free guidance\b|\bcfg[- ]free\b|\bguidance[- ]free\b",
            r"\bvelocity prediction\b|\bx[- ]prediction\b|\bv[- ]prediction\b",
            r"\bscaling law.{0,30}\b(diffusion|flow|video|image|generat)",
            r"\bunified (image|visual|multimodal|video) (generation|understanding)",
            r"\bdiscrete diffusion\b.{0,25}\b(image|video|visual)",
            r"\bmasked (image|video) (modeling|generation)\b",
            r"\bautoregressive (image|video) generation\b",
            r"\bdiffusion forcing\b",
        ],
    },
]

DOMAIN_RULES = [
    {
        "tag": "打光与光影",
        "weight": 44,
        "title_bonus": 12,
        "patterns": [
            r"\brelight(ing|able|ed)?\b",
            r"\blighting (control|editing|transfer|synthesis|estimation|generation)\b",
            r"\blight (control|editing|transfer|transport|direction|source)\b",
            r"\billumination (control|editing|transfer|harmonization|estimation|learning)\b",
            r"\bshadow (generation|synthesis|removal|editing|casting|harmonization)\b",
            r"\bneural shading\b|\binverse rendering\b|\bintrinsic (decomposition|prior|image)",
            r"\bic[- ]light\b|\bflash photography\b|\bhdr (imaging|generation|relight)",
            r"\bportrait relight",
            r"\benvironment map\b.{0,25}\b(light|relight|shadi)",
        ],
    },
    {
        "tag": "色彩迁移",
        "weight": 44,
        "title_bonus": 12,
        "patterns": [
            r"\bcolor transfer\b|\bcolour transfer\b",
            r"\bcolor grading\b|\bcolour grading\b",
            r"\btone mapping\b|\btonemapping\b",
            r"\bcolor harmonization\b|\bimage harmonization\b",
            r"\bcolorization\b|\bcolourisation\b",
            r"\b3d lut\b|\blook[- ]up table\b|\blut\b.{0,20}\b(color|tone|grade|photo)",
            r"\bcolor (style|palette|consistency|correction|enhancement|retouching|editing)\b",
            r"\bwhite balance\b|\bphotographic (style|look|retouching)\b",
            r"\bappearance transfer\b|\bstyle[- ]?consistent color\b",
            r"\bmakeup transfer\b",
        ],
    },
    {
        "tag": "画质修复",
        "weight": 40,
        "title_bonus": 11,
        "patterns": [
            r"\bimage restoration\b|\bvideo restoration\b",
            r"\bsuper[- ]resolution\b",
            r"\bblind (image|video|face) restoration\b",
            r"\ball[- ]in[- ]one (image |video )?restoration\b",
            r"\bdeblur(ring)?\b|\bdenois(ing|er)\b.{0,25}\b(image|video|real[- ]world|blind)",
            r"\bartifact removal\b|\bcompression artifact\b|\bjpeg artifact\b",
            r"\b(detail|texture|clarity|quality|low[- ]light) enhancement\b",
            r"\bupscal(ing|er)\b.{0,25}\b(image|video|4k|high[- ]res)",
            r"\bface restoration\b|\bportrait restoration\b",
            r"\bdehaz(ing|e)\b|\bderain(ing)?\b|\bdesnow(ing)?\b",
            r"\breal[- ]world (sr|super[- ]resolution|restoration)\b",
            r"\braw[- ]to[- ]rgb\b",
        ],
    },
    {
        "tag": "表情与人像",
        "weight": 40,
        "title_bonus": 11,
        "patterns": [
            r"\bfacial expression\b|\bexpression (editing|transfer|synthesis|control|generation|manipulation)\b",
            r"\bmicro[- ]expression\b",
            r"\bportrait animation\b|\bfacial animation\b|\bface animation\b",
            r"\btalking (head|face|portrait)\b",
            r"\bface reenactment\b|\bfacial reenactment\b",
            r"\bhead avatar\b|\bfacial avatar\b|\bportrait avatar\b",
            r"\bemotion (editing|transfer|control|synthesis)\b.{0,25}\b(face|facial|portrait|video|avatar)",
            r"\bgaze (redirection|editing|control)\b",
            r"\bportrait editing\b|\bface editing\b|\bidentity[- ]preserving\b.{0,25}\b(portrait|face|human|video)",
            r"\blip[- ]?sync\b|\baudio[- ]driven.{0,20}\b(portrait|head|face|avatar)",
        ],
    },
]

VIDEO_PATTERN = re.compile(
    r"\b(video|t2v|i2v|v2v|temporal|frame interpolation|motion|wan2|sora|kling|hunyuanvideo|cogvideo|talking head|portrait animation)\b",
    re.I,
)
IMAGE_PATTERN = re.compile(
    r"\b(image|t2i|photo|portrait|picture|flux|sdxl|sd3|qwen[- ]image|pixel[- ]space|super[- ]resolution|relighting|color grading)\b",
    re.I,
)


def base_arxiv_id(aid: str) -> str:
    return re.sub(r"v\d+$", "", aid.strip(), flags=re.I)


def strip_tags(raw: str) -> str:
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", raw)).split())


def parse_arxiv_banner_date(text: str) -> str:
    # e.g., "Thursday, 26 November 2026" -> "2026-11-26"
    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", text)
    if not m:
        return ""
    try:
        dt = datetime.datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %B %Y")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return ""


def fetch_new_listing(category: str) -> list:
    """Zero-lag scrape of https://arxiv.org/list/<cat>/new (New + Cross submissions only)."""
    url = f"https://arxiv.org/list/{category}/new"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    html = ""
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                html = resp.read().decode("utf-8", errors="replace")
            if html:
                break
        except Exception as exc:
            print(f"  [warn] /list/{category}/new attempt {attempt + 1} failed: {exc}")
            time.sleep(2 * (attempt + 1))

    if not html:
        return []

    m_date = re.search(r"Showing new listings for\s+([^<]+)", html)
    announced_date = parse_arxiv_banner_date(m_date.group(1)) if m_date else ""
    if not announced_date:
        return []

    # Exclude "Replacement submissions" so old replaced papers are not treated as brand-new papers
    main_section = re.split(r"<h3[^>]*>\s*Replacement submissions", html, maxsplit=1, flags=re.I)[0]
    dts = re.findall(r"<dt>(.*?)</dt>", main_section, re.S)
    dds = re.findall(r"<dd>(.*?)</dd>", main_section, re.S)

    results = []
    for dt_html, dd_html in zip(dts, dds):
        m_id = re.search(r'href\s*=\s*"/abs/([^"]+)"', dt_html)
        if not m_id:
            continue
        aid = m_id.group(1).strip()

        m_title = re.search(r"<div class=['\"]list-title[^'\"]*['\"]>(.*?)</div>", dd_html, re.S)
        title = strip_tags(m_title.group(1)) if m_title else ""
        title = re.sub(r"^Title:\s*", "", title, flags=re.I).strip()

        m_auth = re.search(r"<div class=['\"]list-authors['\"]>(.*?)</div>", dd_html, re.S)
        authors = (
            [strip_tags(a) for a in re.findall(r"<a[^>]*>(.*?)</a>", m_auth.group(1), re.S)]
            if m_auth
            else []
        )

        m_abs = re.search(r"<p class=['\"]mathjax['\"]>(.*?)</p>", dd_html, re.S)
        abstract = strip_tags(m_abs.group(1)) if m_abs else ""

        m_subj = re.search(r"<div class=['\"]list-subjects['\"]>(.*?)</div>", dd_html, re.S)
        cats = re.findall(r"\(([a-z\-]+\.[A-Z\-]+)\)", m_subj.group(1)) if m_subj else [category]

        if not title:
            continue
        results.append(
            {
                "arxiv": aid,
                "baseId": base_arxiv_id(aid),
                "title": title,
                "abstract": abstract,
                "published": announced_date,
                "announcedDate": announced_date,
                "updated": announced_date,
                "authors": authors[:6],
                "authorCount": len(authors),
                "arxivCats": cats[:4] or [category],
                "url": f"https://arxiv.org/abs/{aid}",
                "pdf": f"https://arxiv.org/pdf/{aid}",
            }
        )
    return results


def fetch_query(query: str, max_results: int) -> list:
    params = urllib.parse.urlencode(
        {
            "search_query": query,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
            "max_results": max_results,
        }
    )
    url = f"https://export.arxiv.org/api/query?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    results = []
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=35) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            parsed = []
            for entry in root.findall("atom:entry", ns):
                raw_id = (entry.findtext("atom:id", "", ns) or "").strip()
                aid = raw_id.split("/abs/")[-1].strip()
                if not aid or "api/errors" in raw_id:
                    continue
                title = " ".join((entry.findtext("atom:title", "", ns) or "").split())
                abstract = " ".join((entry.findtext("atom:summary", "", ns) or "").split())
                published = (entry.findtext("atom:published", "", ns) or "")[:10]
                updated = (entry.findtext("atom:updated", "", ns) or "")[:10]
                authors = [
                    " ".join((a.findtext("atom:name", "", ns) or "").split())
                    for a in entry.findall("atom:author", ns)
                ]
                cats = [
                    c.attrib.get("term", "")
                    for c in entry.findall("atom:category", ns)
                    if c.attrib.get("term")
                ]
                parsed.append(
                    {
                        "arxiv": aid,
                        "baseId": base_arxiv_id(aid),
                        "title": title,
                        "abstract": abstract,
                        "published": published,
                        "announcedDate": "",
                        "updated": updated,
                        "authors": authors[:6],
                        "authorCount": len(authors),
                        "arxivCats": cats[:4],
                        "url": f"https://arxiv.org/abs/{aid}",
                        "pdf": f"https://arxiv.org/pdf/{aid}",
                    }
                )
            if parsed:
                results = parsed
                break
            print(f"  [warn] arXiv API returned 0 entries on attempt {attempt + 1}, retrying...")
        except Exception as exc:
            print(f"  [warn] arXiv API attempt {attempt + 1} failed: {exc}")
        time.sleep(3.5 * (attempt + 1))

    return results


def score_paper(paper: dict) -> dict | None:
    title = paper["title"]
    abstract = paper["abstract"]
    full_text = f"{title}\n{abstract}"

    if not VISUAL_CONTEXT_GUARD.search(full_text):
        return None
    if HARD_EXCLUDE.search(title) or (
        HARD_EXCLUDE.search(abstract)
        and not re.search(
            r"\b(relight|color grading|color transfer|image restoration|video restoration|super[- ]resolution|facial expression|portrait|video diffusion|text[- ]to[- ]image|text[- ]to[- ]video)\b",
            title,
            re.I,
        )
    ):
        return None

    score = 0
    core_tags = []
    domain_tags = []

    for rule in CORE_RULES:
        hit_body = any(re.search(p, full_text, re.I) for p in rule["patterns"])
        if hit_body:
            core_tags.append(rule["tag"])
            score += rule["weight"]
            if any(re.search(p, title, re.I) for p in rule["patterns"]):
                score += rule["title_bonus"]

    for rule in DOMAIN_RULES:
        hit_body = any(re.search(p, full_text, re.I) for p in rule["patterns"])
        if hit_body:
            domain_tags.append(rule["tag"])
            score += rule["weight"]
            if any(re.search(p, title, re.I) for p in rule["patterns"]):
                score += rule["title_bonus"]

    if not core_tags and not domain_tags:
        return None

    if "少步蒸馏" in core_tags and "强化学习" in core_tags:
        core_tags.insert(0, "少步蒸馏强化")
        score += 18

    if core_tags and domain_tags:
        score += 16

    if len([t for t in core_tags if t != "少步蒸馏强化"]) >= 2:
        score += 10

    if len(domain_tags) >= 2:
        score += 8

    has_video = bool(VIDEO_PATTERN.search(full_text))
    has_image = bool(IMAGE_PATTERN.search(full_text))
    if has_video and has_image:
        modality = "图像 & 视频"
        score += 4
    elif has_video:
        modality = "视频"
        score += 3
    else:
        modality = "图像"

    score = max(0, min(100, score))
    if score < MIN_SCORE_THRESHOLD:
        return None

    if score >= 80:
        stars = 5
    elif score >= 52:
        stars = 4
    elif score >= 38:
        stars = 3
    else:
        stars = 2

    parts = []
    if core_tags:
        parts.append(f"通用核心【{' · '.join(core_tags)}】")
    if domain_tags:
        parts.append(f"项目方向【{' · '.join(domain_tags)}】")
    if modality in ("视频", "图像 & 视频"):
        parts.append(f"模态【{modality}】")
    reason = "命中 " + " + ".join(parts)

    all_tags = list(dict.fromkeys(core_tags + domain_tags + (["视频方向"] if has_video else [])))
    display_date = paper.get("announcedDate") or paper.get("published") or ""

    return {
        "id": f"daily_{paper['baseId']}",
        "arxiv": paper["arxiv"],
        "baseId": paper["baseId"],
        "title": title,
        "authors": paper["authors"],
        "authorCount": paper["authorCount"],
        "date": display_date,
        "updated": paper["updated"],
        "modality": modality,
        "stars": stars,
        "score": score,
        "coreTags": core_tags,
        "domainTags": domain_tags,
        "tags": all_tags,
        "reason": reason,
        "abstract": abstract,
        "url": paper["url"],
        "pdf": paper["pdf"],
        "arxivCats": paper["arxivCats"],
    }


def load_existing_daily() -> tuple[dict, dict]:
    if not OUTPUT_FILE.exists():
        return {}, {}
    text = OUTPUT_FILE.read_text(encoding="utf-8")
    m = re.search(r"window\.DAILY_PAPERS\s*=\s*(\{.*\})\s*;?\s*$", text, re.S)
    if not m:
        return {}, {}
    try:
        data = json.loads(m.group(1))
        existing = {}
        for day_obj in data.get("days", []):
            for p in day_obj.get("papers", []):
                bid = p.get("baseId") or base_arxiv_id(p.get("arxiv", ""))
                if bid:
                    existing[bid] = p
        return existing, data
    except Exception:
        return {}, {}


def main() -> None:
    existing_map, old_payload = load_existing_daily()
    old_ids = set(existing_map.keys())
    print(f"Loaded {len(existing_map)} existing daily papers from {OUTPUT_FILE.name}")

    raw_by_id: dict[str, dict] = {}

    # 1. Zero-lag official daily announcements (/list/<cat>/new) first
    for idx, cat in enumerate(NEW_LIST_CATEGORIES):
        if idx > 0:
            time.sleep(2.0)
        print(f"Fetching zero-lag arXiv daily listing [/list/{cat}/new]...")
        entries = fetch_new_listing(cat)
        ann = entries[0]["announcedDate"] if entries else "none"
        print(f"  -> fetched {len(entries)} new/cross entries (announced={ann})")
        for e in entries:
            bid = e["baseId"]
            if bid not in raw_by_id:
                raw_by_id[bid] = e

    # 2. Broad + targeted arXiv Atom API queries for backfill & wider categories
    for q in ARXIV_QUERIES:
        time.sleep(3.2)
        print(f"Querying arXiv API [{q['name']}] (max={q['max_results']})...")
        entries = fetch_query(q["query"], q["max_results"])
        print(f"  -> fetched {len(entries)} entries")
        for e in entries:
            bid = e["baseId"]
            if bid not in raw_by_id:
                raw_by_id[bid] = e
            elif not raw_by_id[bid].get("abstract") and e.get("abstract"):
                raw_by_id[bid]["abstract"] = e["abstract"]

    print(f"Total unique raw entries fetched: {len(raw_by_id)}")

    new_ids = []
    scored_count = 0
    for bid, entry in raw_by_id.items():
        scored = score_paper(entry)
        if scored:
            scored_count += 1
            # Keep previously recorded date if already present (avoid moving old items across days)
            if bid in existing_map and existing_map[bid].get("date") and not entry.get("announcedDate"):
                scored["date"] = existing_map[bid]["date"]
            if bid not in old_ids:
                new_ids.append(bid)
            existing_map[bid] = scored

    print(f"Matched & scored {scored_count} relevant papers ({len(new_ids)} brand-new papers added).")

    by_day: dict[str, list] = {}
    for p in existing_map.values():
        d = p.get("date") or ""
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            continue
        by_day.setdefault(d, []).append(p)

    sorted_dates = sorted(by_day.keys(), reverse=True)[:MAX_DAYS_TO_KEEP]

    days_list = []
    total_papers = 0
    star5_total = 0
    for d in sorted_dates:
        day_papers = by_day[d]
        day_papers.sort(key=lambda x: (-x["stars"], -x["score"], x["baseId"]))
        day_papers = day_papers[:MAX_PAPERS_PER_DAY]
        s5 = sum(1 for x in day_papers if x["stars"] == 5)
        s4 = sum(1 for x in day_papers if x["stars"] == 4)
        total_papers += len(day_papers)
        star5_total += s5
        days_list.append(
            {
                "date": d,
                "count": len(day_papers),
                "star5Count": s5,
                "star4Count": s4,
                "papers": day_papers,
            }
        )

    # Skip rewriting if no papers changed at all (prevents empty weekend/holiday commits)
    old_days = old_payload.get("days", [])
    if old_days and json.dumps(old_days, ensure_ascii=False, sort_keys=True) == json.dumps(
        days_list, ensure_ascii=False, sort_keys=True
    ):
        print("No new or changed papers compared to existing daily-papers.js. Skipping write.")
        return

    bj_tz = datetime.timezone(datetime.timedelta(hours=8))
    now_bj = datetime.datetime.now(bj_tz).strftime("%Y-%m-%d %H:%M (UTC+8)")

    payload = {
        "meta": {
            "updatedAt": now_bj,
            "totalDays": len(days_list),
            "totalPapers": total_papers,
            "star5Total": star5_total,
            "latestDate": sorted_dates[0] if sorted_dates else "",
            "schedule": "每日 10:30 / 16:30 (北京时间) 自动同步 arXiv（工作日发布，周末/美节假日停更）",
            "focusSummary": "图像/视频训练范式 · 少步蒸馏 · 强化学习 · 少步蒸馏强化 · 画质修复 · 打光光影 · 色彩迁移 · 表情人像",
        },
        "days": days_list,
    }

    header = (
        "/**\n"
        " * 每日自动追踪论文库 (daily-papers.js)\n"
        " * 由 GitHub Actions (fetch_daily_papers.py) 每日自动从 arXiv 更新并按项目相关度打星。\n"
        " */\n"
    )
    OUTPUT_FILE.write_text(
        header + "window.DAILY_PAPERS = " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";\n",
        encoding="utf-8",
    )

    print(f"Wrote {OUTPUT_FILE} | days={len(days_list)}, papers={total_papers}, 5-star={star5_total}, new={len(new_ids)}")
    for d in days_list[:5]:
        print(f"  {d['date']}: {d['count']} papers (5★: {d['star5Count']}, 4★: {d['star4Count']})")
        for p in d["papers"][:3]:
            print(f"     {'★'*p['stars']}{'☆'*(5-p['stars'])} ({p['score']}) [{p['modality']}] {p['title'][:72]} | {p['reason']}")


if __name__ == "__main__":
    main()
