"""Level-change tags: state mapping, confirmation, and the migrating pit."""
import pytest

from src.engine.level_change import (
    CONFIRM,
    FLOOR,
    THRESH,
    LevelTagger,
    migrating_pit,
    raw_tag,
)

BN = 1e9


@pytest.mark.parametrize("total,change,expected", [
    (-5 * BN, -1 * BN, "DEEPEN"),   # pit growing
    (-5 * BN, +1 * BN, "FILL"),     # pit shrinking
    (+5 * BN, +1 * BN, "BUILD"),    # wall growing
    (+5 * BN, -1 * BN, "MELT"),     # wall shrinking
])
def test_raw_tag_maps_sign_and_direction(total, change, expected):
    assert raw_tag(total, change) == expected


def test_small_strikes_and_small_moves_are_neutral():
    assert raw_tag(-0.1 * BN, -1 * BN) == "-"            # below the floor
    assert raw_tag(-5 * BN, -0.1 * BN) == "-"            # move below threshold
    assert raw_tag(None, -1 * BN) == "-"
    assert raw_tag(-5 * BN, None) == "-"


def test_a_single_reading_does_not_flip_the_tag():
    t = LevelTagger(confirm=3)
    assert t.update({685.0: (-5 * BN, -1 * BN)})[685.0] == "-"
    assert t.update({685.0: (-5 * BN, 0.0)})[685.0] == "-"   # spike reverted


def test_tag_changes_only_after_confirm_consecutive_updates():
    t = LevelTagger(confirm=CONFIRM)
    reading = {685.0: (-5 * BN, -1 * BN)}
    assert t.update(reading)[685.0] == "-"
    assert t.update(reading)[685.0] == "-"
    assert t.update(reading)[685.0] == "DEEPEN"              # third agreeing update


def test_tag_is_stable_while_the_condition_holds():
    t = LevelTagger(confirm=2)
    reading = {685.0: (-5 * BN, -1 * BN)}
    for _ in range(2):
        t.update(reading)
    for _ in range(5):
        assert t.update(reading)[685.0] == "DEEPEN"


def test_vanished_strikes_are_dropped():
    t = LevelTagger(confirm=1)
    t.update({685.0: (-5 * BN, -1 * BN), 690.0: (-3 * BN, -1 * BN)})
    t.update({690.0: (-3 * BN, -1 * BN)})
    assert 685.0 not in t.state
    assert t.state[690.0] == "DEEPEN"


def test_migrating_pit_is_the_deepest_below_price():
    tags = {685.0: "DEEPEN", 690.0: "DEEPEN", 695.0: "BUILD", 700.0: "DEEPEN"}
    change = {685.0: -2.3 * BN, 690.0: -0.9 * BN, 695.0: -0.4 * BN, 700.0: -5 * BN}
    strike, c = migrating_pit(tags, change, price=692.0, state="DEEPEN")
    assert strike == 685.0                       # 700 is above price: excluded
    assert c == -2.3 * BN


def test_filling_pit_is_the_most_filled_below_price():
    tags = {685.0: "FILL", 690.0: "FILL", 680.0: "DEEPEN"}
    change = {685.0: 1.1 * BN, 690.0: 0.3 * BN, 680.0: -2 * BN}
    strike, c = migrating_pit(tags, change, price=692.0, state="FILL")
    assert strike == 685.0 and c == 1.1 * BN


def test_no_migrating_pit_when_nothing_is_tagged():
    assert migrating_pit({685.0: "-"}, {685.0: 0.0}, price=690.0) is None
    assert migrating_pit({}, {}, price=690.0) is None


def test_threshold_and_floor_constants_are_in_vendor_units():
    assert THRESH == 0.25 * BN
    assert FLOOR == 0.25 * BN
