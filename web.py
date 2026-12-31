"""Interface graphique locale : http://127.0.0.1:8080

Le serveur tourne dans le même processus que le bot et n'écoute que sur
127.0.0.1 (inaccessible depuis Internet). Les actions (démarrer, arrêter…)
exigent un jeton aléatoire inclus dans la page, pour qu'aucun autre site
ouvert dans ton navigateur ne puisse piloter le bot.
"""
import logging
import os
import secrets
import time
from datetime import date as _date, datetime

from aiohttp import web

import cerveau
import fiches
import strategy

log = logging.getLogger("web")
TOKEN = secrets.token_urlsafe(24)
HERE = os.path.dirname(os.path.abspath(__file__))


class Dashboard:
    def __init__(self, engine, settings, host="127.0.0.1", port=8080):
        self.e = engine
        self.s = settings
        self.host, self.port = host, port
        self._bal = (0.0, None)  # (horodatage, solde)
        self.runner = None

    async def _balance(self):
        t, b = self._bal
        if time.time() - t > 5:
            try:
                b = await self.e.balance()
            except Exception:
                pass
            self._bal = (time.time(), b)
        return self._bal[1]

    # ---------- pages ----------
    async def index(self, req):
        with open(os.path.join(HERE, "dashboard.html"), encoding="utf-8") as f:
            html = f.read().replace("__TOKEN__", TOKEN)
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def state(self, req):
        e, s, r = self.e, self.s, self.e.risk
        r._roll_day()
        blocked = e.journal.blocked_assets()
        markets = []
        for a, p in sorted(e.markets.items(), key=lambda x: (-x[1], x[0])):
            an = e.analysis.get(a) or {}
            markets.append({
                "asset": a, "payout": p, "rsi": an.get("rsi"), "bb": an.get("bb_pos"),
                "trend": an.get("trend"), "regime": an.get("regime"), "adx": an.get("adx"),
                "htf": an.get("htf"), "filtered": an.get("blocked"), "score": an.get("score"),
                "signal": an.get("direction"), "blocked": a in blocked,
                "open": a in e.open_trades,
            })
        j, b = e.journal, e.bilan()
        today = _date.today().isoformat()
        day = req.query.get("date") or today
        try:
            day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
        except ValueError:
            day = today
        perf = [{"asset": k, "wins": w, "n": n, "pnl": round(p, 2)}
                for k, (w, n, p) in sorted(j.stats_by_on("actif", day).items(), key=lambda x: -x[1][1])]
        return web.json_response({
            "mode": "demo" if e.demo else "reel",
            "strategy": s.strategy,
            "strategies": [{"key": k, "label": lbl, "desc": desc}
                           for k, (lbl, desc, _) in strategy.STRATEGIES.items()],
            "running": e.running,
            "obs": {"on": s.observation, "active": e.observing, "n": b["n"], "w": b["w"], "min": s.obs_min,
                    "need": round(100 * b["exige"], 1)},
            "balance": await self._balance(),
            "last_info": e.last_info,
            "connected": e.stale_cycles < 3,
            "day": {"pnl": round(r.pnl, 2), "trades": r.trades, "wins": r.wins,
                    "losses": r.losses, "draws": r.draws,
                    "consec": r.consecutive_losses, "locked": r.locked_reason},
            "date": day, "today": today,
            "sel": j.day_stats(day),          # bilan de la date choisie, et d'elle seule
            "days": j.days(),                 # historique : une ligne par jour
            "limits": {"max_trades": s.max_trades_per_day, "max_loss": s.max_daily_loss,
                       "max_consec": s.max_consecutive_losses, "max_open": s.max_open_trades,
                       "stake": s.stake, "max_stake": s.max_stake, "min_payout": s.min_payout,
                       "min_score": s.min_score, "expiry": s.expiry, "smart": fiches.cerveau_actif(s), "rule": fiches.est_fiche(s.strategy),
                       "durations": f"{cerveau.label(s.durations[0])} à {cerveau.label(s.durations[-1])}", "timeframe": s.timeframe},
            "open": [{"asset": a, "stake": m} for a, m in e.open_trades.items()],
            "markets": markets,
            "trades": j.rows_on(day),
            "perf": perf,
            "virtual": {"rows": [{"label": r["label"],
                                  "cells": {str(h): list(v) for h, v in r["cells"].items()}}
                                 for r in e.shadow.table(7)],
                        "count": e.shadow.count(7), "pending": len(e.shadow.pending)},
            "server_time": time.time(),
        })

    # ---------- actions ----------
    def _auth(self, req):
        if req.headers.get("X-Token") != TOKEN:
            raise web.HTTPForbidden(text="jeton invalide")

    async def action(self, req):
        self._auth(req)
        name = req.match_info["name"]
        e, s = self.e, self.s
        if name == "go":
            refusal = e.risk.can_trade(s.stake, sum(e.open_trades.values()), len(e.open_trades))
            if refusal and "positions déjà ouvertes" not in refusal:
                return web.json_response({"ok": False, "msg": refusal})
            e.running = True
            await e.notify("▶️ Trading auto ACTIVÉ depuis l'interface graphique")
            return web.json_response({"ok": True, "msg": "Activé, mais en observation : aucun ordre"
                                      if e.observing else "Trading auto activé"})
        if name == "observation":
            try:
                on = (await req.json())["on"]
                assert isinstance(on, bool)
            except Exception:
                return web.json_response({"ok": False, "msg": "Demande invalide"})
            e.set_observation(on)
            msg = "Observation activée" if on else "Observation coupée, trading auto arrêté"
            await e.notify(f"👁 {msg} depuis l'interface graphique")
            return web.json_response({"ok": True, "msg": msg})
        if name == "stop":
            e.running = False
            await e.notify("⏹ Trading auto ARRÊTÉ depuis l'interface graphique")
            return web.json_response({"ok": True, "msg": "Trading auto arrêté"})
        if name == "reset":
            e.risk.reset_lock()
            return web.json_response({"ok": True, "msg": f"Verrou : {e.risk.locked_reason or 'levé'}"})
        if name == "stake":
            try:
                v = float((await req.json())["stake"])
                assert 0 < v <= s.max_stake
            except Exception:
                return web.json_response({"ok": False, "msg": f"Mise entre 0 et {s.max_stake}"})
            s.stake = v
            return web.json_response({"ok": True, "msg": f"Mise réglée à {v}"})
        if name == "strategy":
            try:
                key = (await req.json())["strategy"]
                label = strategy.STRATEGIES[key][0]
            except Exception:
                return web.json_response({"ok": False, "msg": "Stratégie inconnue"})
            saved = e.set_strategy(key)
            await e.notify(f"🧭 Stratégie changée depuis l'interface graphique : <b>{label}</b>")
            return web.json_response({"ok": True, "msg": f"Stratégie : {label}"
                                      + ("" if saved else " (non gardée au redémarrage)")})
        raise web.HTTPNotFound()

    async def start(self):
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/api/state", self.state)
        app.router.add_post("/api/{name}", self.action)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, self.host, self.port).start()
        log.info("Interface graphique : http://%s:%d", self.host, self.port)

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()
