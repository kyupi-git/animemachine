"""Shared conservative title identity helpers for torrent mapping and collection."""
from __future__ import annotations

import re
import unicodedata
from pathlib import PurePosixPath

TECH = re.compile(r"(?i)(?:bd[ ._-]*(?:rip|remux|box)|bdmv|dvd[ ._-]*(?:rip|iso)|web[ ._-]*(?:dl|rip)|remux|iso|1080[pi]?|720p|2160p|x26[45]|hevc|avc|flac|aac|10bit|ma10p|hi10p|chs|cht|\bsc\b|\btc\b|complete|batch|fin|reseed|rev)")


def norm(value: str | None) -> str:
    return "".join(
        ch
        for ch in unicodedata.normalize("NFKC", value or "").casefold()
        if ch.isalnum() and ch not in {"x", "×", "✕", "✖"}
    )


SEASON_MARKER = re.compile(r"(?i)(?<!\w)(?:season[ ._-]*|s(?=\d))0*(\d{1,2})(?!\d)")
EXTRA_MARKER = re.compile(r"(?i)(?<!\w)(?:ova|oad)(?=\W|\d|$)")
BRACKET_EPISODE = re.compile(r"\[0*(\d{1,4}(?:\.\d+)?)(?:v\d+)?\](?=\s*(?:\[|\(|$))", re.I)


def bracket_episode(value: str) -> float | None:
    """Read a terminal bracketed episode without treating years as episodes."""
    stem = PurePosixPath(value.replace("\\", "/")).name
    stem = re.sub(r"(?i)\.(?:torrent|mkv|mp4|m2ts|webm|avi|ts)$", "", stem)
    for token in BRACKET_EPISODE.findall(stem):
        number = float(token)
        if not 1900 <= number <= 2099 and number not in {480, 540, 576, 720, 1080, 2160, 4320}:
            return number
    return None


def release_names(value: str) -> list[str]:
    """Extract title text while leaving season and medium evidence to the caller."""
    name = unicodedata.normalize("NFKC", value)
    name = PurePosixPath(name.replace("\\", "/")).name if "/" in name and " / " not in name else name
    name = re.sub(r"(?i)\.(?:torrent|mkv|mp4|m2ts|webm|avi|ts)$", "", name)
    prefixes = list(re.finditer(r"\s*\[([^\[\]]+)\]", name))
    leading_title = []
    cursor = 0
    for match in prefixes:
        if match.start() != cursor:
            break
        cursor = match.end()
        label = match[1].strip()
        if not TECH.search(label) and len(label.split()) >= 2 and not EXTRA_MARKER.search(label):
            leading_title.append(label)
    head = name[cursor:].strip()
    head = re.sub(r"^\s*\((?:19|20)\d{2}\)\s*", "", head)
    head = re.split(r"\s*[\[(](?=[^)\]]*(?:\d{3,4}p|bd(?:\W|rip)|web[- .]?dl|hevc|uncensored))", head,
                    maxsplit=1, flags=re.I)[0]
    head = head.split("[", 1)[0].strip()
    head = re.sub(r"(?i)\s*\((?:season[ ._-]*|s)0*\d{1,2}\)\s*$", "", head)
    head = re.sub(r"(?i)\s+(?:season[ ._-]*|s)0*\d{1,2}(?=\s*(?:[-_]|$))", "", head)
    head = re.sub(r"(?i)\s*(?:-\s*)?(?:ova|oad)(?:[ ._-]*0*\d{1,3})?\s*$", "", head)
    head = re.sub(r"\s*(?:[-_]\s*|\s+)(?:S\d+E|EP?)?0*\d{1,4}(?:\.\d+)?(?:v\d+)?$", "", head, flags=re.I)
    head = re.sub(r"\s*\[(?:\d{1,4}(?:\.\d+)?|OVA|OAD)\].*$", "", head, flags=re.I)
    result = [head.strip(" -_"), *leading_title]
    result.extend(part.strip(" -_") for part in re.split(r"\s+[/／|｜]\s+|\s+[-–—]\s+", head))
    return list(dict.fromkeys(name for name in result if len(norm(name)) >= 2))


def queries(name: str, partial: bool = False) -> list[str]:
    name = unicodedata.normalize("NFKC", name).translate(str.maketrans({"【": "[", "】": "]"}))
    values: list[str] = []
    remainder = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", name).strip()
    remainder = re.split(
        r"\s*[\[(](?:BD[ ._-]*(?:RIP|REMUX|BOX)|BDMV|DVD[ ._-]*(?:RIP|ISO)|WEB[ ._-]*(?:DL|RIP)|REMUX|ISO|Ma\d|Hi\d|1080|720|2160|x26|HEVC|AVC|FLAC|AAC|YUV)",
        remainder,
        maxsplit=1,
        flags=re.I,
    )[0]
    remainder = re.sub(r"(?i)\.(?:torrent|mkv|mp4|m2ts)$", "", remainder).strip(" -_")
    remainder = re.sub(
        r"(?i)(?<!\d)\s*(?:-|_)\s*(?:(?:ep?|episode)\s*)?\d{1,4}(?:v\d+)?(?:\s*[-~+]\s*\d{1,4})?$",
        "",
        remainder,
    ).strip(" -_")
    if partial:
        unit = r"(?:tv|ep(?:isode)?|ova|oad|ona|sp|vol(?:ume)?|disc|disk)"
        extras = r"(?:sp|special|ova|oad|ona|ncop|nced|op|ed|cm|pv)(?:[ ._-]*#?\d{1,3})?"
        range_tail = rf"(?:(?:{unit})[ ._-]*)?#?0*\d{{1,4}}(?:\.5)?\s*[-~～—–_至到]\s*(?:(?:{unit})[ ._-]*)?#?0*\d{{1,4}}(?:\.5)?(?:\s*(?:fin|end))?(?:\s*\+\s*{extras})*"
        remainder = re.sub(rf"(?i)\s*[\[(（【]\s*{range_tail}\s*[\])）】]\s*$", "", remainder).strip(" -_")
        remainder = re.sub(rf"(?i)\s+{range_tail}\s*$", "", remainder).strip(" -_")
        remainder = re.sub(r"(?i)\s+s\d{1,3}e\d{1,4}(?:v\d+)?$", "", remainder).strip(" -_")
        remainder = re.sub(r"\s*\[0*\d{1,4}\]\s*$", "", remainder).strip(" -_")
        remainder = re.sub(r"\s+0*\d{1,4}(?:v\d+)?$", "", remainder).strip(" -_")
    descriptive_head = re.split(
        r"\s+-\s+(?=(?:TV|Movie|OVA|OAD|ONA|Special|SP|Season|Complete|Batch)(?:\b|\s|\+))",
        remainder,
        maxsplit=1,
        flags=re.I,
    )[0].strip()
    candidates = [remainder, descriptive_head]
    candidates.extend(re.split(r"\s+/\s+|\s*(?:_|\||｜)\s*", remainder))
    for candidate in candidates:
        candidate = re.split(
            r"\s*[\[(](?:BD\b|BD[ ._-]*RIP|Ma\d|Hi\d|1080|720|2160|x26|HEVC|AVC|FLAC|AAC|YUV)",
            candidate,
            maxsplit=1,
            flags=re.I,
        )[0].strip(" -_")
        if len(norm(candidate)) >= 2:
            values.append(candidate.strip())
    for group in re.findall(r"\[([^\[\]]+)\]", name):
        if len(norm(group)) >= 3 and not norm(group).isdecimal() and not TECH.search(group):
            values.append(group.strip())
    return list(dict.fromkeys(values))
