"""Signal dashboard must stay inside the X11 window-height limit.

Each card sits in one tall canvas frame (~228 px per card). X11 cannot
allocate a window or pixmap taller than 32,767 px, so an unbounded card list
crashes the process with BadAlloc once the signal log grows past ~143 cards.
These tests use a temporary log of known size, so they do not depend on the
live audit file (which grows every session) and do not need the real log.
"""
import json

import pytest

from scripts.signal_dashboard import MAX_CARDS, SignalDashboard

X11_MAX_DIMENSION = 32767
N_SIGNALS = 150          # past the 143-card cliff that used to crash


def _record(i: int) -> dict:
    return {
        "bar_ts": f"2026-11-02 {10 + i // 60:02d}:{i % 60:02d}:00",
        "type": "CALL_FADE",
        "price": 680.0 + i * 0.01,
        "verdict": "CAUTION",
        "score": 50,
        "tier": "B",
        "regime": "choppy",
        "reasons": [[True, "reason a"], [False, "reason b"]],
        "breakdown": {},
        "gex_context": {},
    }


@pytest.fixture
def log_file(tmp_path):
    path = tmp_path / "signals.jsonl"
    path.write_text("".join(json.dumps(_record(i)) + "\n"
                            for i in range(N_SIGNALS)))
    return str(path)


@pytest.fixture
def root():
    import tkinter as tk

    try:
        r = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    r.geometry("1200x900")
    r.update()
    yield r
    r.destroy()


def _count(widget) -> int:
    return 1 + sum(_count(c) for c in widget.winfo_children())


def test_full_log_renders_capped_and_inside_x_limit(root, log_file):
    dash = SignalDashboard(root, "QQQ", 11, log_file, None, all_days=True)
    root.update()

    assert len(dash._card_frames) == MAX_CARDS
    assert dash.inner.winfo_reqheight() < X11_MAX_DIMENSION


def test_newest_signal_is_on_top_and_footer_reports_hidden_count(root, log_file):
    dash = SignalDashboard(root, "QQQ", 11, log_file, None, all_days=True)
    root.update()

    newest_price = _record(N_SIGNALS - 1)["price"]
    top = dash._card_frames[0]
    texts = []

    def collect(w):
        for c in w.winfo_children():
            try:
                t = c.cget("text")
                if isinstance(t, str):
                    texts.append(t)
            except Exception:
                pass
            collect(c)

    collect(top)
    assert any(f"{newest_price:.2f}" in t for t in texts)
    footer = dash.footer.cget("text")
    assert f"showing newest {MAX_CARDS} of {N_SIGNALS}" in footer


def test_evicted_signals_are_not_resurrected_by_a_later_poll(root, log_file):
    dash = SignalDashboard(root, "QQQ", 11, log_file, None, all_days=True)
    root.update()
    before = len(dash._card_frames)

    # The same 150 records are polled again: nothing is new, nothing returns.
    dash._render_cards([_record(i) for i in range(N_SIGNALS)])
    root.update()
    assert len(dash._card_frames) == before == MAX_CARDS


def test_live_prepend_trims_the_oldest_and_keeps_the_window_bounded(root, log_file):
    dash = SignalDashboard(root, "QQQ", 11, log_file, None, all_days=True)
    root.update()

    fresh = [_record(N_SIGNALS + k) for k in range(5)]
    dash._render_cards([_record(i) for i in range(N_SIGNALS)] + fresh)
    root.update()

    assert len(dash._card_frames) == MAX_CARDS
    assert dash.inner.winfo_reqheight() < X11_MAX_DIMENSION
    assert _count(dash.inner) > 0


@pytest.mark.parametrize("font_size", [11, 18])
def test_new_momentum_cards_budget_risk_and_source_clock_height(root, tmp_path, font_size):
    records = []
    for i in range(N_SIGNALS):
        record = _record(i)
        record.update(type="CALL_PRICE_BREAKOUT", verdict="TAKE",
                      final_decision={"policy": "momentum_v1", "stream": "main",
                                      "entry_decision": "GO", "gamma_required": True,
                                      "reason": "configured checks pass; unvalidated"},
                      reasons=[[True, "Observed reference and source timestamp " + "x"*100]]*8)
        records.append(record)
    path = tmp_path/"momentum.jsonl"
    path.write_text("".join(json.dumps(r)+"\n" for r in records))
    dash = SignalDashboard(root, "QQQ", font_size, str(path), None, all_days=True)
    root.update()
    assert 0 < len(dash._card_frames) < MAX_CARDS
    assert dash.inner.winfo_reqheight() < X11_MAX_DIMENSION
