"""Bounded PT-BR retake search. Results are leads, never cutting decisions."""

import itertools
import re
from collections import Counter
from math import isfinite

from .contracts import content_hash

_MAX_WORDS = 48
_NEIGHBORS = 8
_MAX_GAP = 30
_MAX_LEADS = 100
_IGNORED = {
    "a",
    "o",
    "um",
    "uma",
    "de",
    "da",
    "do",
    "das",
    "dos",
    "em",
    "no",
    "na",
    "que",
    "e",
    "é",
    "eu",
    "aí",
    "vamos",
    "agora",
    "bom",
    "então",
    "pra",
    "para",
    "com",
    "se",
    "né",
    "tipo",
}


def _text(word):
    return str(word.get("text") or word.get("word") or "")


def _words(text):
    return tuple(
        term for term in re.findall(r"\w+", text.casefold()) if term not in _IGNORED
    )


def _timed(word, seen, minimum):
    start, end, anchor = (word.get(key) for key in ("start", "end", "sourceWordIndex"))
    if any(type(value) not in (int, float) for value in (start, end)):
        return False
    return all(
        (
            isfinite(start),
            isfinite(end),
            0 <= start < end,
            start >= minimum,
            type(anchor) is int,
            anchor not in seen,
        )
    )


def _timed_runs(words):
    runs, current, seen, invalid = [], [], set(), 0
    for i, original in enumerate(words):
        word = {"sourceWordIndex": i, **original}
        if _timed(word, seen, current[-1]["end"] if current else 0):
            seen.add(word["sourceWordIndex"])
            current.append(word)
            continue
        if current:
            runs.append(current)
        current = []
        invalid += 1
    if current:
        runs.append(current)
    return runs, invalid


def _restarted(terms, index, floor):
    next_terms = [term for word in terms[index : index + 4] for term in word][:2]
    if not terms[index] or len(set(next_terms)) != 2:
        return False
    preceding = [
        term for word in terms[max(floor, index - _MAX_WORDS) : index] for term in word
    ]
    return any(list(pair) == next_terms for pair in itertools.pairwise(preceding))


def _split(words):
    terms = [_words(_text(word)) for word in words]
    starts = [0]
    for index, word in enumerate(words[1:], 1):
        previous = words[index - 1]
        if (
            word["start"] - previous["end"] >= 0.25
            or _text(previous).rstrip().endswith((".", "?", "!"))
            or _restarted(terms, index, starts[-1])
        ):
            starts.append(index)
    return [
        words[start:end]
        for start, end in zip(starts, [*starts[1:], len(words)], strict=True)
    ]


def _ordered_mass(a, b):
    previous = [0] * (len(b) + 1)
    for token in a:
        row = [0]
        for j, other in enumerate(b):
            row.append(
                previous[j] + 1 if token == other else max(row[-1], previous[j + 1])
            )
        previous = row
    return previous[-1]


def _score(left, right):
    a, b = left["tokens"], right["tokens"]
    common = Counter(a) & Counter(b)
    if len(common) < 2 or right["start"] - left["end"] > _MAX_GAP:
        return None
    f1 = 2 * sum(common.values()) / (len(a) + len(b))
    if f1 < 0.50:
        return None
    ordered = _ordered_mass(a, b) / min(len(a), len(b))
    if ordered >= 0.65:
        return ordered + f1, "ordered-overlap"
    if ordered >= 0.50 and f1 >= 0.75:
        return ordered + f1, "reordered-overlap"
    return None


def _attempt(words):
    text = " ".join(_text(word) for word in words)
    return {
        "start": words[0]["start"],
        "end": words[-1]["end"],
        "text": text,
        "wordAnchors": [word["sourceWordIndex"] for word in words],
        "tokens": _words(" ".join(_text(word) for word in words[:_MAX_WORDS]))[
            :_MAX_WORDS
        ],
    }


def _edges(attempts):
    scored = []
    for i, left in enumerate(attempts):
        for j in range(i + 1, min(len(attempts), i + 1 + _NEIGHBORS)):
            right = attempts[j]
            result = _score(left, right)
            if result:
                score, reason = result
                scored.append((-score, right["start"] - left["end"], i, j, reason))
    return sorted(scored)


def _extend_groups(edges):
    compatible = {(i, j) for _, _, i, j, _ in edges}
    owned, groups = {}, []
    for _, _, i, j, reason in edges:
        current = owned.get(i, owned.get(j))
        if current is None:
            current = {i, j}
            groups.append((current, reason))
            owned[i] = owned[j] = current
        elif i not in owned or j not in owned:
            extra = i if i not in owned else j
            if all(tuple(sorted((member, extra))) in compatible for member in current):
                current.add(extra)
                owned[extra] = current
    return groups


def _leads(run, binding):
    attempts = [_attempt(words) for words in _split(run)]
    for indices, reason in _extend_groups(_edges(attempts)):
        members = [
            {k: v for k, v in attempts[i].items() if k != "tokens"}
            for i in sorted(indices)
        ]
        yield {
            "advisoryId": "retake-lead-"
            + content_hash([binding, [member["wordAnchors"] for member in members]])[
                :20
            ],
            "reason": reason,
            "attempts": members,
        }


def discover_retakes(analysis, *, language=None):
    """Return reproducible advisory evidence over the already-bound words only."""
    language = (analysis.get("language") or language or "").casefold().replace("_", "-")
    report = {
        "detector": "retake-v2",
        "language": language,
        "status": "unavailable",
        "candidates": [],
        "omitted": 0,
        "invalidWordCount": 0,
    }
    if (
        language != "pt-br"
        or analysis.get("status") != "pass"
        or not analysis.get("words")
    ):
        return report
    return _scan_retakes(analysis, language, report)


def _scan_retakes(analysis, language, report):
    runs, invalid = _timed_runs(analysis["words"])
    bound = ("sourceRef", "routing", "syncRef", "preprocessing", "speechCoverage")
    binding = content_hash(
        {
            **{key: analysis.get(key) for key in bound},
            "timedWords": runs,
            "language": language,
            "detector": report["detector"],
        }
    )
    leads = sorted(
        (item for run in runs for item in _leads(run, binding)),
        key=lambda item: (item["attempts"][0]["start"], item["advisoryId"]),
    )
    omitted = max(0, len(leads) - _MAX_LEADS)
    return {
        **report,
        "bindingSha256": binding,
        "status": "partial" if invalid or omitted else "complete",
        "invalidWordCount": invalid,
        "omitted": omitted,
        "candidates": leads[:_MAX_LEADS],
    }
