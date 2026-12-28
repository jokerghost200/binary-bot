"""Journal des trades (trades.csv) + statistiques et filtre adaptatif.

Le filtre "apprend" à partir des résultats passés : un marché qui a
au moins LEARN_MIN_TRADES trades et un taux de réussite sous
LEARN_MIN_WINRATE % est mis de côté (le bot ne le trade plus).
"""
import csv
import os
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List

FIELDS = [
    "date", "heure", "mode", "actif", "sens", "mise", "payout", "score",
    "rsi", "bollinger", "tendance", "regime", "adx", "fond", "resultat", "profit", "trade_id",
    "erreur",                        # rempli si resultat = "echec" (ordre refusé, coupure…)
    # diagnostic : prix et heures vus par le courtier, à comparer aux bougies du bot.
    # Heures en secondes Unix : « ordre_pc » = horloge du PC, les deux autres = courtier.
    "strategie",                     # stratégie choisie dans le menu au moment du signal
    "prix_bougie", "prix_ouverture", "prix_cloture", "ordre_pc", "ouverture_courtier", "cloture_courtier",
    "duree", "proba", "decision",    # choix du cerveau : durée (s), probabilité estimée, raison
]


def deal_info(deal) -> Dict:
    """Prix et heures d'un trade clôturé renvoyé par Pocket Option. Ne lève jamais
    d'erreur : une valeur absente reste vide et le trade est enregistré quand même."""
    if not isinstance(deal, dict):
        return {}
    out = {}
    for col, names in (
        ("prix_ouverture", ("openPrice", "open_price")),
        ("prix_cloture", ("closePrice", "close_price")),
        ("ouverture_courtier", ("openTimestamp", "open_timestamp")),
        ("cloture_courtier", ("closeTimestamp", "close_timestamp")),
    ):
        out[col] = next((deal[n] for n in names if deal.get(n) is not None), "")
    return out


class Journal:
    def __init__(self, cfg, path: str = "trades.csv"):
        self.cfg = cfg
        self.path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
        self.rows: List[Dict] = []
        if os.path.exists(self.path):
            with open(self.path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                self.rows = list(reader)
                old_header = reader.fieldnames or []
            if old_header != FIELDS:           # nouvelles colonnes : on réécrit l'en-tête
                with open(self.path, "w", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore", restval="")
                    w.writeheader()
                    w.writerows(self.rows)

    def record(self, row: Dict) -> None:
        now = datetime.now()
        row = {"date": now.strftime("%Y-%m-%d"), "heure": now.strftime("%H:%M:%S"), **row}
        new = not os.path.exists(self.path)
        with open(self.path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore", restval="")
            if new:
                w.writeheader()
            w.writerow(row)
        self.rows.append({k: str(v) for k, v in row.items()})

    # ---------- statistiques ----------
    def stats_by(self, key: str) -> Dict[str, tuple]:
        d = defaultdict(lambda: [0, 0, 0.0])
        for r in self.rows:
            k = r.get(key, "?")
            if key == "heure":
                k = k[:2] + "h"
            res = r.get("resultat")
            if res in ("win", "loss"):
                d[k][1] += 1
                d[k][0] += res == "win"
            try:
                d[k][2] += float(r.get("profit") or 0)
            except ValueError:
                pass
        return {k: (v[0], v[1], v[2]) for k, v in d.items()}

    # ---------- bilans par date ----------
    @staticmethod
    def _tally(rows) -> Dict[str, float]:
        out = {"pnl": 0.0, "trades": 0, "wins": 0, "losses": 0, "draws": 0, "unknown": 0}
        for r in rows:
            res = r.get("resultat")
            if res not in ("win", "loss", "draw"):
                out["unknown"] += 1
                continue
            out["trades"] += 1
            out["wins" if res == "win" else "losses" if res == "loss" else "draws"] += 1
            try:
                out["pnl"] += float(r.get("profit") or 0)
            except ValueError:
                pass
        out["pnl"] = round(out["pnl"], 2)
        return out

    def rows_on(self, day: str) -> List[Dict]:
        """Trades d'une date (AAAA-MM-JJ)."""
        return [r for r in self.rows if r.get("date") == day]

    def day_stats(self, day: str) -> Dict[str, float]:
        """Bilan d'une journée calendaire : rien d'un autre jour n'y est compté."""
        return self._tally(self.rows_on(day))

    def days(self) -> List[Dict]:
        """Bilan de chaque journée qui a des trades, la plus récente d'abord."""
        dates = sorted({r.get("date") for r in self.rows if r.get("date")}, reverse=True)
        return [{"date": d, **self.day_stats(d)} for d in dates]

    def stats_by_on(self, key: str, day: str) -> Dict[str, tuple]:
        """Comme stats_by, limité à une date."""
        saved, self.rows = self.rows, self.rows_on(day)
        try:
            return self.stats_by(key)
        finally:
            self.rows = saved

    def last_hours(self, hours: int = 24) -> Dict[str, float]:
        """Bilan glissant des `hours` dernières heures (ne repart pas à zéro à minuit)."""
        since = datetime.now() - timedelta(hours=hours)
        out = {"pnl": 0.0, "trades": 0, "wins": 0, "losses": 0, "draws": 0}
        for r in self.rows:
            try:
                t = datetime.strptime(f"{r['date']} {r['heure']}", "%Y-%m-%d %H:%M:%S")
            except (KeyError, ValueError):
                continue
            res = r.get("resultat")
            if t < since or res not in ("win", "loss", "draw"):
                continue
            out["trades"] += 1
            out["wins" if res == "win" else "losses" if res == "loss" else "draws"] += 1
            try:
                out["pnl"] += float(r.get("profit") or 0)
            except ValueError:
                pass
        out["pnl"] = round(out["pnl"], 2)
        return out

    def _recent(self, key: str) -> Dict[str, tuple]:
        """stats_by limité aux LEARN_DAYS derniers jours (fenêtre de l'apprentissage).
        Sans « duree » : trade d'avant la correction des prix, il n'apprend rien."""
        since = (datetime.now() - timedelta(days=self.cfg.learn_days)).strftime("%Y-%m-%d")
        saved, self.rows = self.rows, [r for r in self.rows if r.get("date", "") >= since
                                      and r.get("duree")]
        try:
            return self.stats_by(key)
        finally:
            self.rows = saved

    def blocked_hours(self) -> Dict[str, float]:
        """Heures écartées par l'apprentissage : "00h" -> taux de réussite %."""
        if not self.cfg.learn_hours:
            return {}
        out = {}
        for k, (w, n, _) in self._recent("heure").items():
            if n >= self.cfg.learn_hour_min_trades and 100 * w / n < self.cfg.learn_min_winrate:
                out[k] = 100 * w / n
        return out

    def blocked_assets(self) -> Dict[str, float]:
        """Marchés écartés par l'apprentissage : actif -> taux de réussite %."""
        out = {}
        for a, (w, n, _) in self._recent("actif").items():
            if n >= self.cfg.learn_min_trades and 100 * w / n < self.cfg.learn_min_winrate:
                out[a] = 100 * w / n
        return out

    def global_stats(self) -> str:
        w = sum(1 for r in self.rows if r.get("resultat") == "win")
        n = sum(1 for r in self.rows if r.get("resultat") in ("win", "loss"))
        p = sum(float(r.get("profit") or 0) for r in self.rows)
        wr = f"{100 * w / n:.1f}%" if n else "—"
        return f"Total historique : {len(self.rows)} trades, réussite {wr}, P&L {p:+.2f}"

    def report(self, key: str, top: int = 15) -> str:
        s = self.stats_by(key)
        if not s:
            return "Pas encore de trades enregistrés."
        lines = []
        for k, (w, n, p) in sorted(s.items(), key=lambda x: -x[1][1])[:top]:
            wr = f"{100 * w / n:5.1f}%" if n else "   — "
            lines.append(f"{k:<14} {n:>3} tr  {wr}  {p:+.2f}")
        return "\n".join(lines)
