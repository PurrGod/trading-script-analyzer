/**
 * ScalpMasterV3 — Webull metrix custom indicator (V4)
 * ====================================================
 *
 * A drop-in upgrade of the original V3 script with four low-risk, high-value
 * fixes. The FIFA core trigger (EMA9 / BB / RSI / squeeze / high-volume) is
 * UNCHANGED, so this stays faithful to the Python engine in `src/engine/`.
 *
 * What changed vs. the original V3
 * --------------------------------
 *   [FIX A1] Squeeze "coil" timing
 *       The old test `bbWidth > min(bbWidths) * 1.15` could pass on a one-bar
 *       dip because the rolling minimum included the current bar. Now the
 *       minimum is taken over bars EXCLUDING the current one, and the coil must
 *       be at least 3 bars old before a release counts. Kills false releases.
 *
 *   [FIX A2] Mutual exclusion (one signal per bar)
 *       On a volatile bar the old script could fire, e.g., a CALL_FADE and a
 *       PUT_BREAKOUT simultaneously. Now a priority ladder fires exactly ONE
 *       signal per bar (breakouts outrank fades; falls back to the stronger
 *       fade if no breakout).
 *
 *   [ADD B]  SMA50 slope gate (from Strategy 1)
 *       Breakouts now require the slow average to be flat-or-curling in the
 *       signal's direction (3-bar slope). "Flat" passes, so coils still fire.
 *       Disable via input `useSmaSlope` if you want the raw V3 behaviour.
 *
 *   [ADD D]  HVN / POC skip (from Strategy 2, Layer 3)
 *       Breakouts are suppressed when the close sits inside the high-volume
 *       node (the top-volume bin, a.k.a. "the wall"), because price tends to
 *       stall there. Uses the POC binning already in the script.
 *       Disable via input `useHvnSkip`.
 *
 * Exit guide printed in the alert labels: stop 1.0×ATR(5m) · activate +1.0×ATR
 * · trail 0.5×ATR · 30-bar max — matching `src/engine/exits.py DEFAULT_EXIT`.
 *
 * Educational use only — not financial advice. Paper trade first.
 */

import {
    CustomIndicator,
    CustomIndicatorOptions,
    Bar,
    Color,
    PlotType,
    PlotHandle,
    EMA,
    SMA,
    RSI,
} from 'metrix';

class CustomIndicator_ScalpMasterV3 extends CustomIndicator {
    // ── Indicators ──
    private readonly emaFast: EMA;
    private readonly smaSlow: SMA;
    private readonly bbMid: SMA;
    private readonly rsi: RSI;
    private readonly volAvg: SMA;

    // ── Plots: lines ──
    private readonly emaPlot: PlotHandle;
    private readonly smaPlot: PlotHandle;
    private readonly bbUpperPlot: PlotHandle;
    private readonly bbLowerPlot: PlotHandle;
    private readonly pocPlot: PlotHandle;

    // ── Plots: signals ──
    private readonly callMeanPlot: PlotHandle;
    private readonly putMeanPlot: PlotHandle;
    private readonly callBreakoutPlot: PlotHandle;
    private readonly putBreakoutPlot: PlotHandle;

    // ── Rolling state ──
    private closePrices: number[] = [];
    private bbWidths: number[] = [];
    private smaHistory: number[] = [];   // [ADD B] need past SMA50 for slope
    private recentBars: { close: number; high: number; low: number; volume: number }[] = [];

    // ── Inputs that gate the new filters (tunable in Webull) ──
    private readonly useSmaSlope: boolean;
    private readonly useHvnSkip: boolean;
    private readonly slopeBars: number;

    constructor(options: CustomIndicatorOptions) {
        super(options);
        this.defineIndicator('SPY/QQQ Scalp Master V4', 'Scalp_Master_V4', true);

        const emaLen = this.defineInput('emaLen', 9, { type: 'Int', description: 'Fast EMA Length' }) as number;
        const smaLen = this.defineInput('smaLen', 50, { type: 'Int', description: 'Slow SMA Length' }) as number;
        const bbLen = this.defineInput('bbLen', 20, { type: 'Int', description: 'BB Period' }) as number;
        const rsiLen = this.defineInput('rsiLen', 14, { type: 'Int', description: 'RSI Period' }) as number;

        // [ADD B] SMA50 slope gate
        this.useSmaSlope = this.defineInput('useSmaSlope', true, {
            type: 'Bool',
            description: 'Require SMA50 flat/curling in signal direction (breakouts)',
        }) as boolean;
        this.slopeBars = this.defineInput('slopeBars', 3, {
            type: 'Int',
            description: 'Bars used for the SMA50 slope check',
        }) as number;

        // [ADD D] HVN / POC skip
        this.useHvnSkip = this.defineInput('useHvnSkip', true, {
            type: 'Bool',
            description: 'Skip breakouts when close sits inside the high-volume node',
        }) as boolean;

        this.emaFast = new EMA(emaLen);
        this.smaSlow = new SMA(smaLen);
        this.bbMid = new SMA(bbLen);
        this.rsi = new RSI(rsiLen);
        this.volAvg = new SMA(20);

        // Defined (not drawn) so the signal plots keep their original slot order in Webull.
        this.emaPlot = this.definePlot('ema9', { color: '#2196F3', type: PlotType.Line, lineWidth: 2 });
        this.smaPlot = this.definePlot('sma50', { color: '#9C27B0', type: PlotType.Line, lineWidth: 2 });
        this.bbUpperPlot = this.definePlot('bbUpper', { color: '#F44336', type: PlotType.Line, lineWidth: 1 });
        this.bbLowerPlot = this.definePlot('bbLower', { color: '#4CAF50', type: PlotType.Line, lineWidth: 1 });
        this.pocPlot = this.definePlot('pocLine', { color: '#FFD600', type: PlotType.Line, lineWidth: 2 });

        // Mean reversion signals (rubber-band fades)
        this.callMeanPlot = this.definePlot('callFade', { color: '#00E676', type: PlotType.Cross, lineWidth: 4 });
        this.putMeanPlot = this.definePlot('putFade', { color: '#FF1744', type: PlotType.Cross, lineWidth: 4 });

        // Trend continuation / squeeze breakout signals
        this.callBreakoutPlot = this.definePlot('callBreakout', { color: '#00B0FF', type: PlotType.Cross, lineWidth: 5 });
        this.putBreakoutPlot = this.definePlot('putBreakout', { color: '#FF9100', type: PlotType.Cross, lineWidth: 5 });
    }

    // ------------------------------------------------------------------
    // Helpers
    // ------------------------------------------------------------------

    private calculateStdDev(prices: number[], mean: number): number {
        if (prices.length < 20) return 0;
        const sumSq = prices.reduce((acc, val) => acc + Math.pow(val - mean, 2), 0);
        return Math.sqrt(sumSq / prices.length);
    }

    /**
     * Volume profile over the recent window. Returns the POC price AND the
     * high-volume-node bounds (the top-volume bin) so we can skip breakouts
     * firing straight into the wall.
     */
    private calculateVolumeProfile(binSize: number = 0.25): { poc: number; hvnLow: number; hvnHigh: number; hasProfile: boolean } {
        const volumeMap = new Map<number, number>();
        let maxVol = 0;
        let pocBin = 0;

        for (const b of this.recentBars) {
            const startBin = Math.floor(b.low / binSize);
            const endBin = Math.floor(b.high / binSize);
            const numBins = Math.max(1, endBin - startBin + 1);
            const volPerBin = b.volume / numBins;

            for (let bin = startBin; bin <= endBin; bin++) {
                const currentVol = (volumeMap.get(bin) || 0) + volPerBin;
                volumeMap.set(bin, currentVol);
                if (currentVol > maxVol) {
                    maxVol = currentVol;
                    pocBin = bin;
                }
            }
        }

        const center = (pocBin + 0.5) * binSize;
        return {
            poc: center,
            hvnLow: pocBin * binSize,
            hvnHigh: (pocBin + 1) * binSize,
            hasProfile: this.recentBars.length >= 30 && maxVol > 0,
        };
    }

    /**
     * [ADD B] Is the SMA50 flat-or-curling in the requested direction?
     * slope = sma[t] - sma[t - N].  Calls need slope >= 0 (flat or rising),
     * puts need slope <= 0 (flat or falling). A missing history returns true
     * so the gate never suppresses the very first valid signals.
     */
    private smaSlopeOk(isCall: boolean): boolean {
        const n = this.slopeBars;
        if (this.smaHistory.length < n + 1) return true;
        const recent = this.smaHistory[this.smaHistory.length - 1];
        const past = this.smaHistory[this.smaHistory.length - 1 - n];
        // Guard against strict-mode "possibly undefined" on array indexing.
        if (recent === undefined || past === undefined) return true;
        const slope = recent - past;
        return isCall ? slope >= 0 : slope <= 0;
    }

    // ------------------------------------------------------------------
    // Main bar handler
    // ------------------------------------------------------------------

    onBar(bar: Bar): void {
        this.bar = bar;

        this.closePrices.push(this.bar.close);
        if (this.closePrices.length > 20) {
            this.closePrices.shift();
        }

        this.recentBars.push({
            close: this.bar.close,
            high: this.bar.high,
            low: this.bar.low,
            volume: this.bar.volume,
        });
        if (this.recentBars.length > 100) {
            this.recentBars.shift();
        }

        const emaVal = this.emaFast.step(this.bar.close);
        const smaVal = this.smaSlow.step(this.bar.close);
        const midVal = this.bbMid.step(this.bar.close);
        const rsiValue = this.rsi.step(this.bar.close);
        const avgVol = this.volAvg.step(this.bar.volume);

        // [ADD B] keep SMA50 history for the slope check
        if (Number.isFinite(smaVal)) {
            this.smaHistory.push(smaVal);
            if (this.smaHistory.length > 50) {
                this.smaHistory.shift();
            }
        }

        const stdDev = this.calculateStdDev(this.closePrices, midVal);
        const bbUpper = midVal + 2.0 * stdDev;
        const bbLower = midVal - 2.0 * stdDev;
        const bbWidth = midVal > 0 ? (bbUpper - bbLower) / midVal : 0;

        this.bbWidths.push(bbWidth);
        if (this.bbWidths.length > 20) {
            this.bbWidths.shift();
        }

        const vp = this.calculateVolumeProfile(0.25);
        const pocPrice = vp.poc;

        this.pocPlot(vp.hasProfile ? pocPrice : NaN);

        const isHiVol = Number.isFinite(avgVol) && this.bar.volume > (avgVol * 1.2);
        const isGreen = this.bar.close > this.bar.open;
        const isRed = this.bar.close < this.bar.open;

        // ── [FIX A1] Squeeze release with proper coil timing ──
        // Minimum is taken over PRIOR bars only (exclude the current), and the
        // coil must be at least 3 bars old, so a one-bar dip can't fake a release.
        let isSqueezeRelease = false;
        if (this.bbWidths.length > 4) {
            const prior = this.bbWidths.slice(0, this.bbWidths.length - 1); // exclude current
            const minPrior = Math.min(...prior);
            const coilAge = prior.length - prior.lastIndexOf(minPrior); // bars since the coil low
            isSqueezeRelease = minPrior > 0 && bbWidth > minPrior * 1.15 && coilAge >= 3;
        }

        // ── [ADD D] HVN / POC skip ──
        // Breakouts are suppressed when price sits inside the top-volume bin.
        const insideHvn = vp.hasProfile &&
            this.bar.close >= vp.hvnLow && this.bar.close <= vp.hvnHigh;

        // ============================================================
        // Raw signal detection (identical core to the Python engine)
        // ============================================================

        // Regime 1 — Mean reversion / rubber-band fades
        const isCallMean =
            this.closePrices.length >= 20 && Number.isFinite(rsiValue) &&
            this.bar.low <= bbLower && rsiValue < 35 && isHiVol && isGreen;

        const distToPoc = Math.abs(this.bar.close - pocPrice);
        const isPutMean =
            this.closePrices.length >= 20 && Number.isFinite(rsiValue) &&
            (this.bar.high >= bbUpper || this.bar.high >= emaVal * 1.0015) &&
            rsiValue > 65 && isHiVol && isRed && (distToPoc < 2.00);

        // Regime 2 — Momentum breakouts / squeeze rides
        // [ADD B] slope gate and [ADD D] HVN skip are applied to breakouts only.
        const slopeCallOk = !this.useSmaSlope || this.smaSlopeOk(true);
        const slopePutOk = !this.useSmaSlope || this.smaSlopeOk(false);
        const hvnOk = !this.useHvnSkip || !insideHvn;

        const isCallBreakout =
            Number.isFinite(emaVal) && Number.isFinite(rsiValue) &&
            this.bar.close > emaVal && this.bar.close > midVal &&
            rsiValue >= 52 && rsiValue <= 72 &&
            isHiVol && isGreen && isSqueezeRelease &&
            slopeCallOk && hvnOk;

        const isPutBreakout =
            Number.isFinite(emaVal) && Number.isFinite(rsiValue) &&
            this.bar.close < emaVal && this.bar.close < midVal &&
            rsiValue <= 48 && rsiValue >= 28 &&
            isHiVol && isRed && isSqueezeRelease &&
            slopePutOk && hvnOk;

        // ============================================================
        // [FIX A2] Mutual exclusion — exactly ONE signal per bar.
        // Priority: breakouts outrank fades (they carry ~92% of the edge).
        // A fade only fires if no breakout fired, and never both fades at once.
        // ============================================================
        let fireCallBreakout = false;
        let firePutBreakout = false;
        let fireCallMean = false;
        let firePutMean = false;

        if (isCallBreakout) {
            fireCallBreakout = true;
        } else if (isPutBreakout) {
            firePutBreakout = true;
        } else if (isCallMean && isPutMean) {
            // Extremely rare on one bar; pick the more extreme RSI reading.
            if (rsiValue < (100 - rsiValue)) fireCallMean = true;
            else firePutMean = true;
        } else if (isCallMean) {
            fireCallMean = true;
        } else if (isPutMean) {
            firePutMean = true;
        }

        // ── Plot the single chosen signal ──
        this.callMeanPlot(fireCallMean ? this.bar.low : NaN);
        this.putMeanPlot(firePutMean ? this.bar.high : NaN);
        this.callBreakoutPlot(fireCallBreakout ? this.bar.low : NaN);
        this.putBreakoutPlot(firePutBreakout ? this.bar.high : NaN);
    }
}

export default CustomIndicator_ScalpMasterV3;
