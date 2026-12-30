"""Lecture des prix À JOUR sur Pocket Option.

Pourquoi ce fichier : `candles_many()` et `ticks()` de BinaryOptionsToolsV2 0.2.18 demandent
l'historique à l'heure UTC, alors que Pocket Option l'attend dans son propre fuseau (UTC+2).
Ils renvoient donc des prix vieux de 2 heures, étiquetés comme s'ils étaient actuels.
Ici on demande l'historique à l'heure du courtier, puis on remet les heures en UTC.

Les bougies toutes faites arrivent avec 1 à 2 minutes de retard : les dernières sont donc
construites à partir des prix à la seconde.
"""
import asyncio
from typing import Dict, List, Optional, Tuple

TZ_DEFAULT = 7200                      # fuseau du courtier, si la détection échoue
TZ_CANDIDATES = (10800, 7200, 3600, 0)
MARGIN = 60                            # on demande un peu après « maintenant »
MAX_CLOCK = 600                        # erreur maximum mesurable de l'horloge du PC
PAGE = 140                             # Pocket Option renvoie 150 bougies au plus par demande
RECENT = 400                           # secondes de prix à la seconde au chargement


def _time(k: Dict) -> int:
    t = float(k.get("timestamp", k.get("time", 0)))
    return int(t / 1000 if t > 1e12 else t)


async def _history(client, asset: str, period: int, window: int, end: float, tz: int) -> List[Dict]:
    raw = await client.candles(asset, period, count=int(window), end_time=int(end) + tz)
    out = {}
    for k in raw or []:
        t = _time(k) - tz
        out[t] = {"time": t, **{x: float(k[x]) for x in ("open", "high", "low", "close")}}
    return [out[t] for t in sorted(out)]


async def detect_clock(client, assets: List[str], pc_now) -> Optional[Tuple[int, float]]:
    """(fuseau du courtier, décalage de l'horloge du PC) en secondes, ou None.
    Une demande placée dans le futur du courtier revient vide : le bon fuseau est donc
    le plus grand qui renvoie des prix."""
    for asset in assets:
        for tz in TZ_CANDIDATES:
            try:
                k = await asyncio.wait_for(_history(
                    client, asset, 1, 2 * MAX_CLOCK, pc_now() + MAX_CLOCK, tz), 10)
            except Exception:
                continue
            if k:
                clock = k[-1]["time"] - pc_now()
                if abs(clock) < MAX_CLOCK - 5:
                    return tz, clock
                break                  # marché fermé ou prix anciens : on en essaie un autre
    return None


async def seconds(client, asset: str, window: int, now: float, tz: int) -> List[Dict]:
    """Prix seconde par seconde des `window` dernières secondes (heures UTC)."""
    return await _history(client, asset, 1, window + MARGIN, now + MARGIN, tz)


def build(ticks: List[Dict], tf: int, now: float) -> List[Dict]:
    """Bougies clôturées construites avec les prix à la seconde. Une bougie dont le début
    ou la fin n'est pas couvert est laissée de côté."""
    if not ticks:
        return []
    first, last, out = ticks[0]["time"], ticks[-1]["time"], {}
    for k in ticks:
        b = k["time"] // tf * tf
        if b < first or b + tf > now or b + tf > last + 6:
            continue
        c = out.get(b)
        if c is None:
            out[b] = {**k, "time": b}
        else:
            c["high"], c["low"] = max(c["high"], k["high"]), min(c["low"], k["low"])
            c["close"] = k["close"]
    return [out[b] for b in sorted(out)]


async def candles(client, asset: str, tf: int, count: int, now, tz: int) -> List[Dict]:
    """Les `count` dernières bougies clôturées. `now` : fonction donnant l'heure du serveur."""
    short = count * tf <= RECENT
    jobs = [seconds(client, asset, (count + 1) * tf if short else max(RECENT, 4 * tf), now(), tz)]
    if not short:
        end, left = now() + MARGIN, (count + 2) * tf + MARGIN
        while left > 0:                    # une demande par page, avec 2 bougies en commun
            jobs.append(_history(client, asset, tf, min(left, PAGE * tf), end, tz))
            end, left = end - (PAGE - 2) * tf, left - (PAGE - 2) * tf
    got = await asyncio.gather(*jobs)
    t = now()
    out = {k["time"]: k for page in got[1:] for k in page if k["time"] + tf <= t}
    out.update({k["time"]: k for k in build(got[0], tf, t)})     # les plus fraîches ont priorité
    return [out[x] for x in sorted(out)][-count:]
