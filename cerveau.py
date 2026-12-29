"""Cerveau : choisit la DURÉE et la MISE de chaque trade d'après ce qui a vraiment marché.

DURÉE : chaque signal passé (tradé ou non) a été suivi de 5 s à 5 min (signals.csv) ; le
  cerveau choisit parmi DUREES (5, 15, 30, 60 et 90 s).
  Pour chaque durée, on estime la probabilité de gain, d'abord pour la stratégie et son
  régime, puis pour le marché précis. Les résultats récents comptent plus. Le point de
  départ est le test sur l'historique (bilan_historique.json, écrit par backtest.py) ;
  sans lui, 50 %. Une petite série de gains ne suffit donc pas à s'en éloigner.
OBSERVATION : moins de MIN_SIGNALS résultats (historique + suivi) -> aucun trade.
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
import hashlib
import json
import os
import re
from datetime import datetime
from math import sqrt
from typing import Dict, List, Optional

# durée (s) -> colonnes de signals.csv : depuis l'entrée réelle si tradé, sinon depuis le signal
COLS = {5: ("x5", "s5"), 15: ("x15", "s15"), 30: ("x30", "s30"), 60: ("e1", "r1"), 90: ("x90", "s90"),
        120: ("e2", "r2"), 180: ("e3", "r3"), 300: ("e5", "r5")}
PRIOR = 200         # force du « 50 % par défaut » (équivalent en trades)
PRIOR_ASSET = 200   # poids de l'estimation générale face à celle du marché
MAX_REF = 1000      # poids maximum de l'historique : le suivi en direct peut le contredire
HALF_LIFE = 5.0     # un résultat perd la moitié de son poids en 5 jours
Z = 1.64            # marge de prudence (environ 95 %)
MIN_REAL = 30       # vrais trades nécessaires avant d'augmenter la mise
MIN_SKIP = 60       # résultats (pondérés) nécessaires avant de refuser un signal
MIN_SWITCH = 30     # signaux nécessaires avant de quitter la durée habituelle
SWITCH = 0.01       # gain de probabilité minimum pour quitter la durée habituelle
HERE = os.path.dirname(os.path.abspath(__file__))
REF_FILE = os.path.join(HERE, "bilan_historique.json")
_ref = {"cle": None, "bilan": {}}


def signature(cfg) -> str:
    """Empreinte des règles et de leurs réglages : un bilan fait avec d'autres règles ne vaut rien."""
    with open(os.path.join(HERE, "strategy.py"), encoding="utf-8") as f:
        code = f.read()
    names = sorted(set(re.findall(r"cfg\.(\w+)", code)) - {"strategy"})
    values = [(n, str(getattr(cfg, n, None))) for n in names]
    return hashlib.sha256((code + repr(values)).encode()).hexdigest()[:16]


def reference(cfg) -> Dict[str, Dict[int, tuple]]:
    """{régime: {durée: (gagnés, nb)}} d'après le test sur l'historique ; {} s'il manque ou
    s'il a été fait avec d'autres règles. Relu seulement quand le fichier change."""
    try:
        key = (REF_FILE, os.stat(REF_FILE).st_mtime_ns, signature(cfg))
        if key != _ref["cle"]:
            with open(REF_FILE, encoding="utf-8") as f:
                d = json.load(f)
            out: Dict[str, Dict[int, tuple]] = {}
            if d["signature"] == key[2]:
                for s in d["strategies"].values():
                    for reg, cells in s["cas"].items():
                        for h, (w, n) in cells.items():
                            old = out.setdefault(reg, {}).get(int(h), (0, 0))
                            out[reg][int(h)] = max(old, (int(w), int(n)), key=lambda x: x[1])
            _ref.update(cle=key, bilan=out)
        return _ref["bilan"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def label(d: int) -> str:
    """5 s, 1 min, 1 min 30"""
    m, s = divmod(d, 60)
    return f"{s} s" if not m else f"{m} min" + (f" {s:02d}" if s else "")


def breakeven(payout: float) -> float:
    return 1 / (1 + payout / 100)


def _weight(row: Dict, now: datetime) -> float:
    try:
        age = (now - datetime.strptime(row["date"], "%Y-%m-%d")).total_seconds() / 86400
    except (KeyError, ValueError):
        return 0.0
    return 0.5 ** (max(0.0, age) / HALF_LIFE)


def estimate(rows: List[Dict], strategie: str, regime: str, asset: str,
             now: Optional[datetime] = None, ref: Optional[Dict] = None) -> Dict[int, Dict]:
    """{durée: {p, low, high, n, ref}} : probabilité de gain estimée, bornes, nombre de
    résultats suivis en direct et nombre de trades du test sur l'historique."""
    now = now or datetime.now()
    tot = {d: [0.0, 0.0, 0.0, 0.0, 0] for d in COLS}   # gains, total, gains marché, total marché, nb
    for r in rows:
        if r.get("regime") != regime or r.get("statut", "").startswith("filtré"):
            continue
        # anciens signaux : colonne « strategie » vide, ils viennent de l'adaptative
        if (r.get("strategie") or "adaptative") != strategie and regime == "triple":
            continue
        w = _weight(r, now)
        for d, (real, virtual) in COLS.items():
            res = r.get(real) if r.get(real) in ("win", "loss") else r.get(virtual)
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
        rw, rn = (ref or {}).get(regime, {}).get(d, (0, 0))
        k = min(1.0, MAX_REF / rn) if rn else 0.0
        base = n - na + PRIOR + k * rn                          # historique et autres marchés
        general = (g - ga + PRIOR / 2 + k * rw) / base
        p = (ga + PRIOR_ASSET * general) / (na + PRIOR_ASSET)
        # incertitude : nombre de résultats qui pèsent vraiment dans l'estimation
        sd = sqrt(p * (1 - p) / (na + min(PRIOR_ASSET, base)))
        out[d] = {"p": p, "low": p - Z * sd, "high": p + Z * sd, "n": nb, "ref": rn, "poids": n + rn}
    return out


def real_record(trades: List[Dict], strategie: str) -> tuple:
    """(gagnés, décidés) des vrais trades de cette stratégie. Ceux sans « duree » datent
    d'avant la correction des prix (décidés sur des prix vieux de 2 h) : ignorés."""
    res = [r["resultat"] for r in trades
           if r.get("duree") and r.get("strategie") == strategie and r.get("resultat") in ("win", "loss")]
    return res.count("win"), len(res)


def decide(cfg, an: Dict, asset: str, payout: float, signals: List[Dict], trades: List[Dict],
           balance: Optional[float], streak: int, prices_ok: bool,
           now: Optional[datetime] = None, ref: Optional[Dict] = None) -> Dict:
    """Retourne {expiry, stake, p, trade (bool), raison}."""
    be = breakeven(payout)
    key = an.get("strategie") or cfg.strategy
    est = estimate(signals, key, an.get("regime", ""), asset, now, ref)
    est = {d: x for d, x in est.items() if d in cfg.durations}
    usual = cfg.expiry if cfg.expiry in est else None
    # une durée encore trop peu mesurée n'est pas choisie : les autres gardent leur chance
    known = [d for d in est if est[d]["n"] + est[d]["ref"] >= cfg.min_signals]
    best = max(known or est, key=lambda d: est[d]["p"] if known else est[d]["n"] + est[d]["ref"])
    need = be + cfg.min_edge / 100
    if (usual in known or not known) and usual is not None and (est[best]["n"] + est[best]["ref"] < MIN_SWITCH or (
            est[usual]["p"] >= need and est[best]["p"] - est[usual]["p"] < SWITCH)):
        best = usual                       # trop peu de données ou différence trop faible
    e = est[best]
    out = {"expiry": best, "stake": cfg.stake, "p": e["p"], "trade": True}
    info = f"{label(best)} : {100 * e['p']:.1f}% estimé sur {e['n']} signaux"
    if e["ref"]:
        info += f" et {e['ref']} trades d'historique"
    info += f" (seuil {100 * be:.1f}%)"

    seen = e["n"] + e["ref"]
    if seen < cfg.min_signals:
        return {**out, "trade": False, "raison": f"{info} · observation, {seen}/{cfg.min_signals} signaux"}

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
