"""Stratégies des fiches du dossier « Strategies_options_binaires » (bureau).

Le CERVEAU NE S'EN OCCUPE PAS : la fiche décide seule du signal, la durée est la sienne et la
mise est la mise de base. Les limites de risque et les pauses du bot restent actives.

Chaque règle ci-dessous n'est écrite que pour le CALL. Pour le PUT, on retourne le graphique
(prix négatifs) et on applique la même règle : les deux sens sont donc exactement symétriques.
Si les deux sens sont vrais en même temps, pas de signal.

Les fiches laissent parfois des points ouverts. Les choix faits sont notés « Choix : ».
Le signal est toujours calculé à la clôture de la bougie, jamais avant.
AUCUNE de ces stratégies n'a de rentabilité prouvée.

Ce fichier s'ajoute au menu tout seul (voir en bas). Il est séparé de strategy.py exprès :
modifier strategy.py ferait oublier au cerveau ses tests sur l'historique.
"""
from collections import namedtuple
from typing import Dict, List, Optional

import strategy
from cerveau import label
from strategy import _levels, adx, bollinger, ema, price_step, rsi, zigzag

K = namedtuple("K", "o h l c")          # ouvertures, hauts, bas, clôtures


# ---------------------------------------------------------------- indicateurs
# Chaque liste finit à la dernière bougie : [-1] = maintenant, [-2] = bougie d'avant.
def sma(v: List[float], n: int) -> List[float]:
    return [sum(v[i - n:i]) / n for i in range(n, len(v) + 1)]


def atr(k: K, n: int) -> List[float]:
    """ATR de Wilder."""
    tr = [max(k.h[i] - k.l[i], abs(k.h[i] - k.c[i - 1]), abs(k.l[i] - k.c[i - 1])) for i in range(1, len(k.c))]
    out = [sum(tr[:n]) / n]
    for x in tr[n:]:
        out.append((out[-1] * (n - 1) + x) / n)
    return out


def smma(v: List[float], n: int) -> List[float]:
    """Moyenne lissée (celle de l'Alligator)."""
    out = [sum(v[:n]) / n]
    for x in v[n:]:
        out.append((out[-1] * (n - 1) + x) / n)
    return out


def stoch(k: K, n: int = 14, smooth: int = 3, d: int = 3):
    raw = []
    for i in range(n, len(k.c) + 1):
        lo, hi = min(k.l[i - n:i]), max(k.h[i - n:i])
        raw.append(100 * (k.c[i - 1] - lo) / (hi - lo) if hi > lo else 50.0)
    kk = sma(raw, smooth)
    return kk, sma(kk, d)


def cci(k: K, n: int = 20) -> List[float]:
    tp = [(a + b + c) / 3 for a, b, c in zip(k.h, k.l, k.c)]
    out = []
    for i in range(n, len(tp) + 1):
        w = tp[i - n:i]
        m = sum(w) / n
        dev = sum(abs(x - m) for x in w) / n
        out.append((tp[i - 1] - m) / (0.015 * dev) if dev else 0.0)
    return out


def vortex(k: K, n: int) -> List[float]:
    """VI+ moins VI- : positif quand VI+ est au-dessus."""
    d = [abs(k.h[i] - k.l[i - 1]) - abs(k.l[i] - k.h[i - 1]) for i in range(1, len(k.c))]
    return [sum(d[i - n:i]) for i in range(n, len(d) + 1)]


def aroon(k: K, n: int) -> List[float]:
    """Aroon Up moins Aroon Down (sur n+1 bougies, la plus récente en cas d'égalité)."""
    out = []
    for i in range(n, len(k.c)):
        hi, lo = k.h[i - n:i + 1], k.l[i - n:i + 1]
        up = max(j for j, x in enumerate(hi) if x == max(hi))
        down = max(j for j, x in enumerate(lo) if x == min(lo))
        out.append(100 * (up - down) / n)
    return out


def supertrend(k: K, n: int, mult: float) -> int:
    """1 = à l'achat, -1 = à la vente, sur la dernière bougie."""
    a, side, up, down = atr(k, n), 1, None, None
    for i in range(n, len(k.c)):
        mid, r = (k.h[i] + k.l[i]) / 2, mult * a[i - n]
        lo, hi = mid - r, mid + r
        if up is not None:
            lo = max(lo, up) if k.c[i - 1] > up else lo
            hi = min(hi, down) if k.c[i - 1] < down else hi
            side = 1 if side == -1 and k.c[i] > down else -1 if side == 1 and k.c[i] < up else side
        up, down = lo, hi
    return side


def psar_age(k: K, step: float = 0.02, top: float = 0.2) -> int:
    """Nombre de points du Parabolic SAR depuis son dernier changement de côté.
    Positif = points sous les bougies, négatif = points au-dessus."""
    up = k.c[1] >= k.c[0]
    sar, ep, af, age = (k.l[0], k.h[1], step, 1) if up else (k.h[0], k.l[1], step, 1)
    for i in range(2, len(k.c)):
        sar += af * (ep - sar)
        if up:
            sar = min(sar, k.l[i - 1], k.l[i - 2])
            if k.l[i] < sar:
                up, sar, ep, af, age = False, ep, k.l[i], step, 1
                continue
            if k.h[i] > ep:
                ep, af = k.h[i], min(top, af + step)
        else:
            sar = max(sar, k.h[i - 1], k.h[i - 2])
            if k.h[i] > sar:
                up, sar, ep, af, age = True, ep, k.h[i], step, 1
                continue
            if k.l[i] < ep:
                ep, af = k.l[i], min(top, af + step)
        age += 1
    return age if up else -age


def heikin(k: K) -> K:
    c = [(a + b + d + e) / 4 for a, b, d, e in zip(*k)]
    o = [(k.o[0] + k.c[0]) / 2]
    for i in range(1, len(c)):
        o.append((o[-1] + c[i - 1]) / 2)
    return K(o, [max(x) for x in zip(k.h, o, c)], [min(x) for x in zip(k.l, o, c)], c)


def bands(v: List[float], n: int, dev: float, back: int = 0):
    return bollinger(v[:len(v) - back] if back else v, n, dev)


def crossed(a: List[float], b: List[float], back: int = 0) -> bool:
    """a vient de passer au-dessus de b (il y a `back` bougies)."""
    i = -1 - back
    return a[i] > b[i] and a[i - 1] <= b[i - 1]


def zero(d: List[float]) -> bool:
    return d[-1] > 0 >= d[-2]


def green(k: K, i: int = -1) -> bool:
    return k.c[i] > k.o[i]


# ---------------------------------------------------------------- règles (CALL)
def f01(k, put):
    """RSI asymétrique dans la fiche : 23 pour le CALL, 73 pour le PUT (donc 27 en miroir)."""
    lo, _, hi = bands(k.c, 6, 2)
    lo1, _, hi1 = bands(k.c, 6, 2, 1)
    return k.c[-1] < k.o[-1] and k.l[-1] <= lo and rsi(k.c, 10)[-1] < (27 if put else 23) and lo < lo1 and hi > hi1


def f02(k, put):
    """Choix : Aroon 4, RSI 14 (30/70), Bollinger 20/2 ; retour de bande et RSI dans les 3 dernières bougies."""
    def ok(back):
        q = K(*[x[:len(x) - back] for x in k])
        r = rsi(q.c, 14)
        lows = [bands(q.c, 20, 2, j)[0] for j in range(4)]
        inside = q.c[-1] > lows[0] and any(q.c[-2 - j] < lows[j + 1] and q.c[-1 - j] >= lows[j] for j in range(3))
        return inside and aroon(q, 4)[-1] > 0 and r[-1] >= 30 and any(r[-2 - j] < 30 <= r[-1 - j] for j in range(3))
    return ok(0) and not ok(1)          # une seule fois par situation


def f03(k, put):
    return crossed(sma(k.c, 5), sma(k.c, 15))


def f04(k, put):
    """Croisement à la bougie d'avant, puis une bougie dans le même sens."""
    slow = ema(k.c, 20)
    macd = [a - b for a, b in zip(ema(k.c, 9)[-len(slow):], slow)]
    sig = ema(macd, 3)
    return crossed(macd, sig, 1) and macd[-1] > sig[-1] and green(k)


def f05(k, put):
    a, b = stoch(k)
    return crossed(a, b) and a[-1] < 20


def f06(k, put):
    """Choix : CCI 20, entrée après 3 bougies haussières suivant le passage au-dessus de +100."""
    v = cci(k)
    if not (v[-4] > 100 >= v[-5] and all(green(k, i) for i in (-3, -2, -1))):
        return False
    for x in reversed(v[:-4]):          # le CCI doit être parti de 0 ou moins
        if x <= 0:
            return True
        if x > 100:
            return False
    return False


def f07(k, put):
    return zero(vortex(k, 14))


def f08(k, put):
    """Choix : croisement datant de 20 bougies au plus, repli = la bougie touche la MA 20 et
    clôture au-dessus en vert, confirmation = RSI 14 au-dessus de 50."""
    a, b = sma(k.c, 20), sma(k.c, 50)
    return (a[-1] > b[-1] and any(a[-2 - j] <= b[-2 - j] for j in range(20))
            and k.l[-1] <= a[-1] < k.c[-1] and green(k) and rsi(k.c, 14)[-1] > 50)


def f09(k, put):
    """Choix : niveau = au moins 2 réactions ; rebond, ou cassure (10 bougies au plus) puis retest."""
    a = atr(k, 14)[-1]
    if not green(k):
        return False
    for z in _levels(k.h[:-11], k.l[:-11], a):
        if z["n"] < 2 or not (k.l[-1] <= z["haut"] + 0.1 * a and k.c[-1] > z["haut"]):
            continue
        before = k.c[-11:-1]
        bounce = min(before) > z["haut"]                        # venu d'au-dessus : rebond
        out = [i for i in range(1, len(before)) if before[i - 1] <= z["haut"] < before[i]]
        retest = bool(out) and min(before[out[-1]:]) >= z["bas"] and max(before[out[-1]:]) > z["haut"] + 0.5 * a
        if bounce or retest:
            return True
    return False


def f10(k, put):
    """Choix : la ligne « rouge » de la vidéo est prise comme +DI, la « jaune » comme -DI."""
    _, p, m = adx(k.h, k.l, k.c, 14)
    return crossed(p, m)


def _keltner_low(k, n, n_atr, mult):
    e, a = ema(k.c, n), atr(k, n_atr)
    m = min(len(e), len(a))
    return [x - mult * y for x, y in zip(e[-m:], a[-m:])]


def f11(k, put):
    """Choix : la bande a été touchée dans les 4 dernières bougies."""
    low = _keltner_low(k, 12, 6, 2)
    return zero(vortex(k, 4)) and any(k.l[-j] <= low[-j] for j in range(1, 5))


def f12(k, put):
    """Au premier contact seulement, pas à chaque bougie qui longe la bande."""
    low = _keltner_low(k, 30, 15, 2)
    return k.l[-1] <= low[-1] and k.l[-2] > low[-2]


def f13(k, put):
    """Donchian 20, ZigZag 12-5-3, RSI 14. Le ZigZag est calculé sans jamais regarder le futur."""
    if k.l[-1] > min(k.l[-20:]) or rsi(k.c, 14)[-1] > 30:
        return False
    step = price_step(k.h[-30:] + k.l[-30:] + k.c[-30:])
    return zigzag(k.h, k.l, 12, 5 * step, 3)[-1] == -1


def f14(k, put):
    """Choix : %K passé sous 20 dans les 10 dernières bougies ; prix à moins de 1,5 ATR de l'EMA 20."""
    q = heikin(k)
    slow, r, s = ema(q.c, 20), rsi(q.c, 14), stoch(q)[0]
    return (crossed(ema(q.c, 5), slow) and r[-1] > r[-2] and s[-1] > s[-2] and min(s[-10:]) < 20
            and abs(k.c[-1] - slow[-1]) <= 1.5 * atr(k, 14)[-1])


def f15(k, put):
    def mid(n):
        return max(k.h[-n:]) + min(k.l[-n:])
    return mid(9) > mid(26)


def f16(k, put):
    return k.c[-1] > max(k.h[-21:-1])


def f17(k, put):
    return ema(k.c, 8)[-1] > ema(k.c, 21)[-1] and adx(k.h, k.l, k.c, 14)[0][-1] > 25


def f18(k, put):
    return k.c[-1] > bands(k.c, 20, 2)[2]


def f19(k, put):
    return k.c[-1] > k.h[-2] + atr(k, 14)[-1]


def f21(k, put):
    """Première clôture sous les deux moyennes depuis que la SMA 8 est passée au-dessus."""
    a, b = sma(k.c, 8), sma(k.c, 21)
    if not (a[-1] > b[-1] and k.c[-1] < b[-1]):
        return False
    for i in range(2, len(b) + 1):
        if a[-i] <= b[-i]:
            return True
        if k.c[-i] < b[-i]:
            return False
    return False                         # croisement hors de vue : on ne sait pas si c'est la première


def f22(k, put):
    """Fractale de 5 bougies, confirmée 2 bougies après son centre, utilisée une seule fois."""
    n = len(k.c)
    for i in range(n - 4, 1, -1):        # confirmée avant la bougie actuelle
        if k.h[i] > max(k.h[i - 2:i] + k.h[i + 1:i + 3]):
            return k.c[-1] > k.h[i] >= max(k.c[i + 1:-1])
    return False


def f23(k, put):
    e, (_, p, m) = ema(k.c, 28), adx(k.h, k.l, k.c, 5)
    return p[-1] > m[-1] and green(k) and k.c[-1] > e[-1] and k.c[-2] <= e[-2]


def f24(k, put):
    s = sma(k.c, 100)
    med = [(a + b) / 2 for a, b in zip(k.h[-40:], k.l[-40:])]
    slow = sma(med, 34)
    ao = [a - b for a, b in zip(sma(med, 5)[-len(slow):], slow)]
    return (s[-1] > s[-11] and k.l[-1] <= s[-1] <= k.h[-1] and not k.l[-2] <= s[-2] <= k.h[-2]
            and ao[-1] > ao[-2])


def f25(k, put):
    return (k.c[-1] > sum(k.c[-200:]) / 200 and zero(aroon(k, 7))
            and supertrend(k, 10, 1) == 1 and supertrend(k, 11, 2) == 1)


def f26(k, put):
    """Choix : niveau = au moins 2 réactions, touché à 0,2 ATR près."""
    if k.c[-1] <= ema(k.c, 200)[-1]:
        return False
    body, last = k.c[-1] - k.o[-1], k.c[-2] - k.o[-2]
    top, bot = max(k.o[-1], k.c[-1]), min(k.o[-1], k.c[-1])
    engulf = last < 0 < body and k.c[-1] > k.o[-2] and k.o[-1] <= k.c[-2] + 0.1 * -last
    hammer = body != 0 and bot - k.l[-1] >= 2 * abs(body) and k.h[-1] - top <= abs(body)
    if not (engulf or hammer):
        return False
    a = atr(k, 14)[-1]
    low = min(k.l[-1], k.l[-2]) if engulf else k.l[-1]
    return any(z["n"] >= 2 and z["bas"] - 0.2 * a <= low <= z["haut"] + 0.2 * a and k.c[-1] > z["haut"]
               for z in _levels(k.h[-102:-2], k.l[-102:-2], a))


def f27(k, put):
    """Signal à la première des 3 premières bougies du SAR où le Williams %R est au-dessus de -50."""
    def wr(i):
        q = slice(len(k.c) - 16 - i, len(k.c) - i)
        hi, lo = max(k.h[q]), min(k.l[q])
        return -100 * (hi - k.c[-1 - i]) / (hi - lo) if hi > lo else -50.0
    age = psar_age(k)
    return 1 <= age <= 3 and wr(0) > -50 and all(wr(j) <= -50 for j in range(1, age))


def f28(k, put):
    """Alligator 12-7-4 : lèvres > dents > mâchoires, ordre absent à la bougie d'avant, 3 lignes qui montent.
    Choix : lignes standard de l'Alligator (moyenne lissée du prix médian), lues comme sur le graphique,
    donc avec leur décalage : la valeur affichée sous la bougie actuelle date de 7, 4 ou 2 bougies."""
    med = [(a + b) / 2 for a, b in zip(k.h, k.l)]
    jaw, teeth, lips = (smma(med, n)[-2 - shift:][:2] for n, shift in ((12, 7), (7, 4), (4, 2)))
    return (lips[1] > teeth[1] > jaw[1] and not lips[0] > teeth[0] > jaw[0]
            and all(x[1] > x[0] for x in (jaw, teeth, lips)))


# ---------------------------------------------------------------- liste
# clé : (nom, règle courte, fonction, bougies en s, durée de la fiche en s, historique nécessaire)
# Durée : 60 s quand la fiche n'en donne pas. Historique : assez pour que les moyennes se stabilisent.
_F = {
    "f01": ("Bollinger + RSI 30 s", "touche la bande, RSI extrême, bandes qui s'écartent", f01, 30, 60, 60),
    "f02": ("Bollinger + RSI + Aroon", "retour dans les bandes confirmé par RSI et Aroon", f02, 60, 180, 60),
    "f03": ("Croisement SMA 5/15", "la SMA 5 croise la SMA 15", f03, 60, 60, 60),
    "f04": ("MACD 9-20-3", "croisement du MACD puis bougie de confirmation", f04, 60, 60, 100),
    "f05": ("Stochastique 20/80", "croisement %K / %D en zone extrême", f05, 60, 60, 60),
    "f06": ("CCI ±100", "sortie de ±100 puis 3 bougies dans le sens", f06, 60, 60, 80),
    "f07": ("Vortex", "croisement VI+ / VI-", f07, 60, 60, 60),
    "f08": ("Tendance MA 20/50", "repli sur la MA 20 après croisement", f08, 60, 60, 90),
    "f09": ("Support / résistance", "rebond, ou cassure puis retest", f09, 60, 900, 120),
    "f10": ("Croisement ADX (DI)", "+DI croise -DI", f10, 60, 60, 100),
    "f11": ("Keltner + Vortex", "bande touchée puis croisement Vortex 4", f11, 30, 60, 60),
    "f12": ("Keltner 15 s", "retournement au contact de la bande", f12, 15, 60, 120),
    "f13": ("ZigZag + Donchian + RSI", "retournement sur le canal, RSI extrême", f13, 60, 60, 100),
    "f14": ("EMA 5/20 + RSI + Stoch 5 s", "croisement EMA en Heikin Ashi", f14, 5, 60, 100),
    "f15": ("Ichimoku Tenkan/Kijun", "suit la position des lignes, signal presque permanent", f15, 60, 60, 60),
    "f16": ("Cassure 20 bougies", "clôture au-delà des 20 dernières", f16, 60, 60, 60),
    "f17": ("EMA 8/21 + ADX", "suit les EMA si ADX > 25", f17, 60, 60, 100),
    "f18": ("Cassure de Bollinger", "suit la sortie de bande", f18, 60, 60, 60),
    "f19": ("Cassure ATR", "clôture à plus d'1 ATR de la bougie d'avant", f19, 60, 60, 80),
    "f21": ("Repli SMA 8/21", "première clôture contre la tendance", f21, 60, 60, 120),
    "f22": ("Cassure de fractale", "clôture au-delà de la dernière fractale", f22, 60, 180, 60),
    "f23": ("EMA 28 + DI (perdante)", "fiche notée PERDANTE par sa source", f23, 60, 60, 120),
    "f24": ("Awesome Osc. + SMA 100", "la SMA 100 traverse la bougie, signaux rares", f24, 60, 300, 120),
    "f25": ("Aroon + 2 Supertrend", "croisement Aroon, tendance SMA 200", f25, 60, 180, 220),
    "f26": ("Bougies + niveau + EMA 200", "avalement ou marteau sur un niveau, bougies 5 min", f26, 300, 600, 280),
    "f27": ("Williams %R + SAR", "3 premiers points du SAR, bougies 5 min", f27, 300, 600, 100),
    "f28": ("Alligator 12-7-4 5 s", "les 3 lignes se croisent puis vont dans le même sens", f28, 5, 5, 120),
}
CLES = tuple(_F)
BESOIN = {k: v[5] for k, v in _F.items()}


def est_fiche(key: str) -> bool:
    return key in _F


def cerveau_actif(cfg, key: Optional[str] = None) -> bool:
    """Le cerveau ne s'occupe jamais des stratégies des fiches, même s'il est allumé."""
    return bool(cfg.smart) and not est_fiche(key or cfg.strategy)


def duree(cfg, key: str) -> str:
    """Durée réellement jouée (limitée à DUREES), avec celle de la fiche si elle est différente."""
    wanted = _F[key][4]
    used = wanted if wanted in cfg.durations else min(cfg.durations, key=lambda d: abs(d - wanted))
    return label(used) + (f" (fiche : {label(wanted)})" if used != wanted else "")


def _analyze(key: str, rule, need: int):
    def fn(candles: List[Dict], cfg) -> Optional[Dict]:
        if len(candles) < need - 3:      # même tolérance que le chargement (engine.py)
            return None
        up = K(*[[float(c[x]) for c in candles] for x in ("open", "high", "low", "close")])
        down = K(*[[-v for v in x] for x in (up.o, up.l, up.h, up.c)])
        call, put = bool(rule(up, False)), bool(rule(down, True))
        direction = None if call == put else "call" if call else "put"
        bb = bollinger(up.c, 20, 2.0)
        e20 = ema(up.c[-60:], 20)
        return {
            "direction": direction, "raw_direction": direction, "score": int(direction is not None), "score_max": 1,
            "rsi": rsi(up.c, 14)[-1], "bb_pos": (up.c[-1] - bb[0]) / ((bb[2] - bb[0]) or 1e-12),
            "adx": adx(up.h, up.l, up.c, 14)[0][-1], "regime": key, "htf": None, "blocked": None,
            "trend": "up" if e20[-1] >= e20[-2] else "down",
        }
    return fn


for _k, (_nom, _desc, _rule, _tf, _exp, _need) in _F.items():
    strategy.STRATEGIES[_k] = (f"📄 {_k[1:]} {_nom}", _desc + " · sans cerveau", _analyze(_k, _rule, _need))
    strategy.TIMES[_k] = {"timeframe": _tf, "expiry": _exp}
