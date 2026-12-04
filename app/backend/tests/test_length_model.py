"""The length estimate against songs that were really rendered.

YuE2 has no length control: the lyrics decide, and the same lyrics come out
differently from seed to seed. So the estimate cannot be exact, and these tests
do not ask it to be. They pin what it can honestly promise - no lean towards
short or long, a typical error near 10%, and a stated spread that most renders
fall inside - so that a later "improvement" fitted to three new songs cannot
quietly make it worse on all the others.

The formula this replaced counted characters only. On these same renders it
ran 13% short on average and missed by more than 20% most of the time.
"""
from __future__ import annotations

import statistics

import pytest

from songforge import budget
from songforge.lyrics import (
    ESTIMATE_SPREAD,
    count_characters,
    count_sections,
    estimate_seconds,
    plan_length,
    seconds_for,
)

# (what it was, sung characters, sections, seconds of audio that came out).
# Rendered with the defaults on an RTX 3060 12 GB unless it says otherwise.
RENDERS = [
    ("two short sections", 144, 2, 44.0),
    ("two short sections, another seed", 144, 2, 37.0),
    ("coffee-house pop", 405, 4, 93.0),
    ("coffee-house pop, another seed", 405, 4, 97.4),
    ("synthwave", 786, 7, 180.0),
    ("indie folk", 700, 5, 148.7),
    ("hard rock", 978, 6, 214.4),
    ("boom-bap hip hop", 915, 4, 132.7),
    ("melodic house", 563, 6, 158.2),
    ("Dutch pop", 561, 5, 85.4),
    ("slow ballad", 678, 6, 160.4),
    ("four genres in one song", 826, 6, 176.0),
    ("Japanese, Spanish and English", 681, 8, 169.3),
    ("174 BPM tongue twisters", 1194, 5, 113.0),
    ("a cappella duet", 812, 7, 142.4),
    ("synthwave pop on an RTX 5090, Linux", 807, 6, 171.2),
    ("13 sections", 1708, 13, 235.0),
    ("17 sections", 2150, 17, 295.0),
    ("21 sections", 2740, 21, 331.0),
]
ERRORS = [(seconds_for(sections, characters) - real) / real
          for _, characters, sections, real in RENDERS]


def test_the_estimate_does_not_lean_short_or_long() -> None:
    assert abs(statistics.mean(ERRORS)) < 0.05


def test_the_typical_error_is_about_a_tenth() -> None:
    assert statistics.median(abs(e) for e in ERRORS) < 0.13
    assert statistics.mean(abs(e) for e in ERRORS) < 0.16


def test_most_renders_fall_inside_the_stated_spread() -> None:
    inside = sum(1 for e in ERRORS if abs(e) <= ESTIMATE_SPREAD)
    assert inside / len(ERRORS) >= 0.75


def test_it_beats_counting_characters() -> None:
    old = [abs((27 + characters / 8.5) - real) / real for _, characters, _, real in RENDERS]
    assert statistics.mean(abs(e) for e in ERRORS) < statistics.mean(old) * 0.75


# ---------------------------------------------------------- reading the lyrics

def test_sections_are_counted_from_tags() -> None:
    assert count_sections("[Verse]\na\n\n[Chorus]\nb\n\n[Outro]") == 3


def test_an_empty_section_still_takes_time() -> None:
    """[Intro], [Instrumental] and [Guitar Solo] are music even with no words."""
    words = "[Verse]\n" + "la la la la\n" * 4
    assert estimate_seconds("[Intro]\n\n" + words + "\n[Guitar Solo]") > estimate_seconds(words)


def test_lines_before_the_first_tag_are_a_section() -> None:
    assert count_sections("an opening line\n\n[Chorus]\nb") == 2


def test_untagged_lyrics_count_verses_separated_by_blank_lines() -> None:
    assert count_sections("a\nb\n\nc\nd\n\ne\nf") == 3


def test_one_untagged_block_is_four_lines_to_a_section() -> None:
    assert count_sections("\n".join("line" for _ in range(9))) == 3


def test_tags_are_not_sung_characters() -> None:
    assert count_characters("[Verse]\nhello") == count_characters("hello") == 5


def test_a_japanese_character_counts_as_a_syllable() -> None:
    """One kana is a syllable; five Latin letters are about two."""
    assert count_characters("こんにちは") == 15
    japanese = "[Verse]\n" + "こんにちは世界\n" * 20
    latin = "[Verse]\n" + "abcdefg\n" * 20
    assert estimate_seconds(japanese) > estimate_seconds(latin)


def test_nothing_written_is_no_song() -> None:
    assert estimate_seconds("") == 0.0 and estimate_seconds("   \n ") == 0.0


def test_even_one_line_is_not_a_five_second_song() -> None:
    assert estimate_seconds("[Verse]\nhello") >= 30.0


def test_more_lyrics_never_estimate_shorter() -> None:
    lengths = [seconds_for(s, s * 150) for s in range(1, 40)]
    assert lengths == sorted(lengths)


# ------------------------------------------------- what the lyrics writer aims at

@pytest.mark.parametrize("minutes", [1, 1.5, 2, 2.5, 3, 3.5, 4, 5])
def test_the_writer_is_asked_for_lyrics_that_estimate_to_the_request(minutes: float) -> None:
    plan = plan_length(minutes)
    estimated = seconds_for(len(plan.sections), plan.characters)
    assert estimated == pytest.approx(minutes * 60, rel=0.05)


def test_a_six_minute_request_stays_under_the_ceiling() -> None:
    """Six minutes is where YuE2 stops. Aiming at it exactly gets the ending cut."""
    plan = plan_length(6)
    estimated = seconds_for(len(plan.sections), plan.characters)
    assert 290 < estimated < budget.MAX_SECONDS


@pytest.mark.parametrize("minutes", [0.5, 1, 2, 3, 4, 5, 6, 8])
def test_a_planned_section_is_two_to_six_lines(minutes: float) -> None:
    plan = plan_length(minutes)
    sung = [s for s in plan.sections if s not in ("Intro", "Outro")]
    assert 2 <= plan.lines / len(sung) <= 6


# -------------------------------------------------------------- what the UI says

def test_the_meter_says_how_far_off_it_can_be() -> None:
    lyrics = "\n\n".join(f"[Verse]\n{'la ' * 40}" for _ in range(6))
    result = budget.estimate("pop", lyrics)
    assert result.verdict == "ok"
    low = budget.format_clock(result.seconds * (1 - ESTIMATE_SPREAD))
    high = budget.format_clock(result.seconds * (1 + ESTIMATE_SPREAD))
    assert low in result.detail and high in result.detail


def test_a_song_that_could_reach_the_ceiling_is_flagged() -> None:
    """The long stress-test song: estimated under six minutes, rendered to the cap."""
    assert seconds_for(17, 1787) > budget.MAX_SECONDS * budget.TIGHT_FRACTION
    lyrics = "\n\n".join(f"[Verse]\n{'a' * 105}" for _ in range(17))
    result = budget.estimate("prog rock", lyrics)
    assert result.verdict == "tight" and "may still be cut" in result.detail
