"""Story mode: original AI cartoon story -> cartoon images -> voice -> video + soundtrack.

Images come from Pollinations' free tier (1 image / ~45s per IP, sometimes busy),
so requests are paced and retried; a failed scene reuses the previous image.
"""
import os
import json
import time
import shutil
import urllib.parse
import requests
from moviepy import AudioFileClip
import config
from bot import voiceover, editor, soundtrack
from bot.thinker import gemini_call

DARK_GENRES = ("horror", "mystery", "suspense", "twist")
PACE = 50          # seconds between image requests (free-tier limit is 45s)
TRIES = 8

STYLE_DARK = ("Flat 2D cartoon animation style, hand-drawn TV cartoon look, NOT photorealistic, "
              "simple shapes, bold black outlines, flat cel-shaded colors, spooky night, "
              "dark blue and orange palette, vertical composition, no text")
STYLE_BRIGHT = ("Flat 2D cartoon animation style, hand-drawn TV cartoon look, NOT photorealistic, "
                "simple shapes, bold black outlines, flat cel-shaded colors, warm bright daylight, "
                "cheerful pastel palette, vertical composition, no text")


def mood_for(genre: str) -> str:
    g = (genre or "").lower()
    return "dark" if any(w in g for w in DARK_GENRES) else "bright"


def write_story(genre: str, ctx: str = "") -> dict:
    lang = "Hindi" if config.LANG == "hi" else "English"
    follow = ("aisi aur kahaniyon ke liye follow karo" if config.LANG == "hi"
              else "follow for more stories")
    prompt = (
        f"Write an ORIGINAL short {lang} '{genre}' story for a 40-50 second YouTube Short in cartoon "
        f"style. Audience: adults and teens. 100% family-safe: spooky is fine, but NO gore, violence, "
        f"self-harm, or adult content. Indian setting unless the genre needs otherwise. ONE main "
        f"character, never copy existing characters or stories. Context: {ctx or 'none'}\n"
        f"Return ONLY JSON: {{\"title\": \"...\", \"description\": \"...\", \"tags\": [\"...\"], "
        f"\"character\": \"<fixed English visual description of the main character: age, clothes, "
        f"hair, colors>\", \"scenes\": [{{\"narration\": \"<{lang}, 8-13 words>\", "
        f"\"narration_en\": \"<short English>\", \"image\": \"<English description of what we see>\"}}]}}\n"
        f"Exactly 7 scenes. Scene 1 = a hook that stops the scroll. Build tension scene by scene. "
        f"Last scene = a surprising ending plus '{follow}'. Title in {lang}, under 60 chars, ends "
        f"with #Shorts. description = 2 short lines in {lang}. tags = 8-12 lowercase search tags."
    )
    last = "no reply"
    for attempt in range(3):
        raw = gemini_call(prompt, timeout=60)
        try:
            data = json.loads(raw[raw.find("{"): raw.rfind("}") + 1]) if raw else None
        except Exception as ex:
            data = None
            last = f"bad JSON ({str(ex)[:60]})"
        if data is None:
            last = last if raw else "no reply"
        else:
            data["scenes"] = _normalize_scenes(data.get("scenes") or data.get("Scenes") or [])
            if len(data["scenes"]) >= 3:
                return data
            last = f"only {len(data['scenes'])} usable scenes"
        print(f"[story] attempt {attempt + 1}/3 unusable: {last}")
    raise RuntimeError(f"story: Gemini gave no usable story ({last})")


def _pick(d: dict, *keys) -> str:
    # Gemini sometimes renames keys (text/line/Narration...) -> accept any of them
    low = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = low.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _normalize_scenes(scenes) -> list:
    out = []
    for sc in scenes if isinstance(scenes, list) else []:
        if isinstance(sc, str):
            sc = {"narration": sc}
        if not isinstance(sc, dict):
            continue
        narr = _pick(sc, "narration", "text", "line", "voiceover", "dialogue", "script", "story")
        if not narr:
            continue
        out.append({"narration": narr,
                    "narration_en": _pick(sc, "narration_en", "english", "translation"),
                    "image": _pick(sc, "image", "image_prompt", "visual", "scene", "description")})
    return out


def _fit_frame(path):
    # crop the free-tier watermark strip, then cover-fit to the video frame
    from PIL import Image
    W, H = config.WIDTH, config.HEIGHT
    im = Image.open(path).convert("RGB")
    w, h = im.size
    im = im.crop((0, 0, w, int(h * 0.94)))
    s = max(W / im.width, H / im.height)
    im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    l, t = (im.width - W) // 2, (im.height - H) // 2
    im.crop((l, t, l + W, t + H)).save(path, quality=92)


def _image(prompt: str, path: str, seed: int) -> bool:
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
           + f"?width={config.WIDTH}&height={config.HEIGHT}&nologo=true&seed={seed}&model=flux")
    for a in range(TRIES):
        try:
            r = requests.get(url, timeout=180)
            if r.ok and r.headers.get("content-type", "").startswith("image"):
                with open(path, "wb") as f:
                    f.write(r.content)
                _fit_frame(path)
                return True
            print(f"[story] image http {r.status_code} (try {a + 1}/{TRIES})")
        except Exception as ex:
            print(f"[story] image error (try {a + 1}/{TRIES}): {ex}")
        time.sleep(PACE)
    return False


def build(story: dict, base: str, genre: str):
    """Make the full video. Returns the mp4 path."""
    mood = mood_for(genre)
    style = STYLE_DARK if mood == "dark" else STYLE_BRIGHT
    seed = abs(hash(story.get("title", ""))) % 100000
    scenes = []
    for i, sc in enumerate(story["scenes"]):
        voice = f"{base}_s{i}_voice.mp3"
        words = voiceover.make_voiceover(sc["narration"], voice)
        scenes.append({"narration": sc["narration"], "narration_en": sc.get("narration_en", ""),
                       "image": sc.get("image", ""), "voice_path": voice,
                       "visual_path": f"{base}_s{i}.jpg", "visual_kind": "image", "words": words,
                       "dur": max(AudioFileClip(voice).duration - 0.02, 0.5)})
    # too long -> drop middle scenes; the hook (first) and ending (last) always stay
    while len(scenes) > 3 and sum(s["dur"] for s in scenes) > config.MAX_SECONDS:
        dropped = scenes.pop(len(scenes) // 2)
        print(f"[story] over {config.MAX_SECONDS}s, dropped a middle scene: {dropped['narration'][:40]}")

    last_img = None
    for i, sc in enumerate(scenes):
        p = f"{style}. {sc['image']}. Main character: {story.get('character', '')}"
        if i:
            time.sleep(PACE)
        if _image(p, sc["visual_path"], seed):
            last_img = sc["visual_path"]
        elif last_img:
            shutil.copy(last_img, sc["visual_path"])
            print(f"[story] scene {i}: image failed, reusing previous")
        else:
            print(f"[story] scene {i}: image failed, plain background")
    if not any(os.path.exists(s["visual_path"]) for s in scenes):
        raise RuntimeError("story: no images could be generated")

    raw = f"{base}_raw.mp4"
    editor.build_slideshow(scenes, raw, max_seconds=config.MAX_SECONDS + 1)
    wav = soundtrack.make([s["dur"] for s in scenes], f"{base}_bg.wav", mood)
    out = f"{base}.mp4"
    soundtrack.mix_into(raw, wav, out)
    return out
