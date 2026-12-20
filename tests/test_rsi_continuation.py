from scripts.backtest_rsi_continuation import rsi_allowed


def test_extreme_rsi_requires_directionally_aligned_trend():
    assert not rsi_allowed(80., "CALL", "up")
    assert rsi_allowed(80., "CALL", "up", relaxed=True)
    assert not rsi_allowed(80., "CALL", "down", relaxed=True)
    assert rsi_allowed(20., "PUT", "down", relaxed=True)
    assert not rsi_allowed(20., "PUT", "up", relaxed=True)


def test_existing_bands_unchanged_and_no_weak_momentum_admitted():
    for x in (52., 60., 72.):
        assert rsi_allowed(x, "CALL", "flat") == rsi_allowed(x, "CALL", "flat", True)
    assert not rsi_allowed(45., "CALL", "up", True)
    assert not rsi_allowed(55., "PUT", "down", True)
    assert not rsi_allowed(float("nan"), "CALL", "up", True)
