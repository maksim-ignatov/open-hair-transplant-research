"""Read local, authorized WebVTT and SRT caption files without network access."""

from dataclasses import dataclass
from html import unescape
from pathlib import Path
import re


STAMP = r"(?:(?:\d{2,}):)?\d{2}:\d{2}[.,]\d{3}"
TIMING = re.compile(rf"^({STAMP})\s+-->\s+({STAMP})(?:\s+.*)?$")


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str


def milliseconds(stamp):
    clock, fraction = re.split(r"[,.]", stamp)
    *hours, minutes, seconds = map(int, clock.split(":"))
    if minutes > 59 or seconds > 59:
        raise ValueError(f"invalid caption timestamp: {stamp}")
    return ((hours[0] * 3600 if hours else 0) + minutes * 60 + seconds) * 1000 + int(fraction)


def read_captions(path: Path):
    suffix = path.suffix.lower()
    if suffix not in {".vtt", ".srt"}:
        raise ValueError("expected a local .vtt or .srt file")
    content = path.read_text(encoding="utf-8-sig").strip()
    blocks = re.split(r"\n[ \t]*\n", content)
    if suffix == ".vtt":
        if not re.match(r"^WEBVTT(?:[ \t\n]|$)", blocks[0]):
            raise ValueError("missing WEBVTT header")
        blocks = blocks[1:]

    cues = []
    for block in blocks:
        lines = block.splitlines()
        if suffix == ".vtt" and lines and re.match(r"^(?:NOTE|STYLE|REGION)(?:\s|$)", lines[0]):
            continue
        expected = lines[:2]
        for index, line in enumerate(expected):
            match = TIMING.fullmatch(line.strip())
            if match:
                break
        else:
            raise ValueError(f"invalid caption cue {len(cues) + 1}")
        start, end = map(milliseconds, match.groups())
        if start >= end:
            raise ValueError(f"caption ends before it starts: {line}")
        text = unescape(re.sub(r"<[^>]*>", "", " ".join(lines[index + 1:])))
        cues.append(Cue(start, end, text))
    if not cues:
        raise ValueError("no timed cues in caption file")
    return sorted(cues, key=lambda cue: cue.start_ms)
