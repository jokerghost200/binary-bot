"""Stratégie ADAPTATIVE : le bot regarde d'abord dans quel « régime » est le
marché, puis applique la méthode qui y fonctionne.

RÉGIME (ADX 14 = force de la tendance, 0-100) :
  • ADX < ADX_TREND  -> RANGE    : le prix oscille, on joue le RETOURNEMENT
  • ADX >= ADX_TREND -> TENDANCE : le prix file, on SUIT la tendance
    (et on n'essaie JAMAIS de parier contre elle).

RANGE — retournement (pour un CALL, l'inverse pour un PUT) :
  +2  RSI sort de la survente (repasse au-dessus de RSI_LOW)
  +2  clôture précédente SOUS la bande de Bollinger basse, dernière revenue dedans
  +1  longue mèche basse (acheteurs présents)
  +1  bougie verte
  +1  ADX faible (< 15) : marché vraiment sans direction
  Déclencheur obligatoire : RSI ou Bollinger.

TENDANCE — reprise après repli (pour un CALL en tendance haussière) :
  conditions : EMA 9 > EMA 21, +DI > -DI
  +2  repli : la bougie a touché l'EMA 9 (ou dessous) puis a clôturé au-dessus
  +1  bougie verte
  +1  longue mèche basse
  +1  RSI entre 45 et 70 (élan haussier sans excès)
  +1  ADX >= 30 (tendance forte)
  +1  la tendance accélère (ADX en hausse)
  Déclencheur obligatoire : le repli/rebond sur l'EMA 9.

C'est une base, PAS une stratégie gagnante garantie : le CSV des trades (colonne
« regime ») sert à mesurer chaque méthode séparément.
"""
from math import sqrt
from typing import Dict, List, Optional, Tuple


def ema(values: List[float], period: int) -> List[float]:
    if len(values) < period:
        return []
    k = 2 / (period + 1)
    out = [sum(values[:period]) / period]
    for v in values[period:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(values: List[float], period: int) -> List[float]:
    if len(values) <= period:
        return []
    gains, losses = [], []
    for a, b in zip(values[:-1], values[1:]):
        d = b - a
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period

    def _val(g, l):
        return 100.0 if l == 0 else 100 - 100 / (1 + g / l)

    out = [_val(avg_g, avg_l)]
    for g, l in zip(gains[period:], losses[period:]):
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
        out.append(_val(avg_g, avg_l))
    return out


def bollinger(values: List[float], period: int = 20, k: float = 2.0) -> Optional[Tuple[float, float, float]]:
    if len(values) < period:
        return None
    w = values[-period:]
    m = sum(w) / period
    sd = sqrt(sum((x - m) ** 2 for x in w) / period)
    return m - k * sd, m, m + k * sd


def adx(h: List[float], l: List[float], c: List[float], period: int = 14):
    """ADX de Wilder. Retourne (adx, +DI, -DI) sous forme de listes (les plus récents à la fin)."""
    n = len(c)
    if n < 2 * period + 2:
        return [], [], []
    tr, pdm, mdm = [], [], []
    for i in range(1, n):
        up, down = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if up > down and up > 0 else 0.0)
        mdm.append(down if down > up and down > 0 else 0.0)
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))

    def wilder(x):
        out = [sum(x[:period])]
        for v in x[period:]:
            out.append(out[-1] - out[-1] / period + v)
        return out

    s_tr, s_p, s_m = wilder(tr), wilder(pdm), wilder(mdm)
    pdi = [100 * p / t if t else 0.0 for p, t in zip(s_p, s_tr)]
    mdi = [100 * m / t if t else 0.0 for m, t in zip(s_m, s_tr)]
    dx = [100 * abs(p - m) / (p + m) if (p + m) else 0.0 for p, m in zip(pdi, mdi)]
    adx_v = [sum(dx[:period]) / period]
    for v in dx[period:]:
        adx_v.append((adx_v[-1] * (period - 1) + v) / period)
    return adx_v, pdi, mdi


def analyze(candles: List[Dict], cfg) -> Optional[Dict]:
    """Analyse des bougies (ancienne -> récente). Retourne un dict avec
    direction ('call'/'put'/None), score, régime et valeurs des indicateurs."""
    need = max(cfg.ema_slow + 6, cfg.rsi_period + 3, 22, 2 * 14 + 4)
    if len(candles) < need:
        return None
    o = [float(c["open"]) for c in candles]
    h = [float(c["high"]) for c in candles]
    l = [float(c["low"]) for c in candles]
    cl = [float(c["close"]) for c in candles]

    r = rsi(cl, cfg.rsi_period)
    prev_rsi, last_rsi = r[-2], r[-1]
    bb_prev = bollinger(cl[:-1], 20, 2.0)
    bb_now = bollinger(cl, 20, 2.0)
    e_fast = ema(cl, 9)
    e_slow = ema(cl, cfg.ema_slow)
    ax, pdi, mdi = adx(h, l, cl, 14)
    adx_now, adx_prev = ax[-1], ax[-2]
    slope = e_slow[-1] - e_slow[-6]

    rng = (h[-1] - l[-1]) or 1e-12
    body_top, body_bot = max(o[-1], cl[-1]), min(o[-1], cl[-1])
    lower_wick = (body_bot - l[-1]) / rng
    upper_wick = (h[-1] - body_top) / rng
    green = cl[-1] > o[-1]
    red = cl[-1] < o[-1]

    trending = adx_now >= cfg.adx_trend
    call = put = 0
    call_trig = put_trig = False
    if not trending:
        # ---- RANGE : retournement sur excès
        call_trig_rsi = prev_rsi < cfg.rsi_low <= last_rsi
        put_trig_rsi = prev_rsi > cfg.rsi_high >= last_rsi
        call_trig_bb = cl[-2] < bb_prev[0] and cl[-1] > bb_now[0]
        put_trig_bb = cl[-2] > bb_prev[2] and cl[-1] < bb_now[2]
        calm = adx_now < 15
        call = 2 * call_trig_rsi + 2 * call_trig_bb + (lower_wick >= 0.4) + green + calm
        put = 2 * put_trig_rsi + 2 * put_trig_bb + (upper_wick >= 0.4) + red + calm
        call_trig, put_trig = call_trig_rsi or call_trig_bb, put_trig_rsi or put_trig_bb
    else:
        # ---- TENDANCE : on suit la tendance, entrée sur repli vers l'EMA 9
        up = e_fast[-1] > e_slow[-1] and pdi[-1] > mdi[-1]
        down = e_fast[-1] < e_slow[-1] and mdi[-1] > pdi[-1]
        strong = adx_now >= 30
        rising = adx_now > adx_prev
        if up:
            call_trig = l[-1] <= e_fast[-1] < cl[-1]
            call = (2 * call_trig + green + (lower_wick >= 0.4)
                    + (45 <= last_rsi <= 70) + strong + rising)
        elif down:
            put_trig = h[-1] >= e_fast[-1] > cl[-1]
            put = (2 * put_trig + red + (upper_wick >= 0.4)
                   + (30 <= last_rsi <= 55) + strong + rising)

    direction, score = None, max(call, put)
    if call > put and call_trig and call >= cfg.min_score:
        direction = "call"
    elif put > call and put_trig and put >= cfg.min_score:
        direction = "put"

    pos = (cl[-1] - bb_now[0]) / ((bb_now[2] - bb_now[0]) or 1e-12)  # 0 = bande basse, 1 = haute
    return {
        "direction": direction,
        "score": score,
        "rsi": last_rsi,
        "bb_pos": pos,
        "adx": adx_now,
        "regime": "tendance" if trending else "range",
        "trend": "up" if slope > 0 else "down",
    }


def describe(a: Optional[Dict]) -> str:
    if not a:
        return "pas assez de données"
    return (f"{a.get('regime', '?')} ADX={a.get('adx', 0):.0f} RSI={a['rsi']:.1f} "
            f"Bollinger={a['bb_pos']:.2f} tendance={'↑' if a['trend'] == 'up' else '↓'} "
            f"score={a['score']}")
