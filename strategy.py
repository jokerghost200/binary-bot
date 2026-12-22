"""Stratégie par confluence : un trade n'est pris que si plusieurs
indicateurs indépendants sont d'accord. Chaque condition donne des points ;
on trade si le score atteint MIN_SCORE.

Pour un CALL (l'inverse pour un PUT) :
  +2  RSI sort de la survente (passe au-dessus de RSI_LOW)
  +2  la bougie précédente a clôturé SOUS la bande de Bollinger basse
      et la dernière clôture est revenue À L'INTÉRIEUR (rejet de l'excès)
  +1  la dernière bougie a une longue mèche basse (acheteurs présents)
  +1  la dernière bougie est verte (clôture > ouverture)
  +1  la tendance de fond (pente de l'EMA lente) va dans le même sens
Un signal exige au minimum le déclencheur RSI OU Bollinger.

C'est une base, PAS une stratégie gagnante garantie : le CSV des trades
sert à mesurer si elle dépasse le seuil de rentabilité (~52 % à 92 %).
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


def analyze(candles: List[Dict], cfg) -> Optional[Dict]:
    """Analyse des bougies (ancienne -> récente). Retourne un dict avec
    direction ('call'/'put'/None), score, et les valeurs des indicateurs."""
    need = max(cfg.ema_slow + 6, cfg.rsi_period + 3, 22)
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
    e = ema(cl, cfg.ema_slow)
    slope = e[-1] - e[-6]

    rng = (h[-1] - l[-1]) or 1e-12
    body_top, body_bot = max(o[-1], cl[-1]), min(o[-1], cl[-1])
    lower_wick = (body_bot - l[-1]) / rng
    upper_wick = (h[-1] - body_top) / rng
    green = cl[-1] > o[-1]
    red = cl[-1] < o[-1]

    call_trig_rsi = prev_rsi < cfg.rsi_low <= last_rsi
    put_trig_rsi = prev_rsi > cfg.rsi_high >= last_rsi
    call_trig_bb = cl[-2] < bb_prev[0] and cl[-1] > bb_now[0]
    put_trig_bb = cl[-2] > bb_prev[2] and cl[-1] < bb_now[2]

    call = 2 * call_trig_rsi + 2 * call_trig_bb + (lower_wick >= 0.4) + green + (slope > 0)
    put = 2 * put_trig_rsi + 2 * put_trig_bb + (upper_wick >= 0.4) + red + (slope < 0)

    direction, score = None, max(call, put)
    if call > put and (call_trig_rsi or call_trig_bb) and call >= cfg.min_score:
        direction = "call"
    elif put > call and (put_trig_rsi or put_trig_bb) and put >= cfg.min_score:
        direction = "put"

    pos = (cl[-1] - bb_now[0]) / ((bb_now[2] - bb_now[0]) or 1e-12)  # 0 = bande basse, 1 = haute
    return {
        "direction": direction,
        "score": score,
        "rsi": last_rsi,
        "bb_pos": pos,
        "trend": "up" if slope > 0 else "down",
    }


def describe(a: Optional[Dict]) -> str:
    if not a:
        return "pas assez de données"
    return (f"RSI={a['rsi']:.1f} Bollinger={a['bb_pos']:.2f} "
            f"tendance={'↑' if a['trend'] == 'up' else '↓'} score={a['score']}")
