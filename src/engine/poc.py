"""Dynamic Point of Control (POC) calculation using volume profile binning.

Delegates to src.engine.volume_profile.build_volume_profile for the
actual computation, then returns only the POC.  Signature and behaviour
are fully backward-compatible with the previous implementation.
"""

import pandas as pd

from src.engine.volume_profile import DEFAULT_BIN_SIZE, build_volume_profile


def calc_dynamic_poc(df: pd.DataFrame, bin_size: float = DEFAULT_BIN_SIZE) -> float:
    """Calculate the POC — delegates to build_volume_profile.

    Args:
        df: DataFrame with 'high', 'low', 'volume' columns.
        bin_size: Bin size (default 0.25).

    Returns:
        POC price level as float.
    """
    if df.empty:
        raise ValueError("Cannot calculate POC from an empty DataFrame")
    required = {"high", "low", "volume"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"DataFrame missing required columns: {missing}")
    return build_volume_profile(df, bin_size=bin_size).poc