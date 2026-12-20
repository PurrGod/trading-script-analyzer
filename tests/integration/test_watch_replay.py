"""Tests for the historical replay feed (`watch --replay --date`).

The date-selection helper is the heart of the feature: it must return the
requested session when it exists, roll back to the most recent session on or
before a weekend/holiday, and never silently jump to a *newer* day.
"""

import pandas as pd

from src.runner.watch import _pick_target_day


def _df(*days: str) -> pd.DataFrame:
    """Build a DataFrame whose index spans the given YYYY-MM-DD days."""
    idx = pd.DatetimeIndex(
        [pd.Timestamp(f"{d} 09:31") for d in days]
        + [pd.Timestamp(f"{d} 15:59") for d in days]
    ).sort_values()
    return pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1},
        index=idx,
    )


class TestPickTargetDay:
    def test_exact_day_in_data(self):
        df = _df("2026-09-29", "2026-09-30", "2026-10-01")
        assert _pick_target_day(df, "2026-09-30") == pd.Timestamp("2026-09-30")

    def test_no_date_returns_latest(self):
        df = _df("2026-09-29", "2026-09-30")
        assert _pick_target_day(df, None) == pd.Timestamp("2026-09-30")

    def test_weekend_rolls_back_to_prior_session(self):
        # Request Saturday Oct 3; latest session on/before is Fri Oct 2.
        df = _df("2026-10-01", "2026-10-02")
        assert _pick_target_day(df, "2026-10-03") == pd.Timestamp("2026-10-02")

    def test_future_date_rolls_back_not_forward(self):
        df = _df("2026-10-01", "2026-10-02")
        assert _pick_target_day(df, "2027-01-01") == pd.Timestamp("2026-10-02")

    def test_date_before_all_data_returns_none(self):
        df = _df("2026-10-01", "2026-10-02")
        assert _pick_target_day(df, "2026-09-01") is None

    def test_empty_data_returns_none(self):
        empty = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        assert _pick_target_day(empty, "2026-10-05") is None


class TestLoadCachedDay:
    """`_load_cached_day` recovers a session that only exists in the .cache/."""

    def test_reads_session_from_cache_dir(self, tmp_path, monkeypatch):
        from src.runner import watch as watch_mod

        monkeypatch.chdir(tmp_path)
        cache = tmp_path / ".cache"
        cache.mkdir()

        s30 = pd.date_range("2026-09-30 09:31", periods=3, freq="1min")
        s05 = pd.date_range("2026-10-05 09:31", periods=5, freq="1min")
        pd.DataFrame(
            {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1}, index=s30
        ).to_parquet(cache / "a.parquet")
        pd.DataFrame(
            {"open": 2.0, "high": 2.0, "low": 2.0, "close": 2.0, "volume": 1}, index=s05
        ).to_parquet(cache / "b.parquet")

        df = watch_mod._load_cached_day("2026-10-05")
        assert len(df) == 5
        assert df.index[0].strftime("%Y-%m-%d") == "2026-10-05"

    def test_returns_empty_when_day_absent(self, tmp_path, monkeypatch):
        from src.runner import watch as watch_mod

        monkeypatch.chdir(tmp_path)
        (tmp_path / ".cache").mkdir()
        s = pd.date_range("2026-09-30 09:31", periods=3, freq="1min")
        pd.DataFrame(
            {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1}, index=s
        ).to_parquet(tmp_path / ".cache" / "x.parquet")

        assert watch_mod._load_cached_day("2026-10-05").empty


class TestPrependWarmup:
    """`_prepend_warmup` primes the indicator windows before 09:30."""

    def _day(self, day: str, n: int, price: float) -> pd.DataFrame:
        idx = pd.date_range(f"{day} 09:30", periods=n, freq="1min")
        return pd.DataFrame(
            {"open": price, "high": price, "low": price, "close": price, "volume": 1},
            index=idx,
        )

    def test_prepends_prior_cached_session(self, tmp_path, monkeypatch):
        from src.runner import watch as watch_mod

        monkeypatch.chdir(tmp_path)
        cache = tmp_path / ".cache"
        cache.mkdir()
        # A prior session long enough to satisfy the ~100-bar warm-up.
        self._day("2026-10-02", 150, 1.0).to_parquet(cache / "prior.parquet")

        target = self._day("2026-10-05", 390, 2.0)
        out = watch_mod._prepend_warmup(target, "SPY", "2026-10-05")

        # Warm-up bars from Oct 2 precede the Oct 5 session.
        assert out.index[0].strftime("%Y-%m-%d") == "2026-10-02"
        assert out.index[-1].strftime("%Y-%m-%d") == "2026-10-05"
        # Target session is fully preserved, not truncated.
        target_bars = out.loc[out.index.normalize() == pd.Timestamp("2026-10-05")]
        assert len(target_bars) == 390

    def test_no_warmup_when_history_already_present(self):
        from src.runner import watch as watch_mod

        already = pd.concat([self._day("2026-10-02", 120, 1.0), self._day("2026-10-05", 60, 2.0)])
        already = already.sort_index()
        out = watch_mod._prepend_warmup(already, "SPY", "2026-10-05")
        # Returns unchanged (no double-prepend).
        assert len(out) == len(already)
