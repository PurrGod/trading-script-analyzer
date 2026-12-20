import pandas as pd

from scripts.audit_signal_factors import ablations
from scripts.backtest_recovered import PRICE_KEYS


def test_constant_volume_credit_does_not_improve_ranking():
    rows = []
    for i, score in enumerate((30, 50, 60)):
        factors = {k: 0 for k in PRICE_KEYS}
        factors.update(volume_strength=10, regime_aligned=score-10)
        detected = pd.Timestamp("2026-11-09T15:00:00Z") + pd.Timedelta(minutes=i)
        rows.append({"id": str(i), "day": "2026-11-09", "type": "CALL_BREAKOUT", "symbol": "QQQ",
                     "detected": detected, "end": detected+pd.Timedelta(minutes=31),
                     "return_bps": float(i), "price_score": score, "mfe_atr": 1., "mae_atr": 1.,
                     "ctx": {"score": score, "score_breakdown": factors,
                             "repair": {"audit_line": i}}})
    result = ablations(rows)
    volume = result["price_factors"]["volume_strength"]
    assert volume["constant_in_sample"]
    adjusted = volume["removed_offset_adjusted_cutoff"]["selected_ids"]
    assert adjusted == result["price_Bplus"]["selected_ids"]
    assert result["price_factors"]["htf_aligned"]["active"]["n"] == 0
