"""Local lyrics writer, backed by an Ollama model on this machine.

The model and YuE2 cannot share one card on typical hardware: YuE2 needs most
of the video memory while it renders. So the writer refuses while a song is
queued or rendering, and the queue unloads the model before every render
(see ``ensure_unloaded``).

Lyrics are written for YuE2 specifically:
- section tags YuE2 was trained on ([Verse], [Chorus], ...), in English even
  when the lyrics are not;
- a length target derived from real renders (see ``plan_length``), because
  YuE2 has no duration control - length follows the lyrics;
- no stage directions, speaker labels or markdown, which YuE2 would try to sing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx

from .config import get_config

log = logging.getLogger("songforge.lyrics")

SECTION_TAGS = ("Intro", "Verse", "Pre-Chorus", "Chorus", "Bridge", "Outro", "Instrumental")

# How long YuE2 makes a song, fitted to 19 real renders (18 on an RTX 3060,
# one contributed from an RTX 5090; the table is in tests/test_length_model.py):
#
#     seconds = 2.3 * sqrt(characters) + 61 * sqrt(sections) - 65
#
# Both terms are square roots because length grows slower than the lyrics do:
# a short song is mostly intro, breaks and outro, a long one is sung nearly
# wall to wall. The formula this replaces counted characters only, in a
# straight line. It was fitted to four renders, ran 13% short on average and
# was off by up to 48% - a song it called 1:29 came out at 2:49.
#
# YuE2 has no length control, so no formula is exact: the same lyrics come out
# differently from seed to seed. On those renders this one is within 12% half
# of the time and within about 25% four times out of five, without leaning
# short or long. ESTIMATE_SPREAD is that 25%.
_SECONDS_PER_ROOT_CHARACTER = 2.3
_SECONDS_PER_ROOT_SECTION = 61.0
_SECONDS_OFFSET = -65.0
# The shortest thing YuE2 has rendered here: two lines came out at 31 seconds.
_MIN_SECONDS = 30.0
ESTIMATE_SPREAD = 0.25
# The renders averaged ~42 characters per sung line.
_CHARS_PER_LINE = 42
_LINES_PER_SECTION = 4
# The lyrics writer is not asked for more sections than this; a longer song
# gets longer sections instead.
_MAX_PLANNED_SECTIONS = 16
_SECTION_TAG_RE = re.compile(r"\[[^\]]*\]")
# Kana, CJK ideographs and Hangul: one character is a whole syllable or more,
# where a Latin syllable takes about three letters.
_WIDE_CHARACTER_RE = re.compile("[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_WIDE_CHARACTER_WEIGHT = 3

# Ceiling for the writer's own output. The per-request budget is derived from the
# requested length (``output_token_budget``); this only bounds it. A writer that is
# cut off mid-section hands the singer half a song, which used to pass silently.
_MAX_OUTPUT_TOKENS = 6000
_MIN_OUTPUT_TOKENS = 1200
_CONTEXT_TOKENS = 8192
_REQUEST_TIMEOUT = httpx.Timeout(connect=3.0, read=300.0, write=30.0, pool=5.0)


@dataclass(frozen=True)
class LyricsPhase:
    """A progress marker between text chunks, e.g. while weights load."""
    phase: str
    message: str


class LyricsUnavailable(RuntimeError):
    """The writer cannot run right now; the message says why and what to do."""


class LyricsBusy(LyricsUnavailable):
    """The GPU or the writer is in use."""


def count_sections(lyrics: str) -> int:
    """Sections the way the singer sees them: tags, else verses, else four lines each."""
    tags = len(_SECTION_TAG_RE.findall(lyrics))
    if tags:
        untagged_opening = _SECTION_TAG_RE.split(lyrics, maxsplit=1)[0].strip()
        return tags + (1 if untagged_opening else 0)
    verses = [block for block in re.split(r"\n\s*\n", lyrics) if block.strip()]
    if len(verses) > 1:
        return len(verses)
    lines = sum(1 for line in lyrics.splitlines() if line.strip())
    return math.ceil(lines / _LINES_PER_SECTION)


def count_characters(lyrics: str) -> int:
    """Sung characters: tags left out, wide scripts weighted as the syllables they are."""
    text = _SECTION_TAG_RE.sub("", lyrics).strip()
    wide = len(_WIDE_CHARACTER_RE.findall(text))
    return len(text) + (_WIDE_CHARACTER_WEIGHT - 1) * wide


def seconds_for(sections: int, characters: int) -> float:
    """The length model itself. See the constants above for where it comes from."""
    if sections <= 0 and characters <= 0:
        return 0.0
    seconds = (
        _SECONDS_PER_ROOT_CHARACTER * math.sqrt(max(0, characters))
        + _SECONDS_PER_ROOT_SECTION * math.sqrt(max(1, sections))
        + _SECONDS_OFFSET
    )
    return max(_MIN_SECONDS, seconds)


def estimate_seconds(lyrics: str) -> float:
    return seconds_for(count_sections(lyrics), count_characters(lyrics))


@dataclass(frozen=True)
class LengthPlan:
    seconds: float
    characters: int
    lines: int
    sections: list[str]


def _song_body(count: int) -> list[str]:
    """``count`` sung sections in a conventional order that ends on a chorus."""
    if count <= 2:
        return ["Verse", "Chorus"][:count]
    if count == 3:
        return ["Verse", "Verse", "Chorus"]
    # From six sections up: a bridge and a last chorus to close.
    closing = ["Bridge", "Chorus"] if count >= 6 else []
    remaining = count - len(closing)
    # Verse-chorus blocks; the later ones get a pre-chorus when there is room.
    blocks = math.ceil(remaining / 3)
    with_pre_chorus = remaining - 2 * blocks
    body: list[str] = []
    for block in range(blocks):
        body.append("Verse")
        if block >= blocks - with_pre_chorus:
            body.append("Pre-Chorus")
        body.append("Chorus")
    return body + closing


def plan_length(minutes: float) -> LengthPlan:
    """Characters, lines and a section outline that land near ``minutes``."""
    seconds = max(30.0, minutes * 60)

    def sung(total: int) -> int:
        # From four sections up the song opens with an [Intro] and closes with
        # an [Outro] that carry no lines; a three-section one has the outro only.
        return total - 2 if total >= 4 else min(total, 2)

    def typical(total: int) -> float:
        return seconds_for(total, sung(total) * _LINES_PER_SECTION * _CHARS_PER_LINE)

    # The section count whose usual length is nearest the target...
    total = min(range(1, _MAX_PLANNED_SECTIONS + 1), key=lambda n: abs(typical(n) - seconds))
    # ...and then lines long or short enough to land on it, two to six a section.
    root = (seconds - _SECONDS_OFFSET - _SECONDS_PER_ROOT_SECTION * math.sqrt(total))
    wanted = (max(0.0, root) / _SECONDS_PER_ROOT_CHARACTER) ** 2
    lines = round(wanted / _CHARS_PER_LINE)
    lines = max(2 * sung(total), min(6 * sung(total), lines))
    characters = lines * _CHARS_PER_LINE

    if total == 1:
        shape = ["Verse"]
    elif total == 2:
        shape = ["Verse", "Chorus"]
    elif total == 3:
        shape = ["Verse", "Chorus", "Outro"]
    else:
        shape = ["Intro", *_song_body(total - 2), "Outro"]
    return LengthPlan(seconds=seconds, characters=characters, lines=lines, sections=shape)


def output_token_budget(minutes: float) -> int:
    """How many tokens to let the writer produce for a song of ``minutes``.

    Roughly a token per two characters, plus room for the TITLE and STYLE lines.
    Non-Latin scripts tokenize worse than English, hence the generous factor.
    """
    characters = plan_length(minutes).characters
    return max(_MIN_OUTPUT_TOKENS, min(_MAX_OUTPUT_TOKENS, int(characters * 1.2) + 400))


@dataclass
class LyricsRequest:
    idea: str
    language: str = "English"
    minutes: float = 3.0
    style_hint: str = ""
    mood: str = ""
    # Revise mode: the current lyrics plus what to change.
    existing_lyrics: str = ""
    instruction: str = ""


@dataclass
class LyricsResult:
    title: str
    style: str
    lyrics: str
    estimated_seconds: float
    model: str
    output_tokens: int = 0
    seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)


_SYSTEM_PROMPT = """You are a professional songwriter writing lyrics that will be sung by an AI singing model.

Write singable lyrics: natural phrasing, a steady meter within each section, and rhymes where they sound natural in the language. Make the chorus memorable and repeat it word for word each time it returns.

Formatting rules - the singing model sings every word you write, so follow them exactly:
- Mark every section with one tag on its own line, chosen only from: [Intro] [Verse] [Pre-Chorus] [Chorus] [Bridge] [Outro] [Instrumental]. Tags are always in English.
- [Intro], [Instrumental] and [Outro] may be left empty (no lines) for instrumental passages.
- Below each tag, only the words to be sung. No speaker labels, no stage directions, no notes in brackets or parentheses, no "x2" or "repeat", no emojis, no markdown, no numbering.
- Leave one blank line between sections.
- Keep each section to 4-6 short lines: one tagged section becomes roughly 20 to 30 seconds of music.
- When a line or the chorus returns, give it the same number of syllables as the first time, or the melody stops fitting and the words get rushed.

Reply in exactly this format and nothing else:
TITLE: <a short song title>
STYLE: <comma-separated tags for the music: genre, key instruments, mood, tempo in bpm, vocal type - at most 20 words, in English>
LYRICS:
<the lyrics>"""


def build_messages(request: LyricsRequest) -> list[dict[str, str]]:
    plan = plan_length(request.minutes)
    minutes_text = f"{plan.seconds / 60:.1f}".rstrip("0").rstrip(".")
    context = []
    if request.style_hint.strip():
        context.append(f"Musical style so far: {request.style_hint.strip()}")
    if request.mood.strip():
        context.append(f"Mood: {request.mood.strip()}")

    if request.existing_lyrics.strip():
        task = (
            f"Revise these lyrics. Change: {request.instruction.strip() or 'improve them'}\n"
            "Keep everything the instruction does not ask you to change, including the "
            "section structure, unless the instruction says otherwise.\n\n"
            f"Current lyrics:\n{request.existing_lyrics.strip()}"
        )
    else:
        task = (
            f"Write a complete song about: {request.idea.strip()}\n"
            f"Target length: about {minutes_text} minutes when sung, which is roughly "
            f"{plan.lines} sung lines (about {plan.characters} characters) in total.\n"
            f"Suggested structure: {' '.join('[' + s + ']' for s in plan.sections)}\n"
            "Use that many sections: the number of sections decides the length more "
            "than the number of words does."
        )
    user = "\n".join([
        f"Language of the lyrics: {request.language.strip() or 'English'}. Write every sung line in that language.",
        *context,
        "",
        task,
    ])
    return [{"role": "system", "content": _SYSTEM_PROMPT}, {"role": "user", "content": user}]


_HEADER_LINE = re.compile(r"^#*\s*(?:song\s+)?(?:TITLE|STYLE|LYRICS?)\s*[:\-]", re.IGNORECASE)

_TAG_ALIASES = {
    "prechorus": "Pre-Chorus", "pre chorus": "Pre-Chorus", "pre-chorus": "Pre-Chorus",
    "refrain": "Chorus", "hook": "Chorus", "chorus": "Chorus",
    "verse": "Verse", "couplet": "Verse", "strophe": "Verse", "bridge": "Bridge",
    "intro": "Intro", "outro": "Outro", "instrumental": "Instrumental", "solo": "Instrumental",
    "interlude": "Instrumental", "break": "Instrumental",
}
_TAG_NAMES = (
    r"pre[- ]?chorus|chorus|refrain|hook|verse|couplet|strophe|bridge|intro|outro|"
    r"instrumental|solo|interlude|break"
)
_TAG_LINE = re.compile(
    r"^\s*(?:"
    # Bracketed. Trailing decoration is allowed, because the brackets make the
    # intent unambiguous: "[Verse 1 - soft]", "[Intro: Piano]", "[Chorus x2]".
    rf"[\[(]\s*(?P<bname>{_TAG_NAMES})\s*(?:\d+|[ivx]+)?"
    r"(?:\s*[xX]\s*(?P<bcount>\d+))?(?:\s*[-:,][^\])]*)?\s*[\])]"
    r"|"
    # Bare, and deliberately strict: allowing decoration here would turn an
    # ordinary line like "Verse, I remember you" into a tag and lose the words.
    rf"(?P<name>{_TAG_NAMES})\s*(?:\d+|[ivx]+)?(?:\s*[xX]\s*(?P<count>\d+))?\s*:?"
    r")\s*$",
    re.IGNORECASE,
)

# A fully parenthesised line is either a production note or a backing vocal.
# "(guitar solo)" must never be sung; "(ooh-ooh)" and "(hold me now)" are lyrics
# and used to be deleted here, which is how whole sentences went missing.
#
# Membership alone is not enough to tell them apart. Requiring only that every
# word be known deleted "(no no no)", because "no" is in the list for the sake
# of "no vocals" - and a single-word backing vocal is exactly what this is
# supposed to protect. So the vocabulary is tiered, and a line has to contain
# something that is never sung before it can be discarded.

# Words that are a production instruction wherever they appear.
_NEVER_SUNG = frozenset("""
    solo solos instrumental interlude riff fill adlib adlibs
    spoken whisper whispered shout shouted
    repeat repeats repeating reprise
    fade fades vocals vocal acapella ad lib libs lib's
    verse chorus bridge refrain
    herhaal herhaling herhalen gesproken gefluisterd fluistert
    refrein couplet brug tussenspel
    x times keer maal
""".split())

# Instrument and arrangement names. "(bass)" and "(drum break)" are notes, but
# these never stand in for a lyric on their own either, so they also license a
# discard.
_INSTRUMENTS = frozenset("""
    guitar piano keys keyboard drums drum bass synth synths strings horns
    brass sax saxophone trumpet violin cello flute organ percussion
    gitaar bas drums piano strijkers blazers slagwerk orgel
""".split())

# Words that only supply context. On their own they are ordinary lyrics:
# "(no no no)", "(stop)", "(break my heart)", "(out)".
_CONTEXT_ONLY = frozenset("""
    a an the and or of in on to my your his her its our
    intro outro break build drop beat music melody tune
    silence pause rest stop end ending no none off out up down
    stilte einde slot zonder geen zang
""".split())

_STAGE_DIRECTION_WORDS = _NEVER_SUNG | _INSTRUMENTS | _CONTEXT_ONLY

# Dutch and German glue words together: "gitaarsolo" is one token that means
# "guitar solo". Listing every compound is hopeless, so a word that is not in
# the vocabulary is tried as a join of two words that are.
_MIN_PART = 3


def _decompose(word: str) -> list[str]:
    """The word itself if known, else the two known words it is built from."""
    if word in _STAGE_DIRECTION_WORDS:
        return [word]
    for cut in range(_MIN_PART, len(word) - _MIN_PART + 1):
        head, tail = word[:cut], word[cut:]
        if head in _STAGE_DIRECTION_WORDS and tail in _STAGE_DIRECTION_WORDS:
            return [head, tail]
    return []


def _is_stage_direction(content: str) -> bool:
    """True when a parenthesised line is a production note rather than lyrics.

    Every word must be recognised, and at least one must be a word that is
    never sung. The asymmetry is deliberate: keeping a stray note costs one
    sung word, while dropping a backing vocal loses a line of the song.
    """
    words = re.findall(r"[^\W\d_]+", content.casefold())
    if not words:
        return False
    parts: list[str] = []
    for word in words:
        decomposed = _decompose(word)
        if not decomposed:
            return False
        parts.extend(decomposed)
    return any(part in _NEVER_SUNG or part in _INSTRUMENTS for part in parts)


def parse_output(text: str) -> tuple[str, str, str, list[str]]:
    """Split the model's reply into title, style and clean lyrics."""
    warnings: list[str] = []
    cleaned = re.sub(r"```[a-zA-Z]*", "", text).replace("**", "").strip()

    title_match = re.search(r"^\s*#*\s*(?:song\s+)?TITLE\s*[:\-]\s*(.+)$", cleaned, re.IGNORECASE | re.MULTILINE)
    style_match = re.search(r"^\s*#*\s*STYLE\s*[:\-]\s*(.+)$", cleaned, re.IGNORECASE | re.MULTILINE)
    # gemma4:12b has written "LYRIC:" instead of "LYRICS:" in a real run; the
    # header line was then sung. Accept the variants a model plausibly writes.
    lyrics_match = re.search(r"^\s*#*\s*(?:song\s+)?LYRICS?\s*[:\-]?\s*$", cleaned, re.IGNORECASE | re.MULTILINE)
    title = title_match.group(1).strip().strip('"') if title_match else ""
    style = style_match.group(1).strip() if style_match else ""
    if lyrics_match:
        body = cleaned[lyrics_match.end():]
    else:
        warnings.append("The model did not follow the reply format; lyrics were extracted.")
        body = re.sub(r"^\s*(TITLE|STYLE)\s*:.*$", "", cleaned, flags=re.IGNORECASE | re.MULTILINE)

    # Sections are collected as (tag, repeats, lines) so that an "x2" marker can
    # be written out in full. YuE2 does not expand repeat shorthand; it sings it.
    blocks: list[tuple[str, int, list[str]]] = []
    expanded = False
    for raw in body.splitlines():
        line = raw.strip()
        # Any leftover reply header must never reach the singer.
        if _HEADER_LINE.match(line):
            continue
        tag = _TAG_LINE.match(line)
        if tag:
            matched = tag.group("bname") or tag.group("name")
            name = _TAG_ALIASES[re.sub(r"\s+", " ", matched.lower())]
            count = tag.group("bcount") or tag.group("count")
            repeats = min(int(count), 4) if count else 1
            blocks.append((f"[{name}]", repeats, []))
            continue
        # Repeat markers would be sung aloud.
        line = re.sub(r"\((?:x\s*\d+|\d+\s*x|repeat[^)]*|herhaal[^)]*)\)", "", line, flags=re.IGNORECASE)
        line = re.sub(r"^\s*[-*•]\s+", "", line).strip()
        # Markdown emphasis is never a sung line. Parentheses usually are, so a
        # parenthesised line keeps its words unless it reads as a production note.
        if re.fullmatch(r"\*.*\*", line):
            continue
        wrapped = re.fullmatch(r"\((.*)\)", line)
        if wrapped:
            content = wrapped.group(1).strip()
            if not content or _is_stage_direction(content):
                continue
            line = content
        if not line:
            continue
        if not blocks:
            blocks.append(("", 1, []))
        blocks[-1][2].append(line)

    rendered: list[str] = []
    for tag, repeats, section in blocks:
        if not tag and not section:
            continue
        # An empty tag is an instrumental passage and is emitted once.
        for _ in range(repeats if section else 1):
            if rendered:
                rendered.append("")
            if tag:
                rendered.append(tag)
            rendered.extend(section)
        if repeats > 1 and section:
            expanded = True

    lyrics = "\n".join(rendered).strip()
    if expanded:
        warnings.append('A repeated section was written out in full; YuE2 cannot expand "x2".')
    if lyrics and not lyrics.startswith("["):
        lyrics = "[Verse]\n" + lyrics
        warnings.append("No section tags were written; the lyrics were marked as one verse.")
    if not re.search(r"\[(Verse|Chorus)\]", lyrics):
        warnings.append("No [Verse] or [Chorus] section - check the structure before rendering.")
    return title, style, lyrics, warnings


class OllamaClient:
    """Thin client for the local Ollama HTTP API."""

    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = (base_url or get_config().ollama_url).rstrip("/")

    async def _get(self, path: str, timeout: float = 3.0) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{self.base_url}{path}")
            response.raise_for_status()
            return response.json()

    async def version(self) -> str | None:
        try:
            return (await self._get("/api/version", timeout=1.5)).get("version")
        except (httpx.HTTPError, ValueError):
            return None

    async def installed_models(self) -> list[str]:
        data = await self._get("/api/tags")
        return [m.get("name", "") for m in data.get("models", [])]

    async def loaded_models(self) -> list[dict]:
        data = await self._get("/api/ps")
        return list(data.get("models", []))

    async def unload(self, model: str) -> None:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{self.base_url}/api/chat",
                json={"model": model, "messages": [], "keep_alive": 0},
            )
            response.raise_for_status()

    async def warm(self, model: str) -> None:
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            # Same num_ctx as writing: a different context size makes
            # Ollama reload the whole model on the first real request,
            # which undid the warm-up in a real run.
            response = await client.post(
                f"{self.base_url}/api/chat",
                json={
                    "model": model, "messages": [], "keep_alive": "5m",
                    "options": {"num_ctx": _CONTEXT_TOKENS},
                },
            )
            if response.status_code >= 400:
                raise LyricsUnavailable(_ollama_error(response.status_code, response.text, model))

    async def chat_stream(self, model: str, messages: list[dict], options: dict) -> AsyncIterator[dict]:
        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
            # Gemma 4 and Qwen3 can think first; for lyrics that only adds a long,
            # invisible wait before the first word appears.
            "think": False,
            # Kept warm briefly so a "try again" is instant; the queue unloads
            # it before any render.
            "keep_alive": "5m",
            "options": options,
        }
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            async with client.stream("POST", f"{self.base_url}/api/chat", json=payload) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise LyricsUnavailable(_ollama_error(response.status_code, body, model))
                async for line in response.aiter_lines():
                    if line.strip():
                        yield json.loads(line)


class LlamaCppClient:
    """The same interface as OllamaClient, for llama.cpp's ``llama-server``.

    Writing goes through the OpenAI-compatible ``/v1/chat/completions``; the
    stream is translated into Ollama-shaped chunks so LyricsWriter does not
    care which server it talks to. In router mode (several models, loaded on
    demand) ``/v1/models`` reports each model's state and ``/models/unload``
    frees the GPU before a render. A single-model server cannot unload, so it
    reports nothing as loaded and the render queue leaves it alone.
    """

    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = (base_url or get_config().ollama_url).rstrip("/")

    async def _get(self, path: str, timeout: float = 3.0) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{self.base_url}{path}")
            response.raise_for_status()
            return response.json()

    async def version(self) -> str | None:
        try:
            health = await self._get("/health", timeout=1.5)
        except (httpx.HTTPError, ValueError):
            return None
        if health.get("status") not in ("ok", None):
            return None
        try:
            build = (await self._get("/props", timeout=1.5)).get("build_info")
        except (httpx.HTTPError, ValueError):
            build = None
        return f"llama.cpp {build}" if build else "llama.cpp"

    async def _models(self) -> list[dict]:
        return list((await self._get("/v1/models")).get("data", []))

    async def installed_models(self) -> list[str]:
        names: list[str] = []
        for entry in await self._models():
            names.append(entry.get("id", ""))
            names.extend(a for a in entry.get("aliases") or [] if isinstance(a, str))
        return [n for n in names if n]

    async def loaded_models(self) -> list[dict]:
        loaded = []
        for entry in await self._models():
            state = (entry.get("status") or {}).get("value")
            if state in ("loaded", "loading"):
                loaded.append({"name": entry.get("id"), "model": entry.get("id"), "size_vram": 0})
        return loaded

    async def unload(self, model: str) -> None:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(f"{self.base_url}/models/unload", json={"model": model})
            response.raise_for_status()

    async def warm(self, model: str) -> None:
        # A one-token request: in router mode it loads the model on demand,
        # on a single-model server it is simply answered.
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            response = await client.post(
                f"{self.base_url}/v1/chat/completions",
                json={"model": model, "max_tokens": 1,
                      "messages": [{"role": "user", "content": "Hi"}]},
            )
            if response.status_code >= 400:
                raise LyricsUnavailable(_llamacpp_error(response.status_code, response.text, model))

    async def chat_stream(self, model: str, messages: list[dict], options: dict) -> AsyncIterator[dict]:
        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": options.get("temperature", 0.9),
            "top_p": options.get("top_p", 0.95),
            "max_tokens": options.get("num_predict"),
            # Thinking only delays the first word; see OllamaClient.chat_stream.
            "chat_template_kwargs": {"enable_thinking": False},
        }
        finish: str | None = None
        completion_tokens = 0
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            async with client.stream(
                "POST", f"{self.base_url}/v1/chat/completions", json=payload,
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise LyricsUnavailable(_llamacpp_error(response.status_code, body, model))
                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    event = json.loads(data)
                    if event.get("error"):
                        error = event["error"]
                        yield {"error": error.get("message") if isinstance(error, dict) else error}
                        return
                    usage = event.get("usage") or {}
                    if usage.get("completion_tokens"):
                        completion_tokens = int(usage["completion_tokens"])
                    for choice in event.get("choices") or []:
                        text = (choice.get("delta") or {}).get("content") or ""
                        if text:
                            yield {"message": {"content": text}, "done": False}
                        if choice.get("finish_reason"):
                            finish = choice["finish_reason"]
        yield {"done": True, "done_reason": finish or "stop", "eval_count": completion_tokens}


def _llamacpp_error(status: int, body: str, model: str) -> str:
    try:
        error = json.loads(body).get("error", body)
        detail = error.get("message", error) if isinstance(error, dict) else error
    except (ValueError, AttributeError):
        detail = body
    if status in (400, 404) and "model" in str(detail).lower() and "not found" in str(detail).lower():
        return (f"The lyrics model {model!r} is not available on the llama.cpp server. "
                "Choose one of its models in Settings.")
    return f"llama.cpp returned {status}: {detail}"


def _ollama_error(status: int, body: str, model: str) -> str:
    try:
        detail = json.loads(body).get("error", body)
    except ValueError:
        detail = body
    if status == 404 or "not found" in str(detail).lower():
        return f"The lyrics model {model!r} is not installed. Install it from Settings, or choose another model."
    return f"Ollama returned {status}: {detail}"


class LyricsWriter:
    """Coordinates the local model with the YuE2 queue."""

    def __init__(self, client: OllamaClient | LlamaCppClient | None = None) -> None:
        self.client = client or make_client()
        self._lock = asyncio.Lock()
        self._warming = False

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def writing(self) -> bool:
        """Lyrics are being written right now - not merely the model loading.

        The distinction is the difference between "wait your turn" and "this
        is your turn starting": a warm-up holds the same lock, and a request
        that arrives during one should wait for it, not be turned away.
        """
        return self._lock.locked() and not self._warming

    @property
    def warming(self) -> bool:
        return self._warming

    async def status(self, model: str, *, gpu_busy: bool) -> dict:
        version = await self.client.version()
        info: dict = {
            "ollama_running": version is not None,
            "ollama_version": version,
            "model": model,
            "model_installed": False,
            "installed_models": [],
            "loaded": False,
            "loaded_vram_bytes": 0,
            "gpu_busy": gpu_busy,
            "writing": self.writing,
            "loading": self._warming,
        }
        if version is None:
            return info
        try:
            installed = await self.client.installed_models()
            loaded = await self.client.loaded_models()
        except (httpx.HTTPError, ValueError):
            return info
        info["installed_models"] = installed
        info["model_installed"] = model in installed
        for entry in loaded:
            if entry.get("name") == model or entry.get("model") == model:
                info["loaded"] = True
                info["loaded_vram_bytes"] = int(entry.get("size_vram") or 0)
        return info

    async def write(
        self, request: LyricsRequest, model: str, *, gpu_busy: bool,
    ) -> AsyncIterator[str | LyricsPhase | LyricsResult]:
        """Yield text chunks as they are generated, then the parsed result."""
        if gpu_busy:
            raise LyricsBusy(
                "YuE2 is rendering a song, and the lyrics model cannot share the GPU with it. "
                "Lyrics can be written as soon as the queue is empty."
            )
        if self.writing:
            raise LyricsBusy("Lyrics are already being written. Wait for them to finish.")
        if self._warming:
            # The panel warms the model up as soon as it opens, and that takes
            # anything from a few seconds to two minutes. Someone who presses
            # Write during it used to be told lyrics were "already being
            # written", which was untrue and left them with nothing to do.
            # Their request is what the model is loading for: say so and wait.
            yield LyricsPhase("loading", f"Loading {model} into the GPU...")
        async with self._lock:
            if await self.client.version() is None:
                if isinstance(self.client, LlamaCppClient):
                    raise LyricsUnavailable(
                        f"The llama.cpp server at {self.client.base_url} is not answering. "
                        "Start it, then try again."
                    )
                raise LyricsUnavailable(
                    "The lyrics writer (Ollama) is not running. Start SongForge again; "
                    "it starts Ollama when it is installed."
                )
            try:
                loaded = await self.client.loaded_models()
            except (httpx.HTTPError, ValueError):
                loaded = []
            if not any(model in (m.get("name"), m.get("model")) for m in loaded):
                # Measured on the RTX 3060: ~17 s from the SSD after an unload,
                # far longer on the first run after a download or reboot.
                yield LyricsPhase("loading", f"Loading {model} into the GPU...")
            started = time.monotonic()
            parts: list[str] = []
            output_tokens = 0
            options = {
                "temperature": 0.9,
                "top_p": 0.95,
                "num_ctx": _CONTEXT_TOKENS,
                "num_predict": output_token_budget(request.minutes),
            }
            truncated_output = False
            async for chunk in self.client.chat_stream(model, build_messages(request), options):
                if chunk.get("error"):
                    raise LyricsUnavailable(f"Lyrics model: {chunk['error']}")
                text = (chunk.get("message") or {}).get("content") or ""
                if text:
                    if not parts:
                        yield LyricsPhase("writing", "Writing lyrics...")
                    parts.append(text)
                    yield text
                if chunk.get("done"):
                    output_tokens = int(chunk.get("eval_count") or 0)
                    if chunk.get("done_reason") == "length":
                        truncated_output = True
                        log.warning("lyrics hit the output limit")
            title, style, lyrics, warnings = parse_output("".join(parts))
            if truncated_output:
                # This used to append an empty string, so a half-written song
                # reached the editor looking finished.
                warnings.append(
                    "The writer hit its output limit, so the lyrics may stop mid-section. "
                    "Ask for a shorter song, or finish the last section yourself."
                )
            if not lyrics:
                raise LyricsUnavailable("The model returned no lyrics. Try again.")
            yield LyricsResult(
                title=title, style=style, lyrics=lyrics,
                estimated_seconds=round(estimate_seconds(lyrics), 1),
                model=model, output_tokens=output_tokens,
                seconds=round(time.monotonic() - started, 1), warnings=warnings,
            )

    async def warm_up(self, model: str, *, gpu_busy: bool) -> float:
        """Load the model ahead of the first request. Returns seconds taken."""
        if gpu_busy:
            raise LyricsBusy("YuE2 is using the GPU; the lyrics model will load when it is free.")
        if self._lock.locked():
            raise LyricsBusy("The lyrics model is already loading or writing.")
        # Holding the lock matters: the queue's ensure_unloaded() waits for it.
        # Without it, a load still in flight when a render starts could finish
        # after the unload and leave 7.5 GB of weights on the GPU mid-render.
        async with self._lock:
            self._warming = True
            try:
                if await self.client.version() is None:
                    raise LyricsUnavailable("The local lyrics model is not running.")
                started = time.monotonic()
                await self.client.warm(model)
                return round(time.monotonic() - started, 1)
            finally:
                self._warming = False

    async def unload_all(self, timeout: float = 30.0) -> bool:
        """Unload every model Ollama holds and wait until the GPU is free of it.

        Returns True when nothing is loaded (including when Ollama is not
        running at all), False if a model was still loaded at the deadline.
        """
        if await self.client.version() is None:
            return True
        try:
            loaded = await self.client.loaded_models()
        except (httpx.HTTPError, ValueError):
            return True
        for entry in loaded:
            try:
                await self.client.unload(entry.get("name") or entry.get("model"))
            except httpx.HTTPError as exc:
                log.warning("could not unload %s: %s", entry.get("name"), exc)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if not await self.client.loaded_models():
                    return True
            except (httpx.HTTPError, ValueError):
                return True
            await asyncio.sleep(0.5)
        return False


def make_client() -> OllamaClient | LlamaCppClient:
    if get_config().lyrics_backend == "llamacpp":
        return LlamaCppClient()
    return OllamaClient()


_writer: LyricsWriter | None = None


def get_writer() -> LyricsWriter:
    global _writer
    if _writer is None:
        _writer = LyricsWriter()
    return _writer


async def ensure_unloaded() -> None:
    """Called by the queue before every render. Never raises."""
    try:
        writer = get_writer()
        # A lyrics request that is mid-generation holds the model; let it finish
        # rather than pulling the weights out from under it.
        waited = 0.0
        while writer.busy and waited < 120:
            await asyncio.sleep(0.5)
            waited += 0.5
        freed = await writer.unload_all()
        if not freed:
            log.warning("lyrics model still loaded after unload; the render may run out of memory")
    except Exception:  # noqa: BLE001 - a render must never fail because of this
        log.exception("unloading the lyrics model failed")
