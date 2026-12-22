"""Gestion du risque : limites journalières, pertes consécutives, stats."""
from dataclasses import dataclass, field
from datetime import date
from typing import Optional


@dataclass
class RiskManager:
    cfg: object
    day: date = field(default_factory=date.today)
    pnl: float = 0.0
    trades: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    consecutive_losses: int = 0
    locked_reason: Optional[str] = None

    def _roll_day(self) -> None:
        if date.today() != self.day:
            self.day = date.today()
            self.pnl = 0.0
            self.trades = self.wins = self.losses = self.draws = 0
            self.consecutive_losses = 0
            self.locked_reason = None

    def can_trade(self, stake: float, open_stake: float = 0.0, open_count: int = 0) -> Optional[str]:
        """Retourne None si autorisé, sinon la raison du refus.
        open_stake / open_count : positions encore ouvertes (comptées comme
        des pertes potentielles pour ne jamais dépasser la perte max du jour)."""
        self._roll_day()
        c = self.cfg
        if self.locked_reason:
            return self.locked_reason
        if stake > c.max_stake:
            return f"mise {stake} > MAX_STAKE {c.max_stake}"
        if open_count >= c.max_open_trades:
            return f"{open_count} positions déjà ouvertes (max {c.max_open_trades})"
        if self.trades + open_count >= c.max_trades_per_day:
            return f"limite de {c.max_trades_per_day} trades/jour atteinte"
        if -self.pnl + open_stake + stake > c.max_daily_loss:
            return f"la perte journalière max ({c.max_daily_loss}) serait dépassée"
        if self.consecutive_losses >= c.max_consecutive_losses:
            return f"{self.consecutive_losses} pertes consécutives"
        return None

    def restore(self, rows) -> None:
        """Recharge les compteurs du jour depuis le journal (après un redémarrage du bot),
        pour que les limites journalières restent justes."""
        self._roll_day()
        today = self.day.isoformat()
        for r in rows:
            if r.get("date") != today or r.get("resultat") not in ("win", "loss", "draw"):
                continue
            try:
                profit = float(r.get("profit") or 0)
            except ValueError:
                profit = 0.0
            self.record(r["resultat"], profit)

    def record(self, result: str, profit: float) -> None:
        self._roll_day()
        self.trades += 1
        self.pnl += profit
        if result == "win":
            self.wins += 1
            self.consecutive_losses = 0
        elif result == "loss":
            self.losses += 1
            self.consecutive_losses += 1
        else:
            self.draws += 1
        if -self.pnl >= self.cfg.max_daily_loss:
            self.locked_reason = "perte journalière max atteinte (verrouillé jusqu'à demain)"
        elif self.consecutive_losses >= self.cfg.max_consecutive_losses:
            self.locked_reason = (
                f"{self.consecutive_losses} pertes consécutives — /reset pour reprendre"
            )

    def reset_lock(self) -> None:
        self.consecutive_losses = 0
        if self.locked_reason and "journalière" not in self.locked_reason:
            self.locked_reason = None

    def summary(self) -> str:
        self._roll_day()
        decided = self.wins + self.losses
        wr = f"{100 * self.wins / decided:.1f}%" if decided else "—"
        return (
            f"📅 {self.day.isoformat()}\n"
            f"Trades : {self.trades} (✅ {self.wins} / ❌ {self.losses} / ➖ {self.draws})\n"
            f"Taux de réussite : {wr}\n"
            f"P&L du jour : {self.pnl:+.2f}\n"
            f"Pertes consécutives : {self.consecutive_losses}\n"
            f"Verrou : {self.locked_reason or 'aucun'}"
        )
