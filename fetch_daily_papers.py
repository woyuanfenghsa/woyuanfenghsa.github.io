#!/usr/bin/env python3
from __future__ import annotations

"""
Daily arXiv Paper Radar v3.0 for Zhewei Liu (刘哲维)
-----------------------------------------------------
Zero-API-403, Zero-Lag, Auto-Backfilling arXiv paper radar:
1. Primary source: Official arXiv daily announcements (`/list/<cat>/new`) across
   5 categories: cs.CV, cs.LG, cs.GR, eess.IV, cs.AI (New + Cross submissions only).
   - Full titles, authors, categories, and full abstracts directly from arXiv HTML
   - Zero lag vs arXiv web announcement; never suffers from export.arxiv.org 403/lag
2. Self-healing 5-day backfill: `/list/<cat>/recent?skip=0&show=800` across cs.CV, cs.LG, cs.GR, eess.IV
   - Automatically catches any missed papers from the last 5 announcement days
   - Fetches abstracts from `arxiv.org/abs/<id>` for candidate titles not yet in archive
3. Calibrated 5-star relevance scoring tailored to:
   - Core general paradigms: 少步蒸馏强化, 少步蒸馏, 强化学习, 训练范式 (image & video)
   - Project vertical domains: 画质修复, 打光与光影, 色彩迁移, 表情与人像
   - Precision title-level exclusions (never kills relighting papers mentioning "materials"
     or diffusion RL papers mentioning "LLMs" / "audio" in their abstracts!)

Uses Python 3 standard library only.
"""

import concurrent.futures
import datetime
import html as html_lib
import json
import re
import time
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
OUTPUT_FILE = ROOT_DIR / "daily-papers.js"
MAX_DAYS_TO_KEEP = 60
MAX_PAPERS_PER_DAY = 120
MIN_SCORE_THRESHOLD = 28
MAX_ABS_BACKFILL_PER_RUN = 60

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

# All 5 categories where generative vision / distillation / RL / restoration / lighting live
NEW_LIST_CATEGORIES = ["cs.CV", "cs.LG", "cs.GR", "eess.IV", "cs.AI"]
RECENT_BACKFILL_CATEGORIES = ["cs.CV", "cs.LG", "cs.GR", "eess.IV"]

# ---------- Relevance Scoring Rules ----------

# Explicit visual / image / video / diffusion / restoration / lighting / rendering / character animation context
VISUAL_CONTEXT_GUARD = re.compile(
    r"\b("
    r"image|images|video|videos|visual|vision|photo|photographic|portrait|portraits|"
    r"face|faces|facial|head avatar|talking head|character animation|human animation|"
    r"motion transfer|motion editing|motion control|generative rendering|neural rendering|"
    r"video renderer|reference rendering|relight|relighting|relightable|"
    r"illumination|lighting|shadow|shading|color transfer|color grading|tone mapping|"
    r"colorization|colorize|colorizing|colourisation|colourise|grayscale|greyscale|monochrome|"
    r"black[- ]and[- ]white|old film|color propagation|"
    r"harmonization|makeup transfer|super[- ]resolution|image restoration|"
    r"video restoration|deblurring|dehazing|deraining|inpainting|low[- ]light|upscaling|"
    r"texture|text[- ]to[- ]image|text[- ]to[- ]video|image[- ]to[- ]video|t2i|t2v|i2v|v2v|"
    r"pixel[- ]space|video vae|image tokenizer|video tokenizer|frame interpolation|"
    r"flux|sdxl|sd3|sd3\.5|stable diffusion|sana|wan2|sora|minimax|qwen[- ]image|"
    r"diffusion transformer|dit|mmdit|diffusion model|flow[- ]matching|rectified[- ]flow|"
    r"distribution matching|dmd2?|drawbench|geneval|vbench|gaussian splat"
    r")\b",
    re.I,
)

# Broad title pre-filter for /list/<cat>/recent backfill (high recall, avoids fetching unrelated abs pages)
BACKFILL_TITLE_PREFILTER = re.compile(
    r"\b("
    r"diffusion|flow[- ]?match|rectified|flow[- ]?map|distill|dmd|few[- ]step|one[- ]step|"
    r"two[- ]step|four[- ]step|1[- ]step|2[- ]step|4[- ]step|consistency|mean ?flow|shortcut|"
    r"forcing|grpo|dpo|rlhf|ppo|reward|post[- ]training|preference|reinforc|align|dit|mmdit|"
    r"vae|tokenizer|denoising|cfg|guidance|relight|lighting|illumination|shadow|shading|hdr|"
    r"flash|color|colour|coloriz|colouris|grayscale|greyscale|monochrome|black[- ]and[- ]white|"
    r"old film|tone|lut|harmoniz|makeup|restor|super[- ]resolution|upscal|deblur|"
    r"dehaze|derain|low[- ]light|artifact|inpaint|expression|portrait|talking|reenact|avatar|"
    r"face|facial|lip[- ]?sync|character|animation|animate|motion|pose|render|renderer|"
    r"controllable|controlnet|lora|reference[- ]guided|reference[- ]based|instruction[- ]guided|"
    r"video generation|image generation|video editing|image editing|text[- ]to[- ]image|"
    r"text[- ]to[- ]video|image[- ]to[- ]video|pixel[- ]space|autoregressive.{0,15}(image|video)"
    r")\b",
    re.I,
)

# Title-level exclusions: reject ONLY when the paper's TITLE is clearly in an unrelated field
TITLE_EXCLUDE = re.compile(
    r"\b("
    r"text[- ]to[- ]speech|\btts\b|speech synthesis|voice cloning|music generation|audio[- ]only|"
    r"embodied|robotic|robot\b|manipulation|vision[- ]language[- ]action|\bvla\b|quadruped|humanoid|"
    r"autonomous driving|self[- ]driving|occupancy prediction|lidar|bevfusion|ego[- ]?centric robot|"
    r"\bmri\b|ct scan|ultrasound|radiology|pathology|histopathology|x[- ]ray|fundus|retinal|"
    r"endoscopy|surgical|dental|biomedical|clinical|medical|ecg|eeg|brain|"
    r"protein|molecule|molecular|drug discovery|crystal|seismic|sar image|hyperspectral|"
    r"remote sensing|satellite|astronomy|precipitation|weather|climate|"
    r"mathematical reasoning|math reasoning|code generation|image[- ]to[- ]code|sql|"
    r"large language models?|\bllms?\b|language modeling|reasoning models?|agentic coding|"
    r"reinforcement learning.{0,20}(control|games?|atari|mujoco)"
    r")\b",
    re.I,
)

# Secondary guard: if title doesn't mention image/video/diffusion/relighting/color/restoration/portrait,
# reject pure-NLP/LLM/robotics/medical papers based on abstract focus
STRONG_VISUAL_TITLE = re.compile(
    r"\b("
    r"image|video|visual|diffusion|flow|dmd|grpo|distill|relight|lighting|illumination|"
    r"shadow|color|colour|coloriz|colouris|grayscale|greyscale|monochrome|black[- ]and[- ]white|"
    r"film|tone|restoration|super[- ]resolution|deblur|dehaze|portrait|"
    r"face|facial|expression|avatar|talking|character|animation|animate|motion|render|renderer|"
    r"vae|dit|mmdit|t2i|t2v|i2v|editing|generation|synthesis"
    r")\b",
    re.I,
)

ABSTRACT_NON_VISUAL_EXCLUDE = re.compile(
    r"\b("
    r"text[- ]to[- ]speech|speech synthesis|robotic manipulation|autonomous driving|"
    r"medical imaging|histopathology|radiology|dental implant|surgical video|"
    r"protein folding|molecular generation|drug discovery|hyperspectral|remote sensing"
    r")\b",
    re.I,
)

# Core general paradigms (最核心通用方向)
CORE_RULES = [
    {
        "tag": "少步蒸馏",
        "weight": 44,
        "title_bonus": 12,
        "patterns": [
            r"\bfew[- ]step\b",
            r"\bone[- ]step\b|\btwo[- ]step\b|\bfour[- ]step\b|\beight[- ]step\b",
            r"\b1[- ]step\b|\b2[- ]step\b|\b4[- ]step\b|\b8[- ]step\b",
            r"\bstep distillation\b",
            r"\bconsistency (model|distillation|trajectory)\b",
            r"\bdistribution matching\b",
            r"\b(rise[- ]?)?dmd2?\b",
            r"\bmean ?flow\b",
            r"\bshortcut model",
            r"\bflow[- ]?map\b",
            r"\btrajectory distillation\b",
            r"\bprogressive distillation\b",
            r"\badversarial (diffusion )?distillation\b",
            r"\bscore distillation\b",
            r"\bon[- ]policy distillation\b",
            r"\bself[- ]forcing\b|\bmass forcing\b|\bdraft forcing\b",
            r"\bblock[- ]causal\b.{0,35}\b(streaming|video|render|diffusion|generat)",
            r"\b(diffusion|video|image) distillation\b",
            r"\bdistill(ed|ing|ation)?\b.{0,35}\b(diffusion|flow|generator|video|image|render)",
            r"\b(diffusion|flow|generator|video|image|render).{0,35}\bdistill(ed|ing|ation)\b",
            r"\bfast sampling\b|\baccelerat(ed|ing|ion)\b.{0,25}\b(diffusion|flow|sampling)\b",
        ],
    },
    {
        "tag": "强化学习",
        "weight": 44,
        "title_bonus": 12,
        "patterns": [
            r"\bgrpo\b",
            r"\bflow[- ]?grpo\b|\bdancegrpo\b|\bskill[- ]?grpo\b",
            r"\bdpo\b|\bdiffusion[- ]?dpo\b",
            r"\brlhf\b|\bppo\b",
            r"\breinforcement learning\b",
            r"\bpost[- ]training\b.{0,35}\b(diffusion|flow|video|image|generat)",
            r"\b(diffusion|flow|video|image|generat).{0,35}\bpost[- ]training\b",
            r"\bdiffusion post[- ]training\b",
            r"\breward model",
            r"\bblack[- ]box reward",
            r"\breward[- ](improved|guided|aligned|feedback|driven|finetun|adversarial|gated|tilted|optimization)",
            r"\breward (learning|finetuning|fine[- ]tuning|optimization|shaping|score)\b",
            r"\bpreference (optimization|alignment|tuning|learning)\b",
            r"\bpolicy gradient\b",
            r"\badvantage[- ]weighted\b",
            r"\bdiffusionnft\b|\badjoint matching\b",
            r"\btest[- ]time scaling\b.{0,30}\b(diffusion|flow|video|image|generat)",
            r"\bhuman preference\b.{0,30}\b(diffusion|flow|video|image|generat)",
        ],
    },
    {
        "tag": "训练范式",
        "weight": 38,
        "title_bonus": 10,
        "patterns": [
            r"\bflow[- ]matching\b",
            r"\brectified[- ]flow\b",
            r"\bdiffusion transformer\b|\bmmdit\b",
            r"\btraining paradigm\b|\btraining[- ]free\b.{0,25}\b(diffusion|flow|video|image)",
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
            r"\bautoregressive (image|video) (generation|model)",
            r"\bdiffusion forcing\b",
            r"\bin[- ]context (lora|generation|editing|video)\b|\bcontrol lora\b",
            r"\breference (pathway|shortcut)\b|\binstruction contrast\b",
        ],
    },
]

# Project vertical application domains (主力落地领域)
DOMAIN_RULES = [
    {
        "tag": "视频上色",
        "weight": 46,
        "title_bonus": 14,
        "patterns": [
            r"\bvideo coloriz(ation|e|ing|er)\b|\bvideo colouris(ation|e|ing|er)\b",
            r"\bcoloriz(ation|e|ing|er)\b.{0,35}\b(video|film|movie|footage|anime|cartoon|temporal|sequence|clip|frames?)\b",
            r"\b(video|film|movie|footage|anime|cartoon|historical|archival|old film|legacy|grayscale|greyscale|monochrome|black[- ]and[- ]white|b&w).{0,35}\bcoloriz(ation|e|ing|er)\b",
            r"\bcolouris(ation|e|ing|er)\b.{0,35}\b(video|film|movie|footage|temporal|frames?)\b",
            r"\b(grayscale|greyscale|monochrome|black[- ]and[- ]white|b&w)\s+(video|film|footage|movie|cinema|animation)\b",
            r"\bcolor propagation\b.{0,35}\b(video|frame|temporal|coloriz)",
            r"\b(exemplar|reference|text|scribble|hint|stroke)[- ](based|guided|driven)\s+(video\s+|image\s+)?coloriz(ation|ing)\b",
            r"\b(line[- ]?art|sketch|manga|anime|cartoon)\s+(video\s+)?coloriz(ation|ing)\b",
            r"\bold film (restoration|coloriz(ation|ing)|enhancement)\b",
            r"\b(automatic|interactive|deep|diffusion|generative)\s+(video\s+|image\s+)?coloriz(ation|ing)\b",
            r"\bcoloriz(ation|ing)\b|\bcolouris(ation|ing)\b",
        ],
    },
    {
        "tag": "可控渲染与编辑",
        "weight": 42,
        "title_bonus": 11,
        "patterns": [
            r"\bgenerative (reference )?render(ing|er)\b",
            r"\breference (render(ing|er)|video editing|guided (video|image))\b",
            r"\bstructure[- ]conditioned\b.{0,30}\b(video|image|render|generat)",
            r"\bstructure[- ]guided\b.{0,30}\b(video|image|render|distribution|generat|editing)",
            r"\bvideo renderer\b|\bneural renderer\b.{0,30}\b(video|diffusion|flow|generative)",
            r"\binstruction[- ](guided|based|driven) (video|image|character|motion) (editing|animation|generation)\b",
            r"\bcontrollable (video|image) (generation|synthesis|editing|rendering)\b",
            r"\bcontrol lora\b|\bstructural (control|representation).{0,30}\b(video|render|generat)",
            r"\breference[- ]based (image|video) (editing|generation|rendering)\b",
        ],
    },
    {
        "tag": "角色与动作驱动",
        "weight": 42,
        "title_bonus": 11,
        "patterns": [
            r"\bcharacter (image )?animation\b|\bcharacter (replacement|swap|editing|video)\b",
            r"\bhuman (image |video )?animation\b|\bfull[- ]body animation\b",
            r"\bmotion (transfer|editing|control|copying|customization|retargeting)\b",
            r"\bpose[- ]guided\b.{0,25}\b(video|image|human|character|generation|animation)",
            r"\bpose transfer\b|\bskeleton[- ](driven|guided)\b.{0,25}\b(video|animation|render)",
            r"\bdance generation\b|\banimate a character\b",
            r"\bsubject[- ]driven (video|image) (generation|editing)\b",
        ],
    },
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
    r"\b(video|t2v|i2v|v2v|temporal|frame interpolation|motion|film|footage|wan2|sora|kling|hunyuanvideo|cogvideo|talking head|portrait animation)\b",
    re.I,
)
IMAGE_PATTERN = re.compile(
    r"\b(image|t2i|photo|portrait|picture|flux|sdxl|sd3|sd3\.5|sana|qwen[- ]image|pixel[- ]space|super[- ]resolution|relighting|color grading|drawbench)\b",
    re.I,
)


def base_arxiv_id(aid: str) -> str:
    return re.sub(r"v\d+$", "", aid.strip(), flags=re.I)


def strip_tags(raw: str) -> str:
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", raw)).split())


def parse_arxiv_date(text: str) -> str:
    # Handles both "Wednesday, 2 December 2026" and "Tue, 1 Dec 2026"
    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", text)
    if not m:
        return ""
    day, month_str, year = m.group(1), m.group(2), m.group(3)
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            dt = datetime.datetime.strptime(f"{day} {month_str} {year}", fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def http_get(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            print(f"  [warn] GET {url} attempt {attempt + 1} failed: {exc}")
            time.sleep(2.0 * (attempt + 1))
    return ""


def parse_dt_dd_pairs(section_html: str, date_str: str, fallback_cat: str) -> list:
    dts = re.findall(r"<dt>(.*?)</dt>", section_html, re.S)
    dds = re.findall(r"<dd>(.*?)</dd>", section_html, re.S)
    results = []
    for dt_html, dd_html in zip(dts, dds):
        m_id = re.search(r'href\s*=\s*"/abs/([^"]+)"', dt_html)
        if not m_id:
            continue
        aid = m_id.group(1).strip()

        m_title = re.search(r"<div class=['\"]list-title[^'\"]*['\"]>(.*?)</div>", dd_html, re.S)
        title = strip_tags(m_title.group(1)) if m_title else ""
        title = re.sub(r"^Title:\s*", "", title, flags=re.I).strip()
        if not title:
            continue

        m_auth = re.search(r"<div class=['\"]list-authors['\"]>(.*?)</div>", dd_html, re.S)
        authors = (
            [strip_tags(a) for a in re.findall(r"<a[^>]*>(.*?)</a>", m_auth.group(1), re.S)]
            if m_auth
            else []
        )

        m_abs = re.search(r"<p class=['\"]mathjax['\"]>(.*?)</p>", dd_html, re.S)
        abstract = strip_tags(m_abs.group(1)) if m_abs else ""

        m_subj = re.search(r"<div class=['\"]list-subjects['\"]>(.*?)</div>", dd_html, re.S)
        cats = re.findall(r"\(([a-z\-]+\.[A-Z\-]+)\)", m_subj.group(1)) if m_subj else [fallback_cat]

        results.append(
            {
                "arxiv": aid,
                "baseId": base_arxiv_id(aid),
                "title": title,
                "abstract": abstract,
                "published": date_str,
                "announcedDate": date_str,
                "updated": date_str,
                "authors": authors[:6],
                "authorCount": len(authors),
                "arxivCats": cats[:4] or [fallback_cat],
                "url": f"https://arxiv.org/abs/{aid}",
                "pdf": f"https://arxiv.org/pdf/{aid}",
            }
        )
    return results


def fetch_new_listing(category: str) -> list:
    """Zero-lag scrape of https://arxiv.org/list/<cat>/new (New + Cross submissions only)."""
    html = http_get(f"https://arxiv.org/list/{category}/new")
    if not html:
        return []
    m_date = re.search(r"Showing new listings for\s+([^<]+)", html)
    announced_date = parse_arxiv_date(m_date.group(1)) if m_date else ""
    if not announced_date:
        return []
    main_section = re.split(r"<h3[^>]*>\s*Replacement submissions", html, maxsplit=1, flags=re.I)[0]
    return parse_dt_dd_pairs(main_section, announced_date, category)


def fetch_recent_listings(category: str, show: int = 1000) -> list:
    """Multi-day scrape of https://arxiv.org/list/<cat>/recent (show must be 25/50/100/250/500/1000/2000)."""
    html = http_get(f"https://arxiv.org/list/{category}/recent?skip=0&show={show}")
    if not html:
        return []
    # Split by <h3> date headings: e.g. <h3>Wed, 2 Dec 2026 (showing 321 of 321 entries )</h3>
    chunks = re.split(r"(<h3[^>]*>.*?</h3>)", html, flags=re.S)
    results = []
    current_date = ""
    for ch in chunks:
        if ch.startswith("<h3"):
            current_date = parse_arxiv_date(strip_tags(ch))
        elif current_date:
            results.extend(parse_dt_dd_pairs(ch, current_date, category))
    return results


def fetch_abstract_from_abs_page(aid: str) -> str:
    """Fallback abstract fetch directly from https://arxiv.org/abs/<id> (never hits export.arxiv.org)."""
    html = http_get(f"https://arxiv.org/abs/{aid}", timeout=20)
    if not html:
        return ""
    m = re.search(r"<blockquote class=['\"]abstract[^'\"]*['\"]>(.*?)</blockquote>", html, re.S)
    if not m:
        return ""
    txt = strip_tags(m.group(1))
    return re.sub(r"^Abstract:\s*", "", txt, flags=re.I).strip()


def score_paper(paper: dict) -> dict | None:
    title = paper["title"]
    abstract = paper["abstract"]
    full_text = f"{title}\n{abstract}"

    # 1. Must have explicit visual / diffusion / flow / restoration / relighting context
    if not VISUAL_CONTEXT_GUARD.search(full_text):
        return None

    # 2. Title-level domain exclusion (medical / robotics / pure LLM / TTS / remote sensing)
    if TITLE_EXCLUDE.search(title):
        return None

    # 3. Abstract-level exclusion ONLY for strictly non-visual domains (never "materials", "LLM", "audio")
    if ABSTRACT_NON_VISUAL_EXCLUDE.search(abstract) and not re.search(
        r"\b(relight|color grading|color transfer|image restoration|super[- ]resolution|facial expression|portrait|diffusion|flow matching|dmd)\b",
        title,
        re.I,
    ):
        return None

    # 4. Guard against pure-NLP/LLM papers that casually mention "visual" or "image" once in abstract
    if re.search(r"\b(large language models?|\bllms?\b|code generation|math(ematical)? reasoning)\b", abstract, re.I):
        if not STRONG_VISUAL_TITLE.search(title):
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

    # Combo bonus: Few-Step Distillation + RL (少步蒸馏强化 — top priority!)
    if "少步蒸馏" in core_tags and "强化学习" in core_tags:
        core_tags.insert(0, "少步蒸馏强化")
        score += 18

    # Synergy: Core paradigm × Project vertical domain
    if core_tags and domain_tags:
        score += 16

    # Synergy: Multiple general core paradigms
    if len([t for t in core_tags if t != "少步蒸馏强化"]) >= 2:
        score += 10

    # Synergy: Multiple project domains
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

    # 1. Zero-lag official daily announcements across all 5 categories (with full abstracts!)
    for idx, cat in enumerate(NEW_LIST_CATEGORIES):
        if idx > 0:
            time.sleep(1.2)
        print(f"Fetching zero-lag arXiv daily listing [/list/{cat}/new]...")
        entries = fetch_new_listing(cat)
        ann = entries[0]["announcedDate"] if entries else "none"
        print(f"  -> fetched {len(entries)} new/cross entries (announced={ann})")
        for e in entries:
            bid = e["baseId"]
            if bid not in raw_by_id:
                raw_by_id[bid] = e
            else:
                for c in e["arxivCats"]:
                    if c not in raw_by_id[bid]["arxivCats"]:
                        raw_by_id[bid]["arxivCats"].append(c)

    # 2. Self-healing 5-day backfill from /list/<cat>/recent
    # Only backfill dates that have < 35 papers in existing_map (i.e. missed or partially captured days)
    existing_day_counts: dict[str, int] = {}
    for p in existing_map.values():
        d = p.get("date") or ""
        if d:
            existing_day_counts[d] = existing_day_counts.get(d, 0) + 1

    backfill_candidates: list[dict] = []
    seen_candidates = set(raw_by_id.keys())
    for cat in RECENT_BACKFILL_CATEGORIES:
        time.sleep(0.8)
        print(f"Scanning 5-day backfill [/list/{cat}/recent]...")
        recents = fetch_recent_listings(cat, show=1000)
        print(f"  -> scanned {len(recents)} recent entries")
        for e in recents:
            bid = e["baseId"]
            d = e.get("announcedDate") or ""
            if bid in seen_candidates or bid in old_ids:
                continue
            if existing_day_counts.get(d, 0) >= 35:
                continue
            if TITLE_EXCLUDE.search(e["title"]):
                continue
            if BACKFILL_TITLE_PREFILTER.search(e["title"]):
                seen_candidates.add(bid)
                backfill_candidates.append(e)

    backfill_candidates.sort(key=lambda x: x["announcedDate"], reverse=True)
    if backfill_candidates:
        to_fetch = backfill_candidates[:MAX_ABS_BACKFILL_PER_RUN]
        print(f"Backfilling abstracts in parallel for {len(to_fetch)} / {len(backfill_candidates)} candidate papers...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            futs = {pool.submit(fetch_abstract_from_abs_page, c["arxiv"]): c for c in to_fetch}
            for fut in concurrent.futures.as_completed(futs):
                cand = futs[fut]
                try:
                    cand["abstract"] = fut.result()
                except Exception:
                    cand["abstract"] = ""
                raw_by_id[cand["baseId"]] = cand

    print(f"Total unique entries evaluated this run: {len(raw_by_id)}")

    new_ids = []
    scored_count = 0
    for bid, entry in raw_by_id.items():
        scored = score_paper(entry)
        if scored:
            scored_count += 1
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
            "schedule": "每日 09:45 / 13:30 / 18:00 (北京时间) 自动同步 cs.CV · cs.LG · cs.GR · eess.IV · cs.AI",
            "focusSummary": "图像/视频训练范式 · 少步蒸馏 · 强化学习 · 少步蒸馏强化 · 视频上色 · 可控渲染与编辑 · 角色与动作驱动 · 画质修复 · 打光光影 · 色彩迁移 · 表情人像",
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
        for p in d["papers"][:4]:
            print(f"     {'★'*p['stars']}{'☆'*(5-p['stars'])} ({p['score']}) [{p['modality']}] {p['arxiv']} {p['title'][:66]} | {p['reason']}")


if __name__ == "__main__":
    main()
