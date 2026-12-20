"""GEXfocus history backfill (archive frames) and index bar aliases."""

from src.data.bars import yahoo_symbol


def test_build_frames_from_history_payload():
    from scripts.gex_backfill import build_frames

    payload = {"data": [
        {"ts_iso": "2026-12-04T09:29:00-05:00", "spot": 7405.98,
         "net_exposure": -1.2e9,
         "bars": [{"strike": 7160.0, "calls": 0.0, "puts": -1.6e8,
                   "total": -1.6e8, "gross": 1.6e8},
                  {"strike": "bad", "total": 1}]}]}
    frames = build_frames(payload)
    assert len(frames) == 1
    f = frames[0]
    assert f["price"] == 7405.98 and f["net_gex"] == -1.2e9
    assert f["regular_hours"] is True
    assert f["ladder"] == [{"strike": 7160.0, "total": -1.6e8, "calls": 0.0,
                            "puts": -1.6e8}]
    assert f["ts"].startswith("2026-12-04T09:29")


def test_build_frames_skips_snapshots_without_a_ladder():
    from scripts.gex_backfill import build_frames

    assert build_frames({"data": [{"ts_iso": "2026-12-04T09:29:00-05:00",
                                   "bars": []}]}) == []
    assert build_frames({}) == []


def test_build_frames_derives_call_put_totals_and_max_strike():
    from scripts.gex_backfill import build_frames

    payload = {"data": [{
        "ts_iso": "2026-12-07T10:00:00-05:00", "spot": 642.0, "net_exposure": -1.2e9,
        "bars": [{"strike": 640.0, "calls": 5e8, "puts": -3e8, "total": 2e8},
                 {"strike": 645.0, "calls": 5e7, "puts": -1.5e9, "total": -1.45e9}]}]}
    f = build_frames(payload)[0]
    assert f["gex_calls"] == 5.5e8 and f["gex_puts"] == -1.8e9
    assert f["lad_max_gamma_strike"] == 645.0      # largest |total|, ladder-derived
    # Must NOT masquerade as the NDF stream's field: the scrubber draws its gold
    # dot from that name, and history never carries the stream's value.
    assert "max_gamma_strike" not in f


def test_merge_flow_by_minute_with_fallback():
    from scripts.gex_backfill import build_frames, merge_flow

    frames = build_frames({"data": [
        {"ts_iso": "2026-12-07T10:00:00-05:00", "spot": 1.0, "net_exposure": 0,
         "bars": [{"strike": 1.0, "total": 1.0}]},
        {"ts_iso": "2026-12-07T10:05:00-05:00", "spot": 2.0, "net_exposure": 0,
         "bars": [{"strike": 1.0, "total": 1.0}]}]})
    ndf = [
        {"ts": "2026-12-07T10:00:00.5-05:00", "ndf": 5e8, "fep": 1.5,
         "net_call_premium": 3e8, "net_put_premium": 2e8,
         "net_call_premium_0dte": 1e8, "net_put_premium_0dte": -4e7,
         "delta_exposure": -1e9, "threshold_long": 4e8, "threshold_short": 6e8},
        {"ts": "2026-12-07T10:06:00.1-05:00", "ndf": 7e8, "fep": 1.6},
    ]
    assert merge_flow(frames, ndf) == 2
    assert frames[0]["ndf"] == 5e8 and frames[0]["fep"] == 1.5
    assert frames[0]["net_premium_0dte"] == 6e7          # 1e8 + -4e7
    assert frames[0]["delta_exposure"] == -1e9
    assert frames[1]["ndf"] == 7e8                        # matched via +1 minute
    # no ndf -> no-op
    assert merge_flow(frames, []) == 0



def test_bar_aliases_map_indexes_to_yahoo_caret_tickers():
    assert yahoo_symbol("spx") == "^GSPC"
    assert yahoo_symbol("SPXW") == "^GSPC"
    assert yahoo_symbol("NDX") == "^NDX"
    assert yahoo_symbol("QQQ") is None      # stocks stay on Webull


def test_merge_flow_copies_the_0dte_premium_legs():
    """The FLOW 0C/0P lines read these two fields; the sum alone is not enough."""
    from scripts.gex_backfill import merge_flow

    frames = [{"ts": "2026-12-17T10:00:00-05:00", "ladder": [[7000.0, 1e9]]}]
    rows = [{"ts": "2026-12-17T10:00:00-05:00", "ndf": 1e8, "fep": 7010.0,
             "net_call_premium": 5e6, "net_put_premium": -2e6,
             "net_call_premium_0dte": 1.5e6, "net_put_premium_0dte": -0.5e6}]
    assert merge_flow(frames, rows) == 1
    f = frames[0]
    assert f["net_call_premium_0dte"] == 1.5e6
    assert f["net_put_premium_0dte"] == -0.5e6
    assert f["net_premium_0dte"] == 1.0e6          # sum of the legs
    assert f["ndf"] == 1e8 and f["fep"] == 7010.0


def test_merge_flow_fill_only_never_coarsens_live_frames():
    """A repair pass must fill gaps, not overwrite 5 s live flow with minute data."""
    from scripts.gex_backfill import merge_flow

    live = {"ts": "2026-12-17T10:00:12-05:00", "ndf": 9e7, "fep": 7009.5,
            "net_call_premium_0dte": 4e6, "net_put_premium_0dte": -1e6,
            "net_premium_0dte": 3e6, "flow_as_of": "2026-12-17T15:00:12Z"}
    stale_free = {"ts": "2026-12-17T10:01:00-05:00", "ndf": None}
    rows = [{"ts": "2026-12-17T10:00:00-05:00", "ndf": 1e8, "fep": 7010.0,
             "net_call_premium_0dte": 1e6, "net_put_premium_0dte": 2e6}]
    merge_flow([live, stale_free], rows, fill_only=True)
    assert live["ndf"] == 9e7 and live["fep"] == 7009.5          # untouched
    assert live["net_premium_0dte"] == 3e6
    assert live["flow_as_of"] == "2026-12-17T15:00:12Z"
    assert stale_free["ndf"] == 1e8                              # gap filled


def test_backfill_explicit_date_merges_into_partial_archive(tmp_path, monkeypatch):
    """Replay backfill: one explicit session, merge under the live archive."""
    import json

    import httpx

    import scripts.gex_backfill as gb

    calls = []

    class Resp:
        def __init__(self, payload, status=200):
            self._payload = payload
            self.status_code = status

        def json(self):
            return self._payload

        def raise_for_status(self):
            pass

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None, headers=None):
            calls.append((url, params))
            if url.endswith("/history/greeks/gex"):
                return Resp({"data": [
                    {"ts_iso": "2026-12-17T09:30:00-05:00", "spot": 7000.0,
                     "net_exposure": 1e9,
                     "bars": [{"strike": 7000.0, "total": 1e9}]},
                    {"ts_iso": "2026-12-17T12:18:00-05:00", "spot": 7010.0,
                     "net_exposure": 1e9,
                     "bars": [{"strike": 7010.0, "total": 1e9}]},
                ]})
            if url.endswith("/history/ndf"):
                return Resp({"data": [
                    {"ts": "2026-12-17T09:30:00-05:00", "ndf": 5e7, "fep": 7001.0,
                     "net_call_premium_0dte": 1e6, "net_put_premium_0dte": 2e6},
                ]})
            raise AssertionError(url)

    monkeypatch.setattr(httpx, "Client", FakeClient)
    archive = tmp_path / "gex_archive_QQQ_2026-12-17.jsonl"
    archive.write_text(json.dumps({
        "ts": "2026-12-17T12:18:10-05:00", "price": 7011.0,
        "ladder": [{"strike": 7010.0, "total": 1e9}], "source": "live"}) + "\n")
    res = gb.backfill(["QQQ"], 1, tmp_path, merge=True, dates=["2026-12-17"])
    assert "merged +1" in res["QQQ"]["2026-12-17"]
    rows = [json.loads(line) for line in archive.read_text().splitlines()]
    ts = [r["ts"][11:19] for r in rows]
    assert "09:30:00" in ts and any(t.startswith("12:18:10") for t in ts)
    f = next(r for r in rows if r["ts"].startswith("2026-12-17T09:30"))
    assert f["ndf"] == 5e7 and f["net_premium_0dte"] == 3e6
    assert not any("/sessions" in c[0] for c in calls)
