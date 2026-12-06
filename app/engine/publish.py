"""What an approved Short needs to be posted: titles, a description, hashtags and a cover image.

One paid text request writes the words and plans the cover. The cover follows the Shorts thumbnail playbook made on
the Jestr campaigns (vault: 09 - Resources, Thumbnail Bible), with the 2026-09-25 correction that text is never drawn
by the model:

- The picture is GENERATED (GPT Image 2, through Higgsfield, 9:16, quality high), always from a real reference: a
  frame of the Short's own footage of its main game. No reference, no cover.
- It is led by the game's own subject, re-posed HUGE (the lower 70 percent of the frame) on a bright background tied
  to the video's hook, with a tight rim light. The channel character is not on it. Another game is never drawn: a comparison is made with
  the words only.
- 2 to 4 words of text on two lines, written by a pass of their own (candidates, then a cold reader picks), set here
  in the house fonts. The lines are one block of equal weight: every line is drawn the same width.
- The text sits BEHIND the subject: a second paid step (Higgsfield's background remover, 1 credit) cuts the subject
  out of the picture, the text is drawn on the picture, and the subject is laid back over it. The block is placed
  from where the subject really is: as low as it can go with the subject hiding only a little of it (LINE_HIDDEN,
  LETTER_HIDDEN, BLOCK_HIDDEN), narrowing when it has to. The picture and its cutout are kept, so the words can be
  changed afterwards for nothing (the engine's set_cover_words). A subject that stops short of SUBJECT_TOP is zoomed in on first, from the
  bottom edge, so it takes the space. No usable cutout: the text is drawn on top, as before.
  One line is the punch line, in the accent colour (warm red) with a white keyline; the rest are white. Every line
  has a heavy black outline and a drop shadow.
- Letters-only lines are set in the Crimson Oni brush face; a line with a digit in it is set in Montserrat Black.
Each line is measured as drawn (ffmpeg's bbox) and sized to fit the width.

The picture and its cutout cost Higgsfield credits (about 4.5): quoted first and counted in the day's cover
spend, which is kept for the record only. Nothing caps it, by the day or by the picture: each cover is one the user
chose to make (Richard, 2026-12-05).

Nothing personal goes in either request: the script, the source title, the shot list, one frame of game footage.
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

from . import assemble, house, openrouter, procs, sfx, voice

WIDTH, HEIGHT = 1080, 1920
TITLES = 5
COVERS = 1
TITLE_CHARS = 70            # YouTube shows about this much of a Short's title
MOST_LINES = 3
MOST_WORDS = 3
LINE_CHARS = 12
TEXT_WIDTH = 940            # the width of the text block: every line is drawn exactly this wide
TEXT_TOP = 215              # inside the 2:3 shelf crop (150 to 1770); where the block starts when the subject's place is unknown
TEXT_HIGH, TEXT_LOW = 180, 440   # the range the block's top may sit in when it is placed behind the subject
LINE_HIDDEN = 0.16          # the most of one line the subject may hide
LETTER_HIDDEN = 0.6         # the most of any one letter's width of a line the subject may hide: no letter goes missing
BLOCK_HIDDEN = 0.09         # the most of the whole block the subject may hide
NARROWER = (1.0, 0.9, 0.8, 0.7)  # the block's width, tried in this order until the subject hides little enough
MAP_W, MAP_H = 108, 192     # the subject's outline is read on a grid this size
SUBJECT_TOP = 600           # where the subject's head should reach; a subject that stops lower is zoomed in on
MOST_ZOOM = 1.2             # the most the picture is zoomed (from its bottom edge) to get it there
BLOCK_HEIGHT = 660          # the tallest the whole block may be; past this the block narrows, lines staying equal
LINE_HEIGHT = 400           # the tallest one line may be
LINE_GAP = 30
OUTLINE = 0.075             # the black outline, as a share of the average line height
WORD_IDEAS = 10             # cover-word candidates the words pass writes before one is picked
LINE_RATIO = 2.4            # the longer line may have at most this many times the letters of the shorter
_COVER = house.get()["cover"]
ACCENT = _COVER["accent"] if re.fullmatch(r"0x[0-9A-Fa-f]{6}", _COVER["accent"]) else house.ACCENT   # the brand's one accent (house.json)
COLORS = {"white": "white", "crimson": ACCENT, "yellow": "0xFFD400", "black": "black"}   # what a line can be set in by hand
# The brush face is the owner's own display font, named in house.json. A copy of the app without one sets every line in the clean face.
CLEAN_FONT = "Montserrat-Black.otf"
def _brush_file() -> Optional[Path]:
    """The owner's display font: shipped in this build's fonts folder, or kept in the data folder from a build that had it."""
    name = _COVER["brush_font"]
    if not name.lower().endswith(".otf") or "/" in name or "\\" in name:
        return None
    for folder in (sfx.assets("fonts"), house.fonts_dir()):
        if folder is not None and (folder / name).is_file():
            return folder / name
    return None


BRUSH_FONT = _COVER["brush_font"] if _brush_file() is not None else CLEAN_FONT
FONTS = {"brush": BRUSH_FONT, "clean": CLEAN_FONT}             # the faces a line can be set in by hand
SCALE_MIN, SCALE_MAX = 0.5, 1.4   # how far the block can be made smaller or bigger by hand
SHIFT_MOST = 400            # how far (pixels) the block can be moved up or down by hand
BRUSH_ONLY = re.compile(r"[A-Z !?'&.,:-]+")
IMAGE_MODEL = "gpt_image_2"  # the only thumbnail model (locked 2026-08-06)
IMAGE_LABEL = "Higgsfield · GPT Image 2"
OPEN_IMAGE_MODEL = "openai/gpt-image-2"   # the same model bought through OpenRouter, for an owner with no Higgsfield
OPEN_IMAGE_LABEL = "OpenRouter · GPT Image 2"
CUTOUT_MODEL = "image_background_remover"   # cuts the subject out, so the text can go behind it (quotes 1 credit)
MOST_DIRECTION = 600        # letters of the user's own direction for a cover that is made again
REFERENCE_WIDTH = 1280
PLATE_TIMEOUT = 600
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PROMPT = """You prepare a finished short-form gaming video (YouTube Shorts, TikTok, Reels) for posting. You get its script, the title of the video it was based on, what its games are, and its numbered shots (the words spoken during each, what the picture shows, which game it is about and that game's role).

Reply with JSON only, no code fence:
{"titles": ["5 different titles"],
 "description": "2 or 3 short sentences",
 "hashtags": ["6 to 8 hashtags, each starting with #"],
 "cover": {"shot": number, "subject": "who or what from the game leads the picture", "scene": "the background, one sentence", "lines": ["1 or 2 short lines of cover text"], "punch": number of the line that is the punch line (1 = first)}}

Titles:
- Each under 70 characters, written the way a person talks, and each takes a different angle (the claim, the question, the number, the comparison, the stake).
- Name the game the way people search for it ("GTA 6", not "Grand Theft Auto VI").
- Only say what the script says. No invented facts, no "you won't believe", no ALL CAPS titles, no emoji, no hashtags inside the title.
- Never reuse the source video's title or its distinctive wording.
Description:
- Says what the video covers and ends with a question that invites a comment. Plain words. No links, no hashtags.
- Written in the channel's own voice, straight to the viewer. Never describe the video from outside ("a player explains", "this video covers", "the narrator says").
Hashtags:
- The game first, then the topic, then broad ones (#gaming, #shorts). No spaces inside a hashtag.
- A month or year in a title or hashtag comes from the script or from "today", never from a guess.
Cover: a picture is generated from a frame of the shot you pick, then your text is set on it.
- "shot" is the shot of the MAIN game that shows its most recognisable character, creature, vehicle or place most clearly. Never a shot of another game, a logo, a text card or a menu.
- "subject" names what in that shot leads the picture, in plain words a painter could follow ("the armoured knight with the greatsword", "the red sports car"). Something that is really in that shot. Never a character from another game, never a real person.
- "scene" is the ONE dramatic thing happening behind the subject, tied to what this video is about (the stake, the threat, the disaster, the prize), exaggerated and readable in a glance, in one dominant bold colour ("the city skyline under a wall of police lights", "a storm breaking over the stadium"). Only things that belong in this game's own world: no monsters, magic or symbols the game does not have. No text or logos in it.
- "lines": 1 or 2 lines, at most 3 words in all, each line at most 12 characters, in CAPITALS. Curiosity or stakes ("SLEPT ON", "STOP HIM"), never a description of the video, never the words of the title, never the verdict. A comparison with another game is made here, in words ("LIKE ZELDA?"), never in the picture.
- "punch" is the one line that carries the point; it is drawn largest.
Never use the long dash character anywhere."""


# Added to the requests when the user wrote what the cover should be (the box beside Make again).
DIRECTION_RULE = """
"editor_direction" in the request is the editor's own instruction for the COVER. Follow it over your own judgement wherever it applies: which shot, which subject, what scene, what words. It changes nothing about the titles, the description or the hashtags unless it says so."""


def direction_of(v: Any) -> str:
    """The user's direction for a cover, tidied. Raises ValueError in plain words."""
    if v is None:
        return ""
    if not isinstance(v, str):
        raise ValueError("The direction for the cover must be text.")
    return " ".join(v.split())[:MOST_DIRECTION]


class PublishError(openrouter.ModelError):
    """The kit could not be made. Plain words, shown to the user as is. `credits` is what was spent before it failed."""

    credits = 0.0


def _clean(v: Any, limit: int) -> str:
    return " ".join(str(v or "").replace("—", ", ").replace("–", "-").split())[:limit]


def parse(text: str, shot_count: int) -> dict[str, Any]:
    """The model's reply -> {"titles", "description", "hashtags", "covers": [{"shot" (from 0), "lines", "punch" (from 0),
    "subject", "scene"}]} (one cover at most). Raises PublishError when there is no usable title."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        raw = json.loads(t)
    except ValueError:
        raise PublishError("The model's titles and description were not in the expected format.") from None
    if not isinstance(raw, dict):
        raise PublishError("The model's titles and description were not in the expected format.")
    titles: list[str] = []
    for x in raw.get("titles") or []:
        title = _clean(x, 100).strip('"')
        if title and len(title) <= TITLE_CHARS and title.lower() not in {y.lower() for y in titles}:
            titles.append(title)
    if not titles:
        raise PublishError("The model wrote no usable title.")
    tags: list[str] = []
    for x in raw.get("hashtags") or []:
        tag = "#" + re.sub(r"[^A-Za-z0-9_]", "", str(x))
        if len(tag) > 1 and tag.lower() not in {y.lower() for y in tags}:
            tags.append(tag)
    covers: list[dict[str, Any]] = []
    for c in [raw.get("cover")] + list(raw.get("covers") or []):
        if not isinstance(c, dict):
            continue
        n = c.get("shot")
        lines = [re.sub(r"[^A-Z0-9 !?'&.,:%$+-]", "", _clean(x, 40).upper()).strip() for x in (c.get("lines") or []) if isinstance(x, str)]
        lines = [x for x in lines if x and len(x) <= LINE_CHARS + 2][:MOST_LINES]
        while len(lines) > 1 and sum(len(x.split()) for x in lines) > MOST_WORDS + 1:
            lines.pop()
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= shot_count or not lines or any(o["shot"] == n - 1 for o in covers):
            continue
        punch = c.get("punch")
        punch = punch - 1 if isinstance(punch, int) and not isinstance(punch, bool) and 1 <= punch <= len(lines) else max(range(len(lines)), key=lambda i: -len(lines[i]))
        covers.append({"shot": n - 1, "lines": lines, "punch": min(punch, len(lines) - 1), "subject": _clean(c.get("subject"), 160), "scene": _clean(c.get("scene"), 240)})
    return {"titles": titles[:TITLES], "description": _clean(raw.get("description"), 600), "hashtags": tags[:8], "covers": covers[:COVERS]}


WORDS_PROMPT = """You write the 2 to 4 words that go on the cover image of a short-form gaming video (YouTube Shorts, TikTok, Reels). The cover is seen about the size of a postage stamp, in a wall of other gaming covers, for under a second, by someone who has NOT seen the video and knows nothing about it. Your words must make that person stop and need the answer. You get the script, the games, and the titles already written.

Write """ + str(WORD_IDEAS) + """ candidates, then reply with JSON only, no code fence:
{"ideas": [{"lines": ["TOP LINE", "BOTTOM LINE"], "punch": 1 or 2, "angle": "which angle below"}]}

Hard rules for every candidate:
- Exactly 2 lines, 2 to 4 words in all, CAPITALS. Each line is 3 to 11 characters. The two lines are drawn the same width, so keep their letter counts close: a line with far fewer letters is drawn far bigger.
- Each line is one idea. Never break inside a name or a number.
- A stranger must understand it with zero context. No inside references, no fragments that only make sense after watching, no pronouns without a subject ("IT", "THEY", "THIS").
- At least one concrete anchor from the video: the game's short name, a number with its unit, a price, a date, a platform, a named thing. Then the tension.
- True to the script. Never a claim the script does not make. A question is allowed when the script really leaves it open.
- It adds to the titles; it never repeats a title's wording (the game's name excepted).
- No filler ("WOW", "CRAZY", "INSANE", "OMG", "WATCH THIS"), no emoji, no hashtags.
- "punch" is the line that carries the tension; it is drawn in the accent colour.
Spread the candidates over these angles, at least six different ones:
- the number ("ONLY / 30 FPS"), the price ("$700 / FOR THIS?"), the stake ("DELAYED / AGAIN"), the contradiction ("PRO BUT / SLOWER"), the warning ("DON'T BUY / YET"), the open question ("GTA 6 / ON PC?"), the comparison in words ("BEATS / ELDEN RING?"), the reversal ("THEY / LIED" only when the script names who), the loss ("CUT FROM / GTA 6").
Never use the long dash character anywhere."""

JUDGE_PROMPT = """You pick the cover text for a short-form gaming video. You are a stranger scrolling a wall of gaming Shorts: you have not seen this video. You get the script (to check truth only) and numbered candidates, each two lines.

Score each candidate out of 10 on three things: CLEAR (understood in half a second with zero context), PULL (it opens a question you need answered, or names a stake you care about), TRUE (the script supports it). A candidate that is vague, a fragment, or needs the video to make sense scores 0 on CLEAR. A candidate the script does not support scores 0 on TRUE and can never win.

Reply with JSON only, no code fence: {"best": number, "next": [two more numbers, best first]}"""


def _line(v: Any) -> str:
    return re.sub(r"[^A-Z0-9 !?'&.,:%$+-]", "", _clean(v, 40).upper()).strip()


def parse_words(text: str) -> list[dict[str, Any]]:
    """The words pass's reply -> usable candidates [{"lines": [top, bottom], "punch": from 0}], in the order written:
    two lines, short enough, and close enough in length to be drawn the same width without one of them shrinking away."""
    try:
        raw = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    except ValueError:
        return []
    out: list[dict[str, Any]] = []
    for c in (raw.get("ideas") if isinstance(raw, dict) else None) or []:
        if not isinstance(c, dict):
            continue
        lines = [_line(x) for x in (c.get("lines") or []) if isinstance(x, str)]
        lines = [x for x in lines if x]
        if len(lines) != 2 or not all(2 <= len(x) <= LINE_CHARS for x in lines) or sum(len(x.split()) for x in lines) > MOST_WORDS + 1:
            continue
        a, b = sorted(len(x.replace(" ", "")) for x in lines)
        if b > a * LINE_RATIO or any(o["lines"] == lines for o in out):
            continue
        punch = c.get("punch")
        out.append({"lines": lines, "punch": punch - 1 if punch in (1, 2) and not isinstance(punch, bool) else 1})
    return out


def parse_pick(text: str, count: int) -> list[int]:
    """The judge's reply -> candidate numbers from 0, best first, no repeats. Empty when it could not be read."""
    try:
        raw = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    except ValueError:
        return []
    if not isinstance(raw, dict):
        return []
    order: list[int] = []
    for n in [raw.get("best")] + list(raw.get("next") if isinstance(raw.get("next"), list) else []):
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= count and n - 1 not in order:
            order.append(n - 1)
    return order


def cover_words(script: str, games_line: str, titles: list[str], model: str, direction: str = "") -> dict[str, Any]:
    """The cover's words, as their own job: one request writes candidates, a second (a cold reader) picks. Returns
    {"lines", "punch", "others": [[top, bottom], ...], "cost"}; "lines" is empty when no candidate was usable."""
    task = json.dumps(dict({"games": games_line, "script": script, "titles": titles}, **({"editor_direction": direction} if direction else {})), ensure_ascii=False)
    reply = openrouter.chat({"model": model, "temperature": 0.9, "messages": [{"role": "system", "content": WORDS_PROMPT + (DIRECTION_RULE if direction else "")}, {"role": "user", "content": task}]})
    ideas, cost = parse_words(reply["text"]), float(reply["cost"] or 0.0)
    if not ideas:
        return {"lines": [], "punch": 0, "others": [], "cost": cost}
    order: list[int] = []
    if len(ideas) > 1:
        try:
            judged = openrouter.chat({"model": model, "temperature": 0.2, "messages": [{"role": "system", "content": JUDGE_PROMPT}, {"role": "user", "content": json.dumps(
                {"script": script, "candidates": [{"n": i + 1, "lines": c["lines"]} for i, c in enumerate(ideas)]}, ensure_ascii=False)}]})
            order, cost = parse_pick(judged["text"], len(ideas)), cost + float(judged["cost"] or 0.0)
        except openrouter.ModelError:
            pass                                  # the pick is a nicety: without it the first candidate stands
    order += [i for i in range(len(ideas)) if i not in order]
    best = ideas[order[0]]
    return {"lines": best["lines"], "punch": best["punch"], "others": [ideas[i]["lines"] for i in order[1:5]], "cost": cost}


def ask(source_title: str, script: str, games_line: str, shots: list[dict[str, Any]], model: str, direction: str = "") -> dict[str, Any]:
    """The paid text requests: one for the kit and the cover's plan, then the words pass for the cover's text (two
    small ones). Returns the parsed kit plus "cost", "tokens_in", "tokens_out". A failed words pass costs the cover
    nothing: the first request's own lines stand."""
    task = {"today": date.today().isoformat(), "source_title": source_title, "games": games_line, "script": script,
            "shots": [{"n": i + 1, "words": s.get("words", ""), "shows": s.get("scene") or s.get("what") or "", "about": s.get("subject") or "", "role": s.get("role") or ""}
                      for i, s in enumerate(shots) if s.get("file") and not s.get("missing") and not s.get("clip")]}
    if direction:
        task["editor_direction"] = direction
    reply = openrouter.chat({"model": model, "temperature": 0.7, "messages": [
        {"role": "system", "content": PROMPT + (DIRECTION_RULE if direction else "")}, {"role": "user", "content": json.dumps(task, ensure_ascii=False)}]})
    kit = dict(parse(reply["text"], len(shots)), cost=reply["cost"], tokens_in=reply["tokens_in"], tokens_out=reply["tokens_out"])
    if kit["covers"]:
        try:
            words = cover_words(script, games_line, kit["titles"], model, direction)
        except openrouter.ModelError:
            words = {"lines": [], "cost": 0.0}
        kit["cost"] = float(kit["cost"] or 0.0) + words["cost"]
        if words["lines"]:
            kit["covers"][0].update(lines=words["lines"], punch=words["punch"], others=words["others"])
    return kit


def _run(args: list[str], cwd: Path, timeout: float = 120) -> subprocess.CompletedProcess:
    return procs.run([assemble._ffmpeg(), "-hide_banner", "-nostdin", *args], capture_output=True, timeout=timeout, text=True, encoding="utf-8",
                     errors="replace", cwd=str(cwd), stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def font_for(line: str) -> str:
    """The brush face for a line of letters; the clean face as soon as a digit or a sign it draws badly is in it."""
    return BRUSH_FONT if BRUSH_ONLY.fullmatch(line) else CLEAN_FONT


def measure(work: Path, line: str, font: str, size: int = 200) -> Optional[tuple[int, int, int, int]]:
    """(width, height, dx, dy) in pixels of a line's ink as ffmpeg draws it at `size`: dx and dy are how far the ink
    starts from the point the text was drawn at. None when it could not be measured."""
    (work / "m.txt").write_text(line, encoding="utf-8")
    p = _run(["-f", "lavfi", "-i", f"color=black:s={size * 14}x{size * 3}", "-frames:v", "1",
              "-vf", f"drawtext=fontfile=fonts/{font}:textfile=m.txt:fontsize={size}:fontcolor=white:x={size}:y={size // 2},bbox", "-f", "null", "-"], work, 60)
    m = re.search(r"x1:(\d+) x2:\d+ y1:(\d+) y2:\d+ w:(\d+) h:(\d+)", p.stderr or "")
    return (int(m.group(3)), int(m.group(4)), int(m.group(1)) - size, int(m.group(2)) - size // 2) if m and int(m.group(3)) > 0 else None


def layout(sizes: list[Optional[tuple[int, ...]]], measured_at: int = 200, top: int = TEXT_TOP, widest: float = TEXT_WIDTH,
           block: float = BLOCK_HEIGHT, line: float = LINE_HEIGHT) -> list[dict[str, int]]:
    """Where each line goes: [{"size": font size, "x", "y", "w", "h" (the ink's box), "tx", "ty" (where to draw the
    text so its ink lands there), "border"}]. The lines form one block: EVERY line is drawn the same width, so a
    one-word line under a two-word line is as wide as both words together. That width is `widest`, less when the
    block would pass `block` or a line would pass `line` in height. Stacked from `top`, centred."""
    boxes = [(tuple(g) + (0, 0))[:4] if g else (measured_at * 6, measured_at, 0, 0) for g in sizes]  # unmeasured: assume a wide line
    if not boxes:
        return []
    room = block - LINE_GAP * (len(boxes) - 1)
    width = min([widest, room / sum(h0 / w0 for w0, h0, _x, _y in boxes)] + [line * w0 / h0 for w0, h0, _x, _y in boxes])
    rows: list[dict[str, int]] = []
    y = top
    for w0, h0, dx, dy in boxes:
        size = int(measured_at * width / w0)
        k = size / measured_at
        w, h = round(w0 * k), round(h0 * k)
        x = (WIDTH - w) // 2
        rows.append({"size": size, "x": x, "y": y, "w": w, "h": h, "tx": x - round(dx * k), "ty": y - round(dy * k)})
        y += h + LINE_GAP
    border = max(8, round(sum(r["h"] for r in rows) / len(rows) * OUTLINE))
    return [dict(r, border=border) for r in rows]


def fill(zoom: float = 1.0) -> str:
    """The filter that fills the cover with a picture. Zoomed, it grows from the bottom edge, centred: the top and
    the sides are what is cropped away, so a subject standing on the bottom edge gets bigger and taller."""
    w, h = round(WIDTH * zoom / 2) * 2, round(HEIGHT * zoom / 2) * 2
    return f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={WIDTH}:{HEIGHT}:(iw-{WIDTH})/2:ih-{HEIGHT}"


def subject_top(matte: list[bytes]) -> int:
    """How far down the cover (pixels) the subject starts: the first row it really occupies, not a stray speck."""
    return next((i * HEIGHT // MAP_H for i, row in enumerate(matte) if sum(b > 127 for b in row) >= 4), HEIGHT)


def zoom_for(matte: list[bytes]) -> float:
    """How much to zoom the picture so its subject reaches SUBJECT_TOP: 1.0 when it already does."""
    top = subject_top(matte)
    return 1.0 if top <= SUBJECT_TOP or top >= HEIGHT else min(MOST_ZOOM, (HEIGHT - SUBJECT_TOP) / (HEIGHT - top))


def subject_map(cutout: Path, plate: Path, work: Path, zoom: float = 1.0) -> Optional[list[bytes]]:
    """Where the subject is on the finished cover: MAP_H rows of MAP_W bytes, above 127 where the cutout is solid.
    None when the cutout cannot be used: unreadable, another shape than the picture, or not a cutout of one subject
    (nearly empty, or nearly the whole frame)."""
    shapes = []
    for f in (cutout, plate):
        try:
            m = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", _run(["-i", str(f)], work, 30).stderr or "")
        except (OSError, subprocess.TimeoutExpired):
            return None
        if not m:
            return None
        shapes.append(int(m.group(1)) / int(m.group(2)))
    if abs(shapes[0] - shapes[1]) > 0.01 * shapes[1]:
        return None
    out = work / "matte.gray"
    out.unlink(missing_ok=True)
    try:
        _run(["-i", str(cutout), "-vf", f"format=rgba,alphaextract,{fill(zoom)},scale={MAP_W}:{MAP_H}:flags=area", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-y", str(out)], work, 60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    raw = out.read_bytes() if out.is_file() else b""
    if len(raw) != MAP_W * MAP_H or not 0.05 <= sum(b > 127 for b in raw) / len(raw) <= 0.75:
        return None
    return [raw[i * MAP_W:(i + 1) * MAP_W] for i in range(MAP_H)]


def hidden(matte: list[bytes], x: int, y: int, w: int, h: int) -> float:
    """The share of a box (in cover pixels) that the subject covers."""
    c0, c1 = max(0, x * MAP_W // WIDTH), min(MAP_W, -(-(x + w) * MAP_W // WIDTH))
    r0, r1 = max(0, y * MAP_H // HEIGHT), min(MAP_H, -(-(y + h) * MAP_H // HEIGHT))
    cells = [b > 127 for row in matte[r0:r1] for b in row[c0:c1]]
    return sum(cells) / len(cells) if cells else 0.0


def worst_letter(matte: list[bytes], r: dict[str, int]) -> float:
    """The most the subject hides of any letter-wide slice of a line (a slice is about one letter: 0.55 of the line's height)."""
    wide = max(20, round(r["h"] * 0.55))
    return max((hidden(matte, x, r["y"], wide, r["h"]) for x in range(r["x"], max(r["x"] + 1, r["x"] + r["w"] - wide + 1), max(10, wide // 3))), default=0.0)


def fit(sizes: list[Optional[tuple[int, ...]]], matte: list[bytes]) -> list[dict[str, int]]:
    """The text block placed for THIS picture, to sit behind its subject: as low as it can go (so the subject's head
    breaks into it) with no line more than LINE_HIDDEN covered, no letter of it more than LETTER_HIDDEN, and the
    block no more than BLOCK_HIDDEN. Full width
    first; narrower only when the subject leaves no such place. No place at all: the narrowest block at the top."""
    rows: list[dict[str, int]] = []
    for scale in NARROWER:
        for top in range(TEXT_LOW, TEXT_HIGH - 1, -10):
            rows = layout(sizes, top=top, widest=TEXT_WIDTH * scale)
            lost = [hidden(matte, r["x"], r["y"], r["w"], r["h"]) for r in rows]
            area = sum(r["w"] * r["h"] for r in rows) or 1
            if max(lost, default=0.0) <= LINE_HIDDEN and all(worst_letter(matte, r) <= LETTER_HIDDEN for r in rows) and sum(v * r["w"] * r["h"] for v, r in zip(lost, rows)) / area <= BLOCK_HIDDEN:
                return rows
    return rows


def sharpest(src: Path, start: float, length: float, work: Path, tries: int = 5) -> float:
    """The moment of a shot to use as a still: of a few frames spread across it, the one with the most detail (the
    largest as a JPEG), which keeps motion blur and fades off the cover. The middle when nothing could be read."""
    best, size = start + length / 2, 0
    for k in range(tries):
        at = start + length * (k + 0.5) / tries
        probe = work / "probe.jpg"
        try:
            p = _run(["-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", "-y", str(probe)], work, 60)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if p.returncode == 0 and probe.is_file() and probe.stat().st_size > size:
            best, size = at, probe.stat().st_size
    return best


# -- the cover ------------------------------------------------------------------------------------
Reserve = Callable[[float], None]


def plate_prompt(game: str, subject: str, scene: str, direction: str = "") -> str:
    """What the image model is asked for: the playbook's re-pose, with no text in the picture."""
    game = game or "a video game"
    subject = subject or "the main character or subject shown in the reference"
    scene = (scene or "a bright radial burst of light in the game's own colours").rstrip(" .")
    return (f"Vertical 9:16 mobile thumbnail artwork for a video about the video game {game}. "
            f"Main subject: {subject}, taken from the reference image. Use the reference ONLY for the subject's design (appearance, outfit, gear, colours) and the game's art style; "
            "do NOT copy the reference's background, camera framing, interface, subtitles, on-image text or emblems. "
            "Re-pose the subject in a new, extreme, dynamic action stance, HUGE and close to the camera: it fills the full width of the frame and the LOWER 70 percent of its height, cut off at the waist or chest by the bottom edge, its head reaching up to about one third of the way down from the top, "
            "shot from a low angle with a wide lens so the nearest hand, weapon or front end lunges toward the viewer, with an intense, exaggerated expression or motion. "
            "Light it hard: a strong key light, a tight bright rim light all around its outline and a glowing halo right behind it, so its silhouette snaps off the background even at postage-stamp size. "
            f"Background: {scene}. One dominant, saturated colour that is the opposite of the subject's own colours, simple big shapes, slightly out of focus, far more dramatic than real gameplay. "
            "Maximum contrast and saturation, bold and loud like a blockbuster poster; it must stand out in a wall of other thumbnails and read at very small size. "
            "Keep the top 30 percent of the frame free of the subject, and keep the background behind and above its head simple and darker, with no small detail. "
            + (f"The editor's own direction for this picture, which wins wherever it differs from the above: {direction.rstrip(' .')}. " if direction else "")
            + "Absolutely no text, letters, numbers, logos, watermarks, borders or interface anywhere in the image. Family-friendly, clean.")


class Plates(voice.Higgsfield):
    """The paid picture service: the same signed-in Higgsfield program the voice uses. Tests replace this object."""

    label = IMAGE_LABEL

    def _params(self, text: str) -> list[str]:
        return [IMAGE_MODEL, "--prompt", text, "--aspect_ratio", "9:16", "--resolution", "1k", "--quality", "high"]

    def generate(self, text: str, dest: Path, reference: Optional[Path] = None) -> None:  # type: ignore[override]
        """Buy one picture made from `reference` and save it at `dest`."""
        data = self._run(["generate", "create", *self._params(text), "--image", str(reference), "--wait", "--wait-timeout", "8m"], PLATE_TIMEOUT)
        job = data[0] if isinstance(data, list) and data else data
        url = job.get("result_url") if isinstance(job, dict) else None
        status = str(job.get("status") or "unknown") if isinstance(job, dict) else "unknown"
        if status == "nsfw":
            raise PublishError("Higgsfield's filter refused this picture (it does that to some game art for no good reason). Make again usually gets through.")
        if status != "completed" or not isinstance(url, str) or not url.startswith("https://"):
            raise PublishError(f"Higgsfield did not finish the cover picture (status: {status}).")
        self.fetch(url, dest)

    def quote_cutout(self, image: Path) -> float:
        data = self._run(["generate", "cost", CUTOUT_MODEL, "--image", str(image)], voice.QUOTE_TIMEOUT)
        v = data.get("credits") if isinstance(data, dict) else None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise PublishError("Higgsfield did not give a price for the cutout.")
        return float(v)

    def cutout(self, image: Path, dest: Path) -> None:
        """Buy the subject of `image` cut out of its background, as a picture with a see-through background at `dest`."""
        data = self._run(["generate", "create", CUTOUT_MODEL, "--image", str(image), "--wait", "--wait-timeout", "5m"], PLATE_TIMEOUT)
        job = data[0] if isinstance(data, list) and data else data
        url = job.get("result_url") if isinstance(job, dict) else None
        if not isinstance(job, dict) or job.get("status") != "completed" or not isinstance(url, str) or not url.startswith("https://"):
            raise PublishError("Higgsfield did not finish the cutout.")
        self.fetch(url, dest)


class OpenPlates:
    """The cover picture bought through OpenRouter: the same model, for an owner who has no Higgsfield. It is paid in
    dollars (`dollars`), and its price is known only once the picture is made, so `generate` returns it. OpenRouter
    sells no cutout, so the words are drawn on top of the picture. Tests replace this object."""

    name = "OpenRouter"
    label = OPEN_IMAGE_LABEL
    dollars = True

    def quote(self, text: str) -> float:
        return 0.0

    def generate(self, text: str, dest: Path, reference: Optional[Path] = None) -> float:
        """Buy one picture made from `reference`, save it at `dest`, and return what it cost in dollars."""
        body: dict[str, Any] = {"model": OPEN_IMAGE_MODEL, "prompt": text, "aspect_ratio": "9:16", "quality": "high", "n": 1, "output_format": "png"}
        if reference is not None:
            body["input_references"] = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(reference.read_bytes()).decode("ascii")}}]
        reply = openrouter.image(body)
        items = reply.get("data") if isinstance(reply, dict) else None
        first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        cost = (reply.get("usage") or {}).get("cost") if isinstance(reply, dict) and isinstance(reply.get("usage"), dict) else None
        spent = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else 0.0
        packed, url = first.get("b64_json"), first.get("url")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(packed, str) and packed:
            try:
                dest.write_bytes(base64.b64decode(packed, validate=False))
            except (ValueError, OSError):
                raise PublishError("OpenRouter sent a cover picture that could not be read.") from None
        elif isinstance(url, str) and url.startswith("https://"):
            try:
                with urllib.request.urlopen(urllib.request.Request(url), timeout=120) as r:
                    dest.write_bytes(r.read())
            except (urllib.error.URLError, TimeoutError, OSError):
                e = PublishError("The cover picture was made and paid for, but it could not be downloaded. Check the connection; Make again buys a new one.")
                e.credits = spent
                raise e from None
        else:
            raise PublishError("OpenRouter did not finish the cover picture. Make again usually gets through.")
        if dest.stat().st_size < 2000:
            raise PublishError("OpenRouter sent a cover picture that could not be read.")
        return spent

    def quote_cutout(self, image: Path) -> float:
        raise voice.VoiceError("OpenRouter sells no cutout.", retry=False)

    def cutout(self, image: Path, dest: Path) -> None:
        raise voice.VoiceError("OpenRouter sells no cutout.", retry=False)


def reference(shot: dict[str, Any], work: Path) -> Path:
    """The real picture the cover is generated from: the sharpest frame of the shot's own footage, as a JPEG."""
    src = Path(str(shot.get("file") or ""))
    if not src.is_file():
        raise PublishError("The footage for this cover's picture is no longer on this PC, and a cover is never made without a real reference.")
    work.mkdir(parents=True, exist_ok=True)
    at = sharpest(src, float(shot.get("at") or 0.0), max(0.0, float(shot["end"]) - float(shot["start"])), work)
    crop = shot.get("crop")
    chain = ([f"crop={crop}"] if isinstance(crop, str) and re.fullmatch(r"\d+:\d+:\d+:\d+", crop) else []) + [f"scale='min({REFERENCE_WIDTH},iw)':-2:flags=lanczos"]
    out = work / "reference.jpg"
    try:
        p = _run(["-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1", "-vf", ",".join(chain), "-q:v", "2", "-y", str(out)], work)
    except (OSError, subprocess.TimeoutExpired):
        raise PublishError("The reference frame for the cover could not be read.") from None
    if p.returncode != 0 or not out.is_file() or out.stat().st_size < 2000:
        raise PublishError("The reference frame for the cover could not be read.")
    return out


def buy_plate(plates: Any, prompt: str, ref: Path, dest: Path, reserve: Reserve) -> float:
    """Quote and buy the picture. `reserve(credits)` is called right before the purchase, to note the spend (it raises
    PublishError only when nothing may be bought, as when the engine is stopping). Returns the credits spent."""
    try:
        price = plates.quote(prompt)
        reserve(price)
        paid = plates.generate(prompt, dest, ref)
    except voice.TakeNotDownloaded:
        raise PublishError("The cover picture was made and paid for, but it could not be downloaded. Check the connection; Make again buys a new one.") from None
    except voice.VoiceError as e:
        raise PublishError(str(e).replace("this chunk", "the cover picture").replace("the take", "the picture")) from None
    except PublishError:
        raise
    except openrouter.ModelError as e:
        raise PublishError(str(e).replace("press Retry", "press Make again")) from None
    return float(paid) if isinstance(paid, (int, float)) and not isinstance(paid, bool) else price   # a service that prices afterwards says so


def buy_cutout(plates: Any, plate: Path, dest: Path, reserve: Reserve) -> float:
    """The subject cut out of the picture, at `dest`. Returns the credits spent; `dest` exists only when the cutout was made. Never raises: a
    cover without its cutout is still a cover (text on top)."""
    dest.unlink(missing_ok=True)
    try:
        price = plates.quote_cutout(plate)
        reserve(price)
        plates.cutout(plate, dest)
    except voice.TakeNotDownloaded:
        return price                              # made and paid for, lost on the way down
    except (voice.VoiceError, openrouter.ModelError, OSError):
        dest.unlink(missing_ok=True)
        return 0.0
    return price


def compose(plate: Path, lines: list[str], punch: int, dest: Path, work: Path, cutout: Optional[Path] = None, style: Optional[dict[str, Any]] = None) -> bool:
    """The finished cover as a JPEG at `dest`: the generated picture, filled to 1080x1920, with the text set on it.
    With a usable `cutout` of the picture's subject the text goes BEHIND the subject, placed for where the subject
    is. `style` is the user's own look (see own_style): anything it leaves alone stays automatic. Returns whether
    the text went behind the subject."""
    work.mkdir(parents=True, exist_ok=True)
    fonts = work / "fonts"
    if not fonts.is_dir():
        shutil.copytree(sfx.assets("fonts"), fonts, ignore=lambda _d, names: [n for n in names if not n.lower().endswith(".otf")])
        brush = _brush_file()
        if brush is not None and not (fonts / brush.name).is_file():
            shutil.copyfile(brush, fonts / brush.name)
    style = style or {}
    asked = lambda key, i: (list(style.get(key) or []) + ["auto"] * len(lines))[i]  # noqa: E731
    faces = [FONTS.get(asked("fonts", i)) or font_for(line) for i, line in enumerate(lines)]
    sizes = [measure(work, line, faces[i]) for i, line in enumerate(lines)]
    matte = subject_map(cutout, plate, work) if cutout and cutout.is_file() else None
    zoom = zoom_for(matte) if matte else 1.0
    if zoom > 1.01:                               # a subject that stops short of the text is brought up to it
        closer = subject_map(cutout, plate, work, zoom)
        matte, zoom = (closer, zoom) if closer else (matte, 1.0)
    chain = [fill(zoom)]
    spots = fit(sizes, matte) if matte else layout(sizes)
    scale, shift = float(style.get("scale") or 1.0), int(style.get("shift") or 0)
    if spots and (abs(scale - 1.0) > 0.001 or shift):     # his own size and place, measured from the automatic ones
        grow = max(1.0, scale)
        spots = layout(sizes, top=max(40, min(HEIGHT - 300, spots[0]["y"] + shift)), widest=min(WIDTH - 40, spots[0]["w"] * scale),
                       block=BLOCK_HEIGHT * grow, line=LINE_HEIGHT * grow)
    behind = bool(matte) and not style.get("front")
    under, over = [], []                      # every outline and shadow first, so no line's outline covers another's letters
    for i, (line, spot) in enumerate(zip(lines, spots)):
        (work / f"t{i}.txt").write_text(line, encoding="utf-8")
        text = f"drawtext=fontfile=fonts/{faces[i]}:textfile=t{i}.txt:fontsize={spot['size']}"
        b = spot["border"]
        colour = asked("colors", i)
        if colour not in COLORS:              # automatic: the accent line in crimson, the rest white
            colour = "crimson" if i == punch and len(lines) > 1 else "white"
        edge = "white" if colour == "black" else "black"
        under.append(f"{text}:fontcolor=black:borderw={b}:bordercolor=black:x={spot['tx'] + b // 2}:y={spot['ty'] + b}")   # the drop shadow
        under.append(f"{text}:fontcolor={edge}:borderw={b}:bordercolor={edge}:x={spot['tx']}:y={spot['ty']}")
        if colour == "crimson":               # a white keyline inside the black, so warm red reads on a warm picture
            over.append(f"{text}:fontcolor={ACCENT}:borderw={max(4, b // 3)}:bordercolor=white:x={spot['tx']}:y={spot['ty']}")
        else:
            over.append(f"{text}:fontcolor={COLORS[colour]}:x={spot['tx']}:y={spot['ty']}")
    chain += under + over
    tmp = dest.with_name(dest.stem + ".part.jpg")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if behind:                                # picture, text, then the subject back on top of the text
            graph = f"[0:v]{','.join(chain)}[t];[1:v]format=rgba,{fill(zoom)}[c];[t][c]overlay=0:0:format=auto[o]"
            p = _run(["-i", str(plate), "-i", str(cutout), "-filter_complex", graph, "-map", "[o]", "-frames:v", "1", "-q:v", "2", "-pix_fmt", "yuvj444p", "-y", str(tmp)], work)
        else:
            p = _run(["-i", str(plate), "-vf", ",".join(chain), "-frames:v", "1", "-q:v", "2", "-pix_fmt", "yuvj444p", "-y", str(tmp)], work)
    except (OSError, subprocess.TimeoutExpired):
        raise PublishError("The cover could not be drawn: ffmpeg did not finish.") from None
    if p.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 5000:
        tmp.unlink(missing_ok=True)
        raise PublishError("The cover could not be drawn. " + ((p.stderr or "").strip().splitlines() or [""])[-1][:200])
    tmp.replace(dest)
    return behind


def build_cover(shot: dict[str, Any], cover: dict[str, Any], game: str, dest: Path, work: Path, plates: Any, reserve: Reserve, direction: str = "") -> float:
    """One cover at `dest`: reference frame -> generated picture -> its subject cut out -> text behind the subject.
    Returns the credits spent. Raises PublishError
    with `credits` on it when the picture was paid for but the cover still could not be finished."""
    ref = reference(shot, work)
    plate = work / "plate.png"
    spent = buy_plate(plates, plate_prompt(game, cover.get("subject") or "", cover.get("scene") or "", direction), ref, plate, reserve)
    cut = work / "cutout.png"
    spent += buy_cutout(plates, plate, cut, reserve)
    try:
        compose(plate, cover["lines"], cover["punch"], dest, work, cut)
    except PublishError as e:
        e.credits = spent
        raise
    return spent


def own_words(lines: Any, punch: Any) -> tuple[list[str], int]:
    """The user's own cover words, checked: (lines, punch from 0). 1 to 3 lines of capitals, each short enough to be
    drawn. Raises PublishError in plain words. The writing rules for the model's words are not applied: his call."""
    if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
        raise PublishError("The cover words were not sent as lines of text.")
    got = [x for x in (_line(x) for x in lines) if x]
    if not 1 <= len(got) <= MOST_LINES:
        raise PublishError(f"A cover takes 1 to {MOST_LINES} lines of words.")
    if any(len(x) > LINE_CHARS + 2 for x in got):
        raise PublishError(f"A cover line can be at most {LINE_CHARS + 2} characters, or it is drawn too small to read.")
    ok = isinstance(punch, int) and not isinstance(punch, bool) and 1 <= punch <= len(got)
    return got, (punch - 1 if ok else len(got) - 1)


def own_style(style: Any, count: int) -> dict[str, Any]:
    """The user's own look for a cover's text, checked: {"scale" (1 = the automatic size), "shift" (pixels down from
    the automatic place, negative = up), "front" (text over the subject), "fonts" and "colors" (one per line, "auto"
    = the app's choice)}. Nothing sent: everything automatic. Raises PublishError in plain words."""
    if style is None:
        style = {}
    if not isinstance(style, dict):
        raise PublishError("The cover's look was not sent in the expected form.")
    scale, shift = style.get("scale", 1.0), style.get("shift", 0)
    if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not SCALE_MIN - 1e-9 <= scale <= SCALE_MAX + 1e-9:
        raise PublishError(f"The text size must be from {SCALE_MIN:.0%} to {SCALE_MAX:.0%} of the automatic size.")
    if isinstance(shift, bool) or not isinstance(shift, (int, float)) or abs(shift) > SHIFT_MOST:
        raise PublishError(f"The text can be moved at most {SHIFT_MOST} pixels up or down.")
    out: dict[str, Any] = {"scale": round(float(scale), 3), "shift": int(round(shift)), "front": style.get("front") is True}
    for key, known, what in (("fonts", FONTS, "font"), ("colors", COLORS, "colour")):
        got = style.get(key) or []
        if not isinstance(got, list) or any(x != "auto" and x not in known for x in got):
            raise PublishError(f"That {what} is not one the cover can use.")
        out[key] = (list(got) + ["auto"] * count)[:count]
    return out


def text_file(kit: dict[str, Any]) -> str:
    """The kit as the text file saved beside the finished video: ready to copy from."""
    out = ["TITLES"] + [f"{i}. {t}" for i, t in enumerate(kit.get("titles") or [], 1)]
    out += ["", "DESCRIPTION", kit.get("description") or "", "", "HASHTAGS", " ".join(kit.get("hashtags") or [])]
    covers = kit.get("covers") or []
    if covers:
        out += ["", "COVERS"] + [f"{i}. {' / '.join(c['lines'])} (generated from shot {c['shot'] + 1})" for i, c in enumerate(covers, 1)]
        others = [" / ".join(x) for c in covers for x in c.get("others") or []]
        if others:
            out += ["", "OTHER COVER WORDS CONSIDERED"] + [f"- {x}" for x in others]
    return "\r\n".join(out) + "\r\n"
