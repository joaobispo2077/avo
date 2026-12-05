from __future__ import annotations

import pytest

from avo.timeline.retake_discovery import discover_retakes


def _analysis(*phrases):
    words, time = [], 0.0
    for phrase in phrases:
        for token in phrase.split():
            words.append(
                {
                    "text": token,
                    "start": time,
                    "end": time + 0.1,
                    "sourceWordIndex": len(words),
                }
            )
            time += 0.11
        time += 0.6
    return {
        "words": words,
        "language": "pt-BR",
        "status": "pass",
        "sourceRef": {"sha256": "a" * 64, "locator": "source.mkv"},
        "preprocessing": {
            "sourceRange": {
                "sourceId": "source",
                "startTicks": 0,
                "endTicksExclusive": 10000,
                "timebase": {"num": 1, "den": 1000},
            }
        },
    }


@pytest.mark.parametrize(
    "second",
    [
        "Agora vamos comparar memória velocidade consumo.",
        "Consumo memória velocidade compara.",
    ],
)
def test_changed_opening_and_reorder_are_stable_advisory_leads(second):
    evidence = _analysis("Compara memória velocidade consumo.", second)
    report = discover_retakes(evidence)
    assert report == discover_retakes(evidence)
    assert report["status"] == "complete"
    (lead,) = report["candidates"]
    assert lead["advisoryId"].startswith("retake-lead-")
    assert len(lead["attempts"]) == 2
    assert lead["attempts"][1]["text"] == second


def test_unrelated_repetition_and_invalid_timing_never_group():
    analysis = _analysis("Agora vamos falar memória.", "Agora vamos falar aluguel.")
    assert not discover_retakes(analysis)["candidates"]
    analysis = _analysis("Compara memória consumo.", "Compara memória consumo.")
    analysis["words"][3].update(end=-1)
    result = discover_retakes(analysis)
    assert result["status"] == "partial"
    assert not result["candidates"]


def test_no_pause_restart_can_open_a_new_window():
    evidence = _analysis("Compara memória consumo compara memória consumo.")
    result = discover_retakes(evidence)
    assert [len(item["attempts"]) for item in result["candidates"]] == [2]
