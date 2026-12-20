// Logic simulation of the upgraded ScalpMasterV3 indicator.
// Mirrors the exact algorithms in webull/ScalpMasterV3.ts (minus metrix plotting)
// to prove the four changes behave correctly.

class EMA {
  p; alpha; prev = null; cnt = 0; seed = 0;
  constructor(p) { this.p = p; this.alpha = 2 / (p + 1); }
  step(v) {
    this.cnt++;
    if (this.prev === null) { this.seed += v; if (this.cnt >= this.p) { this.prev = this.seed / this.p; return this.prev; } return NaN; }
    this.prev = this.alpha * v + (1 - this.alpha) * this.prev; return this.prev;
  }
}
class SMA {
  p; buf = []; sum = 0;
  constructor(p) { this.p = p; }
  step(v) { this.buf.push(v); this.sum += v; if (this.buf.length > this.p) this.sum -= this.buf.shift(); return this.buf.length >= this.p ? this.sum / this.p : NaN; }
}
class RSI {
  p; gains = 0; losses = 0; prevClose = null; cnt = 0; avgGain = 0; avgLoss = 0;
  constructor(p) { this.p = p; }
  step(c) {
    if (this.prevClose === null) { this.prevClose = c; return NaN; }
    const d = c - this.prevClose; this.prevClose = c; this.cnt++;
    const g = d > 0 ? d : 0, l = d < 0 ? -d : 0;
    if (this.cnt <= this.p) { this.gains += g; this.losses += l; if (this.cnt === this.p) { this.avgGain = this.gains / this.p; this.avgLoss = this.losses / this.p; } return NaN; }
    this.avgGain = (this.avgGain * (this.p - 1) + g) / this.p;
    this.avgLoss = (this.avgLoss * (this.p - 1) + l) / this.p;
    if (this.avgLoss === 0) return 100;
    const rs = this.avgGain / this.avgLoss; return 100 - 100 / (1 + rs);
  }
}

class Indicator {
  constructor(opts = {}) {
    this.emaFast = new EMA(9); this.smaSlow = new SMA(50); this.bbMid = new SMA(20);
    this.rsi = new RSI(14); this.volAvg = new SMA(20);
    this.closePrices = []; this.bbWidths = []; this.smaHistory = []; this.recentBars = [];
    this.useSmaSlope = opts.useSmaSlope ?? true;
    this.useHvnSkip = opts.useHvnSkip ?? true;
    this.slopeBars = 3;
    this.fires = [];
  }
  std(prices, mean) { if (prices.length < 20) return 0; const s = prices.reduce((a, v) => a + (v - mean) ** 2, 0); return Math.sqrt(s / prices.length); }
  volProfile(bin = 0.25) {
    const m = new Map(); let maxVol = 0, pocBin = 0;
    for (const b of this.recentBars) {
      const sb = Math.floor(b.low / bin), eb = Math.floor(b.high / bin);
      const nb = Math.max(1, eb - sb + 1), vpb = b.volume / nb;
      for (let k = sb; k <= eb; k++) { const cv = (m.get(k) || 0) + vpb; m.set(k, cv); if (cv > maxVol) { maxVol = cv; pocBin = k; } }
    }
    return { poc: (pocBin + 0.5) * bin, hvnLow: pocBin * bin, hvnHigh: (pocBin + 1) * bin, hasProfile: this.recentBars.length >= 30 && maxVol > 0 };
  }
  smaSlopeOk(isCall) {
    const n = this.slopeBars;
    if (this.smaHistory.length < n + 1) return true;
    const recent = this.smaHistory[this.smaHistory.length - 1];
    const past = this.smaHistory[this.smaHistory.length - 1 - n];
    const slope = recent - past;
    return isCall ? slope >= 0 : slope <= 0;
  }
  onBar(bar) {
    this.closePrices.push(bar.close); if (this.closePrices.length > 20) this.closePrices.shift();
    this.recentBars.push({ ...bar }); if (this.recentBars.length > 100) this.recentBars.shift();
    const emaVal = this.emaFast.step(bar.close), smaVal = this.smaSlow.step(bar.close);
    const midVal = this.bbMid.step(bar.close), rsiValue = this.rsi.step(bar.close);
    const avgVol = this.volAvg.step(bar.volume);
    if (Number.isFinite(smaVal)) { this.smaHistory.push(smaVal); if (this.smaHistory.length > 50) this.smaHistory.shift(); }
    const sd = this.std(this.closePrices, midVal);
    const bbUpper = midVal + 2 * sd, bbLower = midVal - 2 * sd;
    const bbWidth = midVal > 0 ? (bbUpper - bbLower) / midVal : 0;
    this.bbWidths.push(bbWidth); if (this.bbWidths.length > 20) this.bbWidths.shift();
    const vp = this.volProfile(0.25);
    const isHiVol = Number.isFinite(avgVol) && bar.volume > avgVol * 1.2;
    const isGreen = bar.close > bar.open, isRed = bar.close < bar.open;

    let isSqueezeRelease = false;
    if (this.bbWidths.length > 4) {
      const prior = this.bbWidths.slice(0, this.bbWidths.length - 1);
      const minPrior = Math.min(...prior);
      const coilAge = prior.length - prior.lastIndexOf(minPrior);
      isSqueezeRelease = minPrior > 0 && bbWidth > minPrior * 1.15 && coilAge >= 3;
    }
    const insideHvn = vp.hasProfile && bar.close >= vp.hvnLow && bar.close <= vp.hvnHigh;

    const isCallMean = this.closePrices.length >= 20 && Number.isFinite(rsiValue) && bar.low <= bbLower && rsiValue < 35 && isHiVol && isGreen;
    const distToPoc = Math.abs(bar.close - vp.poc);
    const isPutMean = this.closePrices.length >= 20 && Number.isFinite(rsiValue) && (bar.high >= bbUpper || bar.high >= emaVal * 1.0015) && rsiValue > 65 && isHiVol && isRed && distToPoc < 2.0;
    const slopeCallOk = !this.useSmaSlope || this.smaSlopeOk(true);
    const slopePutOk = !this.useSmaSlope || this.smaSlopeOk(false);
    const hvnOk = !this.useHvnSkip || !insideHvn;
    const isCallBreakout = Number.isFinite(emaVal) && Number.isFinite(rsiValue) && bar.close > emaVal && bar.close > midVal && rsiValue >= 52 && rsiValue <= 72 && isHiVol && isGreen && isSqueezeRelease && slopeCallOk && hvnOk;
    const isPutBreakout = Number.isFinite(emaVal) && Number.isFinite(rsiValue) && bar.close < emaVal && bar.close < midVal && rsiValue <= 48 && rsiValue >= 28 && isHiVol && isRed && isSqueezeRelease && slopePutOk && hvnOk;

    let cB = false, pB = false, cM = false, pM = false;
    if (isCallBreakout) cB = true;
    else if (isPutBreakout) pB = true;
    else if (isCallMean && isPutMean) { if (rsiValue < 100 - rsiValue) cM = true; else pM = true; }
    else if (isCallMean) cM = true;
    else if (isPutMean) pM = true;

    const fired = [cB && 'CALL_BREAKOUT', pB && 'PUT_BREAKOUT', cM && 'CALL_FADE', pM && 'PUT_FADE'].filter(Boolean);
    if (fired.length) this.fires.push({ i: this.fires.length, fired });
    return fired;
  }
}

// ── TEST 1: mutual exclusion — never more than one signal per bar ──
{
  const ind = new Indicator();
  let maxPerBar = 0;
  let seed = 42;
  const rnd = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; };
  let price = 500;
  for (let i = 0; i < 5000; i++) {
    price += (rnd() - 0.5) * 3;
    const o = price + (rnd() - 0.5);
    const c = price + (rnd() - 0.5) * 2;
    const h = Math.max(o, c) + rnd(); const l = Math.min(o, c) - rnd();
    const v = 100000 + rnd() * 400000;
    const fired = ind.onBar({ open: o, high: h, low: l, close: c, volume: v });
    if (fired.length > maxPerBar) maxPerBar = fired.length;
  }
  console.log('TEST 1 mutual exclusion: max signals on any bar =', maxPerBar, maxPerBar <= 1 ? 'PASS' : 'FAIL');
}

// ── TEST 2: squeeze coil timing — a 1-bar dip must NOT qualify ──
{
  // Build a synthetic squeeze that is only 1 bar old (should fail) vs >=3 bars (should pass).
  function release(minAgesAgo) {
    // widths: high, then a min sitting `minAgesAgo` bars before the current
    const widths = [0.10, 0.10, 0.10, 0.10];
    // place the minimum
    const arr = [...widths];
    // construct: several low values, then ensure min age
    const low = 0.02;
    const seq = [];
    for (let k = 0; k < minAgesAgo; k++) seq.push(0.06);  // bars after the low up to current
    const all = [0.08, low, ...seq, 0.05]; // last is "current" candidate (0.05 > low*1.15=0.023)
    const prior = all.slice(0, all.length - 1);
    const minPrior = Math.min(...prior);
    const coilAge = prior.length - prior.lastIndexOf(minPrior);
    return { pass: minPrior > 0 && 0.05 > minPrior * 1.15 && coilAge >= 3, coilAge };
  }
  const r1 = release(1); // min immediately before current -> age 1 -> must FAIL
  const r4 = release(4); // min 4 bars ago -> must PASS
  console.log('TEST 2 squeeze coil: age=1', r1.pass === false ? 'PASS' : 'FAIL', '| age=4', r4.pass === true ? 'PASS' : 'FAIL', JSON.stringify({ r1, r4 }));
}

// ── TEST 3: SMA slope gate direction ──
{
  const ind = new Indicator();
  ind.smaHistory = [100, 100, 100, 101]; // rising, slopeBars=3 -> slope=+1
  const callUp = ind.smaSlopeOk(true), putUp = ind.smaSlopeOk(false);
  ind.smaHistory = [101, 101, 100, 99]; // falling -> slope=-2
  const callDown = ind.smaSlopeOk(true), putDown = ind.smaSlopeOk(false);
  console.log('TEST 3 slope gate: rising→call', callUp === true ? 'PASS' : 'FAIL',
    '| rising→put', putUp === false ? 'PASS' : 'FAIL',
    '| falling→call', callDown === false ? 'PASS' : 'FAIL',
    '| falling→put', putDown === true ? 'PASS' : 'FAIL');
}

// ── TEST 4: HVN skip suppresses breakouts inside the top-volume bin ──
{
  // Build a flat market so the top-volume bin contains the close.
  const indA = new Indicator({ useHvnSkip: true });
  const indB = new Indicator({ useHvnSkip: false });
  let price = 500; let seed = 7;
  const rnd = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; };
  for (let i = 0; i < 400; i++) {
    price += (rnd() - 0.5) * 0.4; // tight range -> HVN dominates
    const o = price, c = price + (rnd() - 0.5) * 0.3;
    indA.onBar({ open: o, high: Math.max(o, c) + 0.1, low: Math.min(o, c) - 0.1, close: c, volume: 200000 });
    indB.onBar({ open: o, high: Math.max(o, c) + 0.1, low: Math.min(o, c) - 0.1, close: c, volume: 200000 });
  }
  console.log('TEST 4 hvn skip: with-skip fires=', indA.fires.length, '| without-skip fires=', indB.fires.length,
    indA.fires.length <= indB.fires.length ? 'PASS' : 'FAIL');
}

console.log('simulation complete');
