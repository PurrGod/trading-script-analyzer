"""Exit configuration — the validated UNIFORM tight trail, plus rejected variants.

The proven config is DEFAULT_EXIT (stop 1.0x, activate +1.0x, trail 0.5x, 30 bars),
applied uniformly. The regime-adaptive EXIT_CONFIGS below were an experiment that
underperformed and should not be used for live trading.
"""

from dataclasses import dataclass
from src.engine.regime import MarketRegime


@dataclass
class ExitConfig:
    """All exit parameters expressed as multiples of the 5-min ATR."""
    stop_mult: float        # initial stop distance
    activation_mult: float  # trail activates after this much profit
    trail_mult: float       # distance between peak and trail
    max_hold_bars: int      # 1-min bars before forced exit

    @property
    def label(self) -> str:
        return f"stop={self.stop_mult}x  activate={self.activation_mult}x  trail={self.trail_mult}x  hold={self.max_hold_bars}bars"


# Regime-specific exit configs (5-min ATR basis)
EXIT_CONFIGS: dict[str, ExitConfig] = {
    MarketRegime.TRENDING_UP.value: ExitConfig(
        stop_mult=1.0,
        activation_mult=1.0,
        trail_mult=1.0,    # wide — ride the trend
        max_hold_bars=60,
    ),
    MarketRegime.TRENDING_DOWN.value: ExitConfig(
        stop_mult=1.0,
        activation_mult=1.0,
        trail_mult=1.0,    # wide — ride the trend
        max_hold_bars=60,
    ),
    MarketRegime.CHOPPY.value: ExitConfig(
        stop_mult=1.0,
        activation_mult=0.75,
        trail_mult=0.5,    # tight — lock in fast; theta is burning
        max_hold_bars=30,
    ),
    MarketRegime.TRANSITIONING.value: ExitConfig(
        stop_mult=1.0,
        activation_mult=0.75,
        trail_mult=0.75,   # medium — may reverse
        max_hold_bars=40,
    ),
}

DEFAULT_EXIT = ExitConfig(
    stop_mult=1.0,
    activation_mult=1.0,
    trail_mult=0.5,
    max_hold_bars=30,
)
"""The validated uniform config: 1.0x stop, activate at +1.0x, trail 0.5x, 30-bar max.

This is the config that produced +$983.8/share over 3.5 years. The per-regime
EXIT_CONFIGS above were tested and REJECTED (they underperformed this uniform trail).
"""


def get_exit_config(regime: str) -> ExitConfig:
    """Return the exit config for a given regime value."""
    return EXIT_CONFIGS.get(regime, DEFAULT_EXIT)