"""No directional inference from gamma sign/counts; current-only AI snapshots."""

from copy import deepcopy

import pytest

from src.engine.gex_panel import read_lines, snapshot_key


def panel():
    return {"price": 679.05, "net_gex": -.1, "flip": 678.51, "ndf": -264e6,
            "stale": False, "flow_stale": False, "ladder_stale": False,
            "ladder_as_of": "2026-11-10T10:14:00-05:00", "ladder": [
                {"strike": 681., "total": 153e6},
                {"strike": 680., "total": 1.0164e9},
                {"strike": 679., "total": 572e6},
                {"strike": 678., "total": 828.9e6},
                {"strike": 677., "total": -33.1e6}]}


def test_split_ladder_never_becomes_a_directional_or_pinning_prediction():
    text = "\n".join(read_lines(panel(), details=True, flip_span=2.2))
    assert "AGGREGATE   -0.10bn" in text
    assert "LOCAL ±5" in text
    assert "UP or DOWN" in text and "not sell pressure" in text
    assert "counts do not prove pinning" in text
    assert "potential obstacle, not guaranteed" in text
    for forbidden in ("expect chop", "trust SHAPE", "being pulled", "absorption",
                      "positive gamma no longer supports", "stand aside", "accelerator"):
        assert forbidden not in text


def test_tiny_nearest_positive_cannot_hide_significant_farther_level():
    state = panel()
    state["ladder"].append({"strike": 679.5, "total": .1e9})
    line = next(s for s in read_lines(state) if s.startswith("POS ABOVE"))
    assert "680.00" in line and "679.50" not in line
    assert "1,016M" in line


def test_no_positive_support_is_inferred_from_negative_below():
    text = "\n".join(read_lines(panel()))
    below = next(s for s in text.splitlines() if s.startswith("POS BELOW"))
    assert "No >=1bn" in below
    assert "not proof of open space" in below


def test_bad_missing_and_zero_data_are_not_invented():
    state = {"price": 0., "net_gex": 0., "flip": 0., "ndf": 0.,
             "ladder": [None, {}, {"strike": 1., "total": float("nan")}]}
    text = "\n".join(read_lines(state, details=True))
    assert "AGGREGATE   +0.00bn" in text and "NDF" in text
    assert "nan" not in text and "Stale/unknown" in text


@pytest.mark.parametrize("field,value", [("price", 680.), ("net_gex", .5),
                                          ("flip", 679.), ("ndf", 2e6),
                                          ("ladder_stale", True)])
def test_numeric_or_freshness_change_invalidates_ai(field, value):
    before = panel()
    after = {**before, field: value}
    assert snapshot_key(before) != snapshot_key(after)


def test_ladder_update_invalidates_ai_but_relay_heartbeat_does_not():
    before = panel()
    assert snapshot_key(before) == snapshot_key({**before, "written_at": "later"})
    after = deepcopy(before)
    after["ladder"][0]["total"] += 1e6
    assert snapshot_key(before) != snapshot_key(after)


def test_ai_prompt_forbids_old_pinning_and_gravity_instructions():
    from src.data.openrouter import GEX_SYSTEM_PROMPT, _gex_prompt

    assert "Counts/shape do not establish pinning" in GEX_SYSTEM_PROMPT
    assert "Negative concentrations are NOT sell pressure" in GEX_SYSTEM_PROMPT
    assert "There is no price path" in GEX_SYSTEM_PROMPT
    prompt = _gex_prompt(panel())
    assert "ladder source timestamp: 2026-11-10T10:14:00-05:00" in prompt
    assert "aggregate source timestamp: unknown" in prompt


def test_fast_poll_has_floor_and_does_not_override_vendor_source_time():
    from src.data.gexfocus import GexFocusProvider

    provider = GexFocusProvider("", refresh_seconds=1)
    assert provider.refresh_seconds == 15
    assert provider.context("QQQ")["_ladder_poll_seconds"] == 15
    assert provider.context("QQQ")["_ladder_as_of"] is None


@pytest.mark.asyncio
async def test_faster_poll_still_waits_120_seconds_on_rate_limit(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.data.gexfocus import GexFocusProvider

    provider = GexFocusProvider("test")
    provider.client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=429)))
    sleeps = []

    async def stop(delay):
        sleeps.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr("src.data.gexfocus.asyncio.sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await provider._poll_maps("QQQ")
    assert sleeps == [120]
    assert "cooling down" in provider.status


def test_compact_read_keeps_only_actionable_lines():
    from src.engine.gex_panel import read_lines
    state = panel()
    full = read_lines(state)
    compact = read_lines(state, compact=True)
    assert any(ln.startswith("DIRECTION") for ln in full)
    assert not any(ln.startswith(("DIRECTION", "LOCAL", "NEGATIVE", "POSITIVE",
                                  "VENDOR FLIP")) for ln in compact)
    assert any(ln.startswith("AGGREGATE") for ln in compact)
    assert any(ln.startswith("POS ABOVE") for ln in compact)
    assert any(ln.startswith("POS BELOW") for ln in compact)
