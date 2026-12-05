import pytest

from avo.timeline.cutting_retakes import group_retakes, select_retake
from avo.timeline.cutting_take_proposals import discover_retake_groups, propose_retakes


def take(identity, text, start, complete=True, **extra):
    return {
        "takeId": identity,
        "groupId": "g",
        "text": text,
        "complete": complete,
        "sourceOrder": start,
        "sourceRange": {
            "sourceId": "s",
            "startTicks": start,
            "endTicksExclusive": start + 100,
            "timebase": {"num": 1, "den": 1000},
        },
        **extra,
    }


def evidence(*identities):
    return {
        "semanticEquivalence": True,
        "restartConfirmed": True,
        "perTake": {
            identity: {
                "acousticComplete": True,
                "intelligible": True,
                "intelligibility": 0.9,
                "cadence": 0.8,
                "visualUsability": 0.7,
            }
            for identity in identities
        },
    }


def test_abandoned_start_and_complete_take_are_whole_units():
    group = group_retakes(
        [
            take("a", "uma das", 0, False, abandoned=True),
            take("b", "uma das coisas que interessa", 200),
        ]
    )[0]
    result = select_retake(group, evidence("a", "b"))
    assert result["action"] == "replace"
    assert result["selectedTakeId"] == "b"
    assert result["rejectedTakeIds"] == ["a"]


@pytest.mark.parametrize(
    "left,right",
    [
        ("não é divertido", "é divertido"),
        ("it is not fun", "it is fun"),
        ("alguns jornalistas", "muitos jornalistas"),
        ("only some players", "all players"),
        ("custa 50 reais", "custa 60 reais"),
        ("custa cinquenta reais", "custa sessenta reais"),
    ],
)
def test_qualifier_changes_block_even_model_equivalence(left, right):
    group = group_retakes([take("a", left, 0), take("b", right, 200)])[0]
    assert select_retake(group, evidence("a", "b"))["requiresHuman"] is True


def test_intentional_repetition_is_preserved():
    group = group_retakes(
        [
            take("a", "é importante", 0, intentionalRepetition=True),
            take("b", "é importante", 200),
        ]
    )[0]
    result = select_retake(group, evidence("a", "b"))
    assert result["action"] == "keep"
    assert result["rejectedTakeIds"] == []


def test_overlapping_units_cannot_be_assembled():
    group = group_retakes(
        [take("a", "jogo divertido", 0), take("b", "jogo divertido", 50)]
    )[0]
    assert select_retake(group, evidence("a", "b"))["action"] == "needs-review"


def test_names_are_protected_and_incomplete_last_take_cannot_win():
    group = group_retakes(
        [
            take("a", "Nintendo fez", 0, namedEntities=["Nintendo"]),
            take("b", "Sony fez", 200, namedEntities=["Sony"]),
        ]
    )[0]
    assert select_retake(group, evidence("a", "b"))["requiresHuman"] is True
    group = group_retakes(
        [
            take("a", "a frase completa", 0),
            take("b", "a frase", 200, False, abandoned=True),
        ]
    )[0]
    assert select_retake(group, evidence("a", "b"))["selectedTakeId"] == "a"


def test_abandoned_attempt_qualifier_cannot_be_discarded_as_an_omission():
    group = group_retakes(
        [take("a", "não é", 0, False, abandoned=True), take("b", "é divertido", 200)]
    )[0]
    assert select_retake(group, evidence("a", "b"))["requiresHuman"] is True


def search_material(words, vad=()):
    source = {
        "sourceId": "s",
        "locator": "original.mkv",
        "fingerprint": {"sha256": "a" * 64},
    }
    segment = {
        "segmentId": "seg",
        "sourceId": "s",
        "in": {"ticks": 0, "timebase": {"num": 1, "den": 1000}},
        "out": {"ticks": 10000, "timebase": {"num": 1, "den": 1000}},
    }
    return {"sources": [source], "segments": [segment]}, {
        "words": words,
        "vad": list(vad),
    }


def test_merged_exact_repeated_opening_is_a_search_candidate_only():
    text = ["No", "início", "do", "Bond", "no", "início", "do", "vínculo"]
    words = [
        {"text": token, "start": index * 0.3, "end": (index + 1) * 0.3}
        for index, token in enumerate(text)
    ]
    snapshot, analysis = search_material(words)
    groups = discover_retake_groups(analysis, snapshot["segments"][0])
    assert len(groups) == 1
    assert [take["text"] for take in groups[0]["attempts"]] == [
        "No início do Bond",
        "no início do vínculo",
    ]
    assert all(take["complete"] is None for take in groups[0]["attempts"])
    occurrences, edits = propose_retakes(snapshot, {"seg": analysis})
    assert occurrences[0]["disposition"] == "needs-review"
    assert edits == []


def test_single_word_emphasis_is_not_split_into_retake_attempts():
    snapshot, analysis = search_material(
        [
            {"text": "muito", "start": 0.0, "end": 0.3},
            {"text": "muito", "start": 0.3, "end": 0.6},
            {"text": "bom", "start": 0.6, "end": 0.9},
        ]
    )
    assert discover_retake_groups(analysis, snapshot["segments"][0]) == []


def test_stretched_asr_word_over_internal_vad_gap_surfaces_without_inventing_words():
    words = [
        {"text": "em", "start": 0.0, "end": 0.2},
        {"text": "intensidades", "start": 0.2, "end": 5.0, "probability": 0.99},
        {"text": "diferentes", "start": 5.0, "end": 5.4},
    ]
    snapshot, analysis = search_material(
        words,
        [{"start": 0.0, "end": 0.6}, {"start": 2.2, "end": 5.4}],
    )
    groups = discover_retake_groups(analysis, snapshot["segments"][0])
    assert len(groups) == 1
    attempt = groups[0]["attempts"][0]
    assert attempt["text"] == "em intensidades diferentes"
    assert attempt["complete"] is None
    assert attempt["timingStatus"] == "search-only-asr"
    assert attempt["timingWarnings"] == [
        {
            "reason": "word-spans-vad-gap",
            "sourceWordIndex": 1,
            "gapStart": 0.6,
            "gapEnd": 2.2,
        }
    ]
    assert [word["text"] for word in attempt["words"]] == [
        word["text"] for word in words
    ]
    occurrences, edits = propose_retakes(snapshot, {"seg": analysis})
    assert occurrences[0]["disposition"] == "needs-review"
    assert edits == []


@pytest.mark.parametrize(
    "vad",
    [
        [],
        [{"start": 0.0, "end": 5.4}],
        [{"start": 0.0, "end": 5.4}, {"start": 1.0, "end": 1.2}],
        [{"start": 0.0, "end": 0.1}, {"start": 2.2, "end": 5.4}],
    ],
)
def test_long_word_alone_or_leading_silence_does_not_establish_hidden_restart(vad):
    snapshot, analysis = search_material(
        [{"text": "intensidades", "start": 0.2, "end": 5.0}], vad
    )
    assert discover_retake_groups(analysis, snapshot["segments"][0]) == []
