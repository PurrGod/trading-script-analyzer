

def test_price_falls_back_to_the_archive_when_itick_fails(tmp_path, monkeypatch):
    """iTick 'auth failed' must not take SPX's levels/alerts down with it."""
    import json

    import pandas as pd
    import pytest

    from src.data import gex_candles
    from src.scanner.live import ArchivePriceProvider, FallbackPriceProvider

    monkeypatch.setattr(gex_candles, "ARCHIVE", tmp_path)
    rows = [["2026-12-17T14:30:00", 7170.0, 7172.0, 7169.0, 7171.0],
            ["2026-12-17T14:31:00", 7171.0, 7174.0, 7170.0, 7173.0]]
    (tmp_path / "gex_archive_SPX_2026-12-17.jsonl").write_text(
        "\n".join(json.dumps({"ts": r[0], "price": r[4], "ladder": [[7170.0, 1e9]]})
                  for r in rows) + "\n")

    class Broken:
        async def bars_1m(self, symbol):
            raise RuntimeError("iTick kline SPX: auth failed")

    async def run():
        df = await FallbackPriceProvider(Broken(), ArchivePriceProvider()).bars_1m("SPX")
        assert len(df) == 2
        assert list(df.columns)[:4] == ["open", "high", "low", "close"]
        assert df["close"].iloc[-1] == 7173.0
        assert str(df.index.tz) is not None

        with pytest.raises(RuntimeError, match="auth failed"):
            await FallbackPriceProvider(Broken()).bars_1m("SPX")

    import asyncio
    asyncio.run(run())
