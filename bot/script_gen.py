"""Turn a topic into a SCENE-BASED script for a faceless Short - FREE.

Returns a dict:
  {
    "title": str, "description": str, "tags": [str],
    "scenes": [ {"narration": str, "keyword": str}, ... ]   # 4-6 scenes
  }

Content sources (in order): Gemini (if key) -> Wikipedia + trend news -> template.
Each scene has a 'keyword' used to fetch a matching image/clip in visuals.py.
"""
import re
import json
import requests
import config

N_SCENES = 5


def _clean(text: str) -> str:
    text = re.sub(r"\([^)]*\)", "", text)
    text = re.sub(r"\[[^\]]*\]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _sentences(text: str):
    parts = re.split(r"(?<=[.!?])\s+", text)
    return [p.strip() for p in parts if len(p.strip()) > 3]


def _wikipedia(topic: str) -> str:
    try:
        t = requests.utils.quote(topic.replace(" ", "_"))
        r = requests.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{t}",
            timeout=15, headers={"User-Agent": "yt-bot/1.0"},
        )
        if r.status_code == 200:
            return _clean(r.json().get("extract", ""))
    except Exception as ex:
        print(f"[script] wikipedia failed: {ex}")
    return ""


def _keywords(topic: str, narration: str) -> str:
    """Pick a short visual search phrase for a scene."""
    # prefer capitalized entities from narration, else the topic
    caps = re.findall(r"\b[A-Z][a-z]{3,}\b", narration)
    if caps:
        return " ".join(caps[:2])
    return topic


def _gemini_scenes(topic: str, ctx: str):
    if not config.GEMINI_API_KEY:
        return None
    lang = "Hindi" if config.LANG == "hi" else "English"
    prompt = (
        f"You are a world-class short-form scriptwriter for a faceless YouTube Shorts channel. "
        f"Write a {lang} script for a 30-40 second Short about: '{topic}'. Context: {ctx or 'none'}.\n"
        f"AUDIENCE: adults 25-44 watching on a phone, mostly USA/UK. When the language is English, "
        f"use natural, punchy AMERICAN English. Make every line feel personal AND universal — "
        f"the kind of thing people instantly want to share.\n"
        f"GOAL: win the first-2-seconds retention test, hold attention to the very end, and earn a subscribe.\n\n"
        f"Return ONLY valid JSON, no markdown, exact shape:\n"
        f'{{"title": "...", "description": "...", "tags": ["..."], '
        f'"scenes": [{{"narration": "...", "narration_en": "...", "keyword": "..."}}]}}\n'
        f"Make 5 or 6 scenes. 'narration_en' = a short, clear ENGLISH version of that line.\n\n"
        f"HOOK (scene 1) — this ONE line decides if the video lives or dies. The FIRST 3 WORDS "
        f"must stop the thumb. Use exactly ONE of these: a shocking number ('97% of people...'), "
        f"a contrarian claim ('Everything you know about X is wrong'), a personal loss/warning "
        f"('You waste this every single day'), or a burning question. NO intro, NO greeting, NO "
        f"'today we'll learn'. Punch on the very first frame.\n"
        f"SCENE 2 — open a curiosity loop: tease that the biggest surprise is still coming "
        f"('but the last one is the real shock'), so they physically can't swipe away.\n"
        f"MIDDLE — fast, SPECIFIC, surprising value. Every line escalates curiosity. Concrete "
        f"numbers, vivid simple spoken words, zero filler. Save the BEST fact for last.\n"
        f"FINAL — drop the biggest payoff, then ask ONE easy fun question (drives comments), then "
        f"a specific reason to subscribe ('subscribe — a new one every day'), then a final line "
        f"that loops back to the hook so it rewatches seamlessly.\n"
        f"STYLE: each narration 8-18 words, conversational, punchy, no emojis, no filler words.\n\n"
        f"'keyword' = 2-3 ENGLISH words for a matching stock clip (always English).\n"
        f"title = {lang}, ACCURATE (no clickbait lies), under 85 chars: FRONT-LOAD the main "
        f"searchable keyword in the first 3-4 words, then the curiosity hook, end with #Shorts.\n"
        f"tags = 8-12 lowercase searchable tags: the topic + synonyms people actually search + "
        f"'shorts' and 'facts'.\n"
        f"description = 2-3 short lines: the hook + a one-line summary, in {lang}.\n"
        f"narration, title and description all in {lang}.\n"
        f"SAFETY (STRICT — auto-published): 100% family-friendly and advertiser-friendly, only "
        f"well-established verifiable facts. ABSOLUTELY NO: violence/gore, sexual/adult content, "
        f"hate/discrimination, self-harm, dangerous acts, drugs/weapons instructions, "
        f"medical/financial/legal advice or claims, made-up statistics, defamation, "
        f"political/religious controversy, or misinformation. If a topic could go dark, pick a "
        f"safer, positive angle."
    )
    from bot.thinker import gemini_call
    raw = gemini_call(prompt, timeout=45)
    if not raw:
        return None
    try:
        raw = raw[raw.find("{"): raw.rfind("}") + 1]
        data = json.loads(raw)
        if data.get("scenes"):
            return data
    except Exception as ex:
        print(f"[script] scene JSON parse failed: {ex}")
    return None


def _fallback_scenes(topic: str, ctx: str):
    """Free, no-LLM: build scenes from Wikipedia + trend news context."""
    body = " ".join(x for x in (_wikipedia(topic), _clean(ctx)) if x).strip()
    sents = _sentences(body)

    if not sents:
        sents = [
            f"Here's something interesting about {topic}.",
            f"{topic} is trending everywhere right now.",
            "And the reason might surprise you.",
        ]

    # group sentences into N_SCENES scenes
    scenes, i = [], 0
    per = max(1, len(sents) // N_SCENES)
    while i < len(sents) and len(scenes) < N_SCENES:
        chunk = " ".join(sents[i:i + per])
        scenes.append(chunk)
        i += per
    # always end with a follow CTA
    cta = "Aage aur jaan-ne ke liye follow karo!" if config.LANG == "hi" \
        else "Follow for more!"
    scenes.append(cta)

    return {
        "title": f"{topic} | #Shorts",
        "description": f"{topic}\n\n{body[:160]}...",
        "tags": ["shorts", "trending", "facts", "viral"],
        "scenes": [{"narration": s, "keyword": _keywords(topic, s)} for s in scenes if s],
    }


# Hard safety net — clearly-harmful phrases that must NEVER be auto-uploaded.
# Kept phrase-based (not single ambiguous words) so it won't flag normal
# educational text like "killer whale" or "the immune system".
_UNSAFE = [
    "porn", "xxx", "erotic", "nude photo", "sex tape", "sexual content", "onlyfans",
    "beheading", "how to kill", "kill yourself", "suicide method", "self-harm",
    "rape", "molest", "pedophile", "child abuse",
    "nazi", "genocide", "ethnic cleansing", "racial slur",
    "how to make a bomb", "build a bomb", "how to make meth",
    "get rich quick", "guaranteed profit", "cure for cancer", "miracle cure",
]


def is_safe(data: dict) -> bool:
    """Final safety gate: reject a script that contains clearly unsafe content,
    no matter which niche the user picked. Returns False to block the upload."""
    text = " ".join(
        [data.get("title", ""), data.get("description", "")]
        + [s.get("narration", "") for s in data.get("scenes", [])]
    ).lower()
    return not any(bad in text for bad in _UNSAFE)


def generate(topic: str, context: str = "") -> dict:
    data = _gemini_scenes(topic, context) or _fallback_scenes(topic, context)

    # sanitize / clamp
    scenes = []
    for sc in data["scenes"][:N_SCENES + 1]:
        narr = _clean(sc.get("narration", ""))
        if narr:
            scenes.append({"narration": narr,
                           "narration_en": _clean(sc.get("narration_en", "")),
                           "keyword": (sc.get("keyword") or _keywords(topic, narr)).strip()})
    data["scenes"] = scenes or [{"narration": f"Facts about {topic}. Follow for more!",
                                 "keyword": topic}]

    title = data.get("title") or f"{topic} | #Shorts"
    if "#short" not in title.lower():
        title = (title[:88] + " #Shorts")
    data["title"] = title[:100]

    base_tags = ["shorts", "trending", "facts", "viral"]
    data["tags"] = (data.get("tags") or []) + base_tags
    data["tags"] = list(dict.fromkeys([t.strip() for t in data["tags"] if t.strip()]))[:12]

    if not data.get("description"):
        data["description"] = topic
    data["description"] += "\n\n#Shorts #trending #facts #viral"
    return data


if __name__ == "__main__":
    print(json.dumps(generate("Black holes", ""), indent=2, ensure_ascii=False))
