"""Rule-based GEX alerts: one synthetic frame per case, no I/O."""
from datetime import UTC, datetime

from src.engine.gex_alerts import GexAlerts

T0 = 1_800_000_000  # arbitrary epoch; frames are built relative to it


def frame(t, price=650.0, net=0.0, ladder=None, flip=600.0):
    return {
        "written_at": datetime.fromtimestamp(t, UTC).isoformat(),
        "price": price,
        "net_gex": net,
        "flip": flip,
        "ladder": [{"strike": k, "total": v * 1e6} for k, v in (ladder or {}).items()],
    }


def kinds(alerts):
    return [a.kind for a in alerts]


def run(engine, *frames_with_now):
    out = []
    for f, now in frames_with_now:
        out += engine.observe(f, now)
    return out


def test_stale_frame_fires_and_nothing_else():
    e = GexAlerts()
    alerts = e.observe(frame(T0), now=T0 + 120)
    assert kinds(alerts) == ["STALE"]


def test_net_move_off_tiny_base_is_suppressed():
    e = GexAlerts()
    alerts = run(e,
                 (frame(T0, net=0.01), T0),
                 (frame(T0 + 600, net=0.03), T0 + 600))
    assert "NET_UP" not in kinds(alerts)


def test_net_up_fires_on_real_base():
    e = GexAlerts()
    alerts = run(e,
                 (frame(T0, net=-0.20), T0),
                 (frame(T0 + 600, net=0.00), T0 + 600))
    assert "NET_UP" in kinds(alerts)


def test_pit_fires_on_minute_close_through_not_on_intraminute_touch():
    pit = {650: -1000}
    touched = GexAlerts()
    alerts = run(touched,
                 (frame(T0 + 10, price=652, ladder=pit), T0 + 10),
                 (frame(T0 + 20, price=649, ladder=pit), T0 + 20),     # touches 650 mid-minute
                 (frame(T0 + 25, price=651, ladder=pit), T0 + 25),     # minute closes back above
                 (frame(T0 + 70, price=651, ladder=pit), T0 + 70))
    assert "PIT_CLOSE_THROUGH" not in kinds(alerts)

    closed = GexAlerts()
    alerts = run(closed,
                 (frame(T0 + 10, price=652, ladder=pit), T0 + 10),
                 (frame(T0 + 20, price=651, ladder=pit), T0 + 20),     # minute 0 closes at 651
                 (frame(T0 + 70, price=649.5, ladder=pit), T0 + 70),   # minute 1 closes at 649.5
                 (frame(T0 + 130, price=649, ladder=pit), T0 + 130))   # minute 1 closed below
    assert "PIT_CLOSE_THROUGH" in kinds(alerts)


def test_magnet_growth_fires():
    e = GexAlerts()
    alerts = run(e,
                 (frame(T0, price=650, ladder={652: 200}), T0),
                 (frame(T0 + 600, price=650, ladder={652: 800}), T0 + 600))
    assert "MAGNET_GROW" in kinds(alerts)


def test_entry_ready_when_all_three_hold():
    e = GexAlerts()
    base = {648: -500, 649: -500, 650: -500, 652: 200}
    now = {649: -500, 650: -500, 652: 800}
    alerts = run(e,
                 (frame(T0, price=650, net=-0.20, ladder=base), T0),
                 (frame(T0 + 600, price=650, net=0.00, ladder=now), T0 + 600))
    assert "ENTRY_READY" in kinds(alerts)


def test_entry_blocked_inside_flip_zone():
    e = GexAlerts()
    base = {648: -500, 649: -500, 650: -500, 652: 200}
    now = {649: -500, 650: -500, 652: 800}
    alerts = run(e,
                 (frame(T0, price=650, net=-0.20, ladder=base, flip=650.2), T0),
                 (frame(T0 + 600, price=650, net=0.00, ladder=now, flip=650.2), T0 + 600))
    assert "ENTRY_BLOCKED" in kinds(alerts)
    assert "ENTRY_READY" not in kinds(alerts)


def test_entry_not_ready_without_magnet_band():
    e = GexAlerts()
    base = {648: -500, 649: -500, 650: -500, 652: 200}
    now = {649: -500, 650: -500, 660: 800}  # magnet 10 above, outside 1-3 band
    alerts = run(e,
                 (frame(T0, price=650, net=-0.20, ladder=base), T0),
                 (frame(T0 + 600, price=650, net=0.00, ladder=now), T0 + 600))
    assert "ENTRY_READY" not in kinds(alerts)
    assert "ENTRY_BLOCKED" not in kinds(alerts)
