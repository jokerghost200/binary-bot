"""Cerveau : choisit la DURÉE et la MISE de chaque trade d'après ce qui a vraiment marché.

DURÉE : chaque signal passé (tradé ou non) a été suivi à 1, 2, 3 et 5 min (signals.csv).
  Pour chaque durée, on estime la probabilité de gain, d'abord pour la stratégie et son
  régime, puis pour le marché précis. Les résultats récents comptent plus. Avec peu de
  données l'estimation reste proche de 50 % : 3 gains de suite ne prouvent rien.
MISE :
  • avantage non prouvé               -> mise de base ;
  • avantage prouvé (même l'estimation prudente dépasse le seuil de rentabilité ET les
    vrais trades le confirment)       -> mise augmentée (Kelly prudent), jamais > MAX_STAKE ;
  • gain estimé trop proche du seuil (moins de MIN_EDGE points) -> pas de trade ;
  • signal prouvé perdant à toutes les durées -> pas de trade ;
  • après 2 pertes de suite, ou si les prix lus ne collent pas à ceux du courtier
                                      -> retour à la mise de base.
Rien ici ne garantit un gain : si aucune durée n'a d'avantage, le cerveau le dit.
"""
from datetime import datetime
from math import sqrt
from typing import Dict, List, Optional

COLS = {60: "1", 120: "2", 180: "3", 300: "5"}   # durée (s) -> suffixe des colonnes r…/e…
PRIOR = 40          # force du « 50 % par défaut » (équivalent en trades)
PRIOR_ASSET = 30    # poids de l'estimation générale face à celle du marché
HALF_LIFE = 5.0     # un résultat perd la moitié de son poids en 5 jours
Z = 1.64            # marge de prudence (environ 95 %)
MIN_REAL = 30       # vrais trades nécessaires avant d'augmenter la mise
MIN_SKIP = 60       # résultats (pondérés) nécessaires avant de refuser un signal
MIN_SWITCH = 30     # signaux nécessaires avant de quitter la durée habituelle
SWITCH = 0.01       # gain de probabilité minimum pour quitter la durée habituelle


def breakeven(payout: float) -> float:
    return 1 / (1 + payout / 100)


def _weight(row: Dict, now: datetime) -> float:
    try:
        age = (now - datetime.strptime(row["date"], "%Y-%m-%d")).total_seconds() / 86400
    except (KeyError, ValueError):
        return 0.0
    return 0.5 ** (max(0.0, age) / HALF_LIFE)


def estimate(rows: List[Dict], strategie: str, regime: str, asset: str,
             now: Optional[datetime] = None) -> Dict[int, Dict]:
    """{durée: {p, low, high, n}} : probabilité de gain estimée, bornes et nombre de résultats."""
    now = now or datetime.now()
    tot = {d: [0.0, 0.0, 0.0, 0.0, 0] for d in COLS}   # gains, total, gains marché, total marché, nb
    for r in rows:
        if r.get("regime") != regime or r.get("statut", "").startswith("filtré"):
            continue
        # anciens signaux : colonne « strategie » vide, ils viennent de l'adaptative
        if (r.get("strategie") or "adaptative") != strategie and regime == "triple":
            continue
        w = _weight(r, now)
        for d, k in COLS.items():
            res = r.get("e" + k) if r.get("e" + k) in ("win", "loss") else r.get("r" + k)
            if res not in ("win", "loss"):
                continue
            t = tot[d]
            t[1] += w
            t[0] += w * (res == "win")
            t[4] += 1
            if r.get("actif") == asset:
                t[3] += w
                t[2] += w * (res == "win")
    out = {}
    for d, (g, n, ga, na, nb) in tot.items():
        general = (g - ga + PRIOR / 2) / (n - na + PRIOR)       # les autres marchés
        p = (ga + PRIOR_ASSET * general) / (na + PRIOR_ASSET)
        # incertitude : ce qu'on a réellement observé, plus le 50 % de départ
        sd = sqrt(p * (1 - p) / (n + PRIOR))
        out[d] = {"p": p, "low": p - Z * sd, "high": p + Z * sd, "n": nb, "poids": n}
    return out


def real_record(trades: List[Dict], strategie: str) -> tuple:
    """(gagnés, décidés) des vrais trades de cette stratégie. Ceux sans « duree » datent
    d'avant la correction des prix (décidés sur des prix vieux de 2 h) : ignorés."""
    res = [r["resultat"] for r in trades
           if r.get("duree") and r.get("strategie") == strategie and r.get("resultat") in ("win", "loss")]
    return res.count("win"), len(res)


def decide(cfg, an: Dict, asset: str, payout: float, signals: List[Dict], trades: List[Dict],
           balance: Optional[float], streak: int, prices_ok: bool,
           now: Optional[datetime] = None) -> Dict:
    """Retourne {expiry, stake, p, trade (bool), raison}."""
    be = breakeven(payout)
    key = an.get("strategie") or cfg.strategy
    est = estimate(signals, key, an.get("regime", ""), asset, now)
    usual = cfg.expiry if cfg.expiry in est else None
    best = max(est, key=lambda d: est[d]["p"])
    need = be + cfg.min_edge / 100
    if usual is not None and (est[best]["n"] < MIN_SWITCH or (
            est[usual]["p"] >= need and est[best]["p"] - est[usual]["p"] < SWITCH)):
        best = usual                       # trop peu de données ou différence trop faible
    e = est[best]
    out = {"expiry": best, "stake": cfg.stake, "p": e["p"], "trade": True}
    info = f"{best // 60} min : {100 * e['p']:.1f}% estimé sur {e['n']} signaux (seuil {100 * be:.1f}%)"

    if all(x["high"] < be and x["poids"] >= MIN_SKIP for x in est.values()):
        return {**out, "trade": False, "raison": f"signal perdant à toutes les durées, {info}"}

    if e["p"] < need:
        return {**out, "trade": False, "raison": f"{info} · marge trop faible (il faut {100 * need:.1f}%)"}

    w, n = real_record(trades, key)
    if e["low"] <= be:
        why = "avantage non prouvé, mise de base"
    elif n < MIN_REAL or w / n <= be:
        why = f"pas encore confirmé par les vrais trades ({w}/{n}), mise de base"
    elif not prices_ok:
        why = "prix différents du courtier, mise de base"
    elif streak >= 2:
        why = f"{streak} pertes de suite, mise de base"
    elif not balance:
        why = "solde inconnu, mise de base"
    else:
        b = payout / 100
        kelly = (e["low"] * (1 + b) - 1) / b
        stake = round(min(cfg.max_stake, max(cfg.stake, balance * kelly * cfg.kelly_fraction)), 2)
        out["stake"] = stake
        why = "avantage prouvé, mise adaptée"
    return {**out, "raison": f"{info} · {why}"}
