"""Topic slugs and fuzzy name resolution.

See agent/CONTRACT.md §2. Contacts are keyed by Telegram user id, not by slug.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

try:
    from rapidfuzz import fuzz as _fuzz

    def _similarity(a: str, b: str) -> float:
        return float(_fuzz.WRatio(a, b))
except ImportError:  # pragma: no cover
    import difflib

    def _similarity(a: str, b: str) -> float:
        return difflib.SequenceMatcher(None, a, b).ratio() * 100

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya", "і": "i", "ї": "yi", "є": "ye", "ґ": "g",
}
_APOSTROPHES = re.compile("['’ʼ`]")   # Ukrainian apostrophe must not split a word
_MAX_LEN = 40
# Windows reserved device names: such a file/folder name cannot be created on Windows
_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                       *(f"lpt{i}" for i in range(1, 10))})


def transliterate(text: str) -> str:
    """Cyrillic (Russian + Ukrainian letters) -> Latin, e.g. 'Анна Щукина' -> 'Anna Shchukina'.
    Non-Cyrillic characters are returned unchanged."""
    out = []
    for ch in text:
        low = ch.lower()
        lat = _TRANSLIT.get(low)
        if lat is None:
            out.append(ch)
        elif ch != low:
            out.append(lat[:1].upper() + lat[1:])
        else:
            out.append(lat)
    return "".join(out)


def slugify(name: str, fallback: str) -> str:
    """Transliterate, lowercase, keep [a-z0-9], join word runs with '-', max 40 chars
    (cut on a '-' boundary when possible). Empty result -> fallback. A Windows reserved device
    name (con, prn, aux, nul, com1-9, lpt1-9) gets '-1' appended, e.g. 'con' -> 'con-1'."""
    text = _APOSTROPHES.sub("", transliterate(name or "")).lower()
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    slug = "-".join(re.findall(r"[a-z0-9]+", text))
    if len(slug) > _MAX_LEN:
        cut = slug[:_MAX_LEN]
        if slug[_MAX_LEN] != "-" and "-" in cut:
            cut = cut[:cut.rindex("-")]
        slug = cut.strip("-")
    slug = slug or fallback
    return f"{slug}-1" if slug in _RESERVED else slug


@dataclass
class Match:
    key: int | str  # contact id (int) or topic slug (str)
    label: str      # the name/alias that matched best
    score: float    # 0..100


def _forms(text: str) -> set[str]:
    """Comparison forms: whitespace-normalized, casefolded, leading '@' stripped, plus transliterated."""
    base = " ".join(text.strip().lstrip("@").split()).casefold()
    if not base:
        return set()
    return {base, transliterate(base).casefold()}


class NameResolver:
    """Resolve free-text names to keys (contact ids or topic slugs).

    entries: key -> list of names (display name, @username without '@', aliases).
    The key itself always matches exactly (e.g. a numeric Telegram id) but is never
    fuzzy-matched, so similar-looking ids do not match each other.
    Matching: exact (case-insensitive, also after transliteration) scores 100; otherwise
    rapidfuzz WRatio over all labels (fall back to difflib if rapidfuzz is unavailable).
    """

    def __init__(self, entries: dict[int | str, list[str]]):
        self._labels: dict[int | str, list[tuple[str, set[str]]]] = {}
        for key, names in entries.items():
            labels: list[tuple[str, set[str]]] = []
            seen: set[str] = set()
            for label in names:
                forms = _forms(label or "")
                if forms and label not in seen:
                    seen.add(label)
                    labels.append((label, forms))
            self._labels[key] = labels

    def resolve(self, query: str, limit: int = 3, min_score: float = 60) -> list[Match]:
        """Best match per key, sorted by score desc."""
        qforms = _forms(query or "")
        if not qforms:
            return []
        q = " ".join((query or "").strip().lstrip("@").split()).casefold()
        found: list[Match] = []
        for key, labels in self._labels.items():
            if q == str(key).casefold():
                found.append(Match(key, str(key), 100.0))
                continue
            top: Match | None = None
            for label, lforms in labels:
                if qforms & lforms:
                    top = Match(key, label, 100.0)
                    break
                score = max(_similarity(a, b) for a in qforms for b in lforms)
                if top is None or score > top.score:
                    top = Match(key, label, score)
            if top is not None and top.score >= min_score:
                found.append(top)
        found.sort(key=lambda m: (-m.score, str(m.key)))
        return found[:limit]
