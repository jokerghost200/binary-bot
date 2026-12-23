"""Moteur de trading multi-marchés / multi-positions.

À chaque clôture de bougie :
  1. liste les marchés dont le payout >= MIN_PAYOUT ;
  2. met à jour les bougies de chacun (cache local) ;
  3. analyse chaque marché (score de confluence, voir strategy.py) ;
  4. écarte les marchés que l'apprentissage a jugés perdants (journal.py) ;
  5. ouvre les meilleurs signaux, jusqu'à MAX_OPEN_TRADES positions
     simultanées, jamais deux sur le même marché.
"""
import asyncio
import html
import logging
import time
from typing import Awaitable, Callable, Dict, Optional

from BinaryOptionsToolsV2.pocketoption import PocketOptionAsync

import strategy
from journal import Journal
from shadow import Shadow
from risk import RiskManager

log = logging.getLogger("engine")
Notify = Callable[..., Awaitable[Optional[int]]]  # (texte HTML, reply_to=id) -> id du message

WARMUP = 60        # bougies chargées au premier passage (EMA 50 de la tendance de fond)
REFRESH = 3        # bougies redemandées ensuite à chaque clôture
KEEP = 120         # bougies gardées en mémoire par marché
FETCH_TIMEOUT = 25
RESULT_RECOVERY = 300   # secondes passées à récupérer un résultat de trade en retard


class TradingEngine:
    def __init__(self, cfg, notify: Notify):
        self.cfg = cfg
        self.notify = notify
        self.risk = RiskManager(cfg)
        self.journal = Journal(cfg)
        self.risk.restore(self.journal.rows)
        self.shadow = Shadow(cfg)                       # suivi virtuel de tous les signaux            # compteurs du jour conservés au redémarrage
        self.client: Optional[PocketOptionAsync] = None
        self.running = False                           # trading auto actif ?
        self.demo = True
        self.open_trades: Dict[str, float] = {}        # actif -> mise engagée
        self._task: Optional[asyncio.Task] = None
        self.markets: Dict[str, int] = {}              # actif -> payout %
        self.cache: Dict[str, Dict[int, dict]] = {}    # actif -> {time: bougie}
        self.analysis: Dict[str, dict] = {}            # actif -> dernière analyse
        self.last_info = "premier scan en attente…"
        self.stale_cycles = 0
        self.dead_notified = False
        self._trade_lock = asyncio.Lock()
        self.mg_level = 0                              # palier de martingale (0 = mise de base)
        self.cooldown: Dict[str, float] = {}           # actif -> fin de la pause après une perte
        self._inflight: set = set()                   # marchés dont les bougies sont en cours de lecture

    @property
    def in_trade(self) -> bool:
        return bool(self.open_trades)

    # ---------- connexion ----------
    async def connect(self) -> None:
        if self.cfg.auto_ssid:
            try:
                await self._obtain_ssid()
            except Exception as ex:
                log.error("Récupération auto du SSID impossible : %s", ex)
                if not self.cfg.po_ssid:
                    raise SystemExit(
                        "Impossible d'obtenir un SSID : connecte-toi dans la fenêtre du navigateur "
                        "au prochain lancement, ou mets PO_SSID à la main dans .env."
                    )
                log.warning("On continue avec le SSID déjà présent dans .env")
        if not self.cfg.po_ssid:
            raise SystemExit("PO_SSID manquant dans .env (ou active AUTO_SSID=true).")
        attempts = 5
        for i in range(1, attempts + 1):
            self.client = PocketOptionAsync(self.cfg.po_ssid)
            try:
                await self.client.wait_for_assets(timeout=60)
                await asyncio.wait_for(self.client.balance(), 20)  # échoue si la session est refusée
                break
            except Exception as ex:
                try:
                    await asyncio.wait_for(self.client.shutdown(), 10)
                except Exception:
                    pass
                if i == attempts:
                    raise
                wait = 15 * i
                log.warning("Pocket Option ne répond pas (essai %d/%d : %s). Nouvel essai dans %ds…",
                            i, attempts, str(ex)[:120], wait)
                if i == 2:
                    await self.notify(
                        "⏳ <b>Pocket Option ne répond pas</b>, je réessaie.\n"
                        "<i>Vérifie qu'aucun onglet Pocket Option n'est ouvert dans Chrome "
                        "(une seule connexion à la fois).</i>")
                await asyncio.sleep(wait)
        self.demo = self.client.is_demo()
        if not self.demo and not self.cfg.allow_real:
            raise SystemExit(
                "SSID de compte RÉEL détecté mais ALLOW_REAL_MONEY=false. "
                "Utilise un SSID démo, ou active ALLOW_REAL_MONEY en connaissance de cause."
            )
        log.info("Connecté (%s)", "DÉMO" if self.demo else "RÉEL")

    async def _obtain_ssid(self) -> None:
        """Récupère un SSID démo frais via le navigateur du bot. Sans fenêtre si la session
        Pocket Option est encore valide, sinon ouvre la fenêtre de connexion."""
        from ssid_grabber import BROWSER_NAME, grab, save_ssid
        try:
            ssid = await asyncio.wait_for(grab(headless=True), 90)
        except RuntimeError:  # pas (ou plus) connecté à Pocket Option
            log.warning("Connexion Pocket Option requise : ouverture de la fenêtre %s", BROWSER_NAME)
            await self.notify(
                f"🔑 <b>Connexion Pocket Option requise</b>\nUne fenêtre {BROWSER_NAME} vient de s'ouvrir "
                "sur le PC. Connecte-toi (5 minutes max), le bot reprend tout seul."
            )
            ssid = await grab(headless=False)
        changed = ssid != self.cfg.po_ssid
        save_ssid(ssid)
        self.cfg.po_ssid = ssid
        log.info("SSID démo récupéré automatiquement (%s)", "nouveau" if changed else "inchangé")

    async def _reconnect(self) -> bool:
        log.warning("Aucune donnée depuis %d bougies : reconnexion…", self.stale_cycles)
        try:
            await asyncio.wait_for(self.client.shutdown(), 10)
        except Exception:
            pass
        self.cache.clear()
        try:
            await asyncio.wait_for(self.connect(), 480)  # inclut une éventuelle connexion manuelle
            log.info("Reconnexion réussie")
            return True
        except SystemExit:
            raise
        except Exception as e:
            log.error("Reconnexion échouée : %s", e)
            return False

    async def _watchdog(self, fresh: int) -> None:
        if fresh > 0 or not self.markets:
            if self.dead_notified:
                await self.notify("✅ <b>Données de marché rétablies</b>, le scan reprend.")
            self.stale_cycles = 0
            self.dead_notified = False
            return
        self.stale_cycles += 1
        if self.stale_cycles % 3 != 0 or self.in_trade:
            return
        if await self._reconnect():
            await self.notify("🔄 <b>Connexion Pocket Option rétablie</b> automatiquement.")
        elif not self.dead_notified:
            self.dead_notified = True
            await self.notify(
                "🚫 <b>Pocket Option ne répond plus</b> et la reconnexion échoue.\n"
                "Le SSID a probablement expiré : récupère-en un nouveau (compte démo), "
                "mets-le dans .env puis relance le bot. Je réessaie toutes les 3 minutes."
            )

    async def close(self) -> None:
        self.running = False
        if self._task:
            self._task.cancel()
        if self.client:
            try:
                await self.client.shutdown()
            except Exception:
                pass

    def next_stake(self) -> float:
        """Mise du prochain trade : mise de base, ou mise martingale après des pertes."""
        c = self.cfg
        if not c.martingale or self.mg_level == 0:
            return c.stake
        return min(round(c.stake * c.martingale_factor ** self.mg_level, 2), c.max_stake)

    def _martingale_update(self, result: str, level: int) -> Optional[str]:
        """Fait avancer la martingale après le résultat d'un trade joué au palier `level`.
        Le palier suivant dépend du palier DE CE TRADE (pas d'un compteur global) :
        deux pertes simultanées au palier 0 mènent au palier 1, pas au palier 2."""
        c = self.cfg
        if not c.martingale or result not in ("win", "loss"):
            return None
        if result == "win":
            if level < self.mg_level:      # gain d'un trade plus ancien : la série continue
                return None
            msg = "🎲 Martingale : perte rattrapée, retour à la mise de base." if self.mg_level else None
            self.mg_level = 0
            return msg
        if level >= c.martingale_steps:
            self.mg_level = 0
            return (f"🎲 Martingale : {c.martingale_steps} paliers perdus, "
                    f"retour à la mise de base ({c.stake}).")
        if level + 1 <= self.mg_level:
            return None
        self.mg_level = level + 1
        return (f"🎲 Martingale palier {self.mg_level}/{c.martingale_steps} : "
                f"prochaine mise <b>{self.next_stake()}</b>")

    async def _wait_result(self, trade_id: str, asset: str, stake: float):
        """Attend le résultat d'un trade. Si Pocket Option tarde (connexion lente),
        on ne lâche pas : on interroge l'historique des trades clôturés et on
        redemande le résultat pendant RESULT_RECOVERY secondes.
        Retourne (résultat, profit) ou None si vraiment introuvable."""
        def parse(t):
            if not t:
                return None
            profit = t.get("profit")
            if profit is None:
                return None
            profit = float(profit)
            result = t.get("result") or ("win" if profit > 0 else "loss" if profit < 0 else "draw")
            if result == "loss" and profit == 0:
                profit = -stake
            return result, profit

        try:
            res = await self.client.check_win(trade_id, timeout_seconds=self.cfg.expiry + 60)
            return (res.result or "draw"), (res.profit or 0.0)
        except Exception as e:
            log.warning("Résultat %s en retard (%s), récupération en cours…", asset, type(e).__name__)
        end = time.time() + RESULT_RECOVERY
        while time.time() < end:
            client = self.client          # peut avoir changé après une reconnexion
            try:
                got = parse(await asyncio.wait_for(client.get_closed_deal(trade_id), 10))
                if got:
                    log.info("Résultat %s récupéré dans l'historique", asset)
                    return got
            except Exception:
                pass
            try:
                res = await client.check_win(trade_id, timeout_seconds=15)
                log.info("Résultat %s récupéré", asset)
                return (res.result or "draw"), (res.profit or 0.0)
            except Exception:
                pass
            await asyncio.sleep(5)
        return None

    @property
    def mode_label(self) -> str:
        return "🧪 DÉMO" if self.demo else "💰 RÉEL"

    async def balance(self) -> float:
        return await self.client.balance()

    # ---------- données ----------
    def start_loop(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="trading-loop")

    async def _sleep_to_next_candle(self) -> None:
        tf = self.cfg.timeframe
        await asyncio.sleep(tf - (time.time() % tf) + 1.5)  # 1,5 s après la clôture

    def _last_closed(self) -> int:
        tf = self.cfg.timeframe
        return int(time.time() // tf * tf - tf)

    async def _refresh_markets(self) -> None:
        """Sélectionne au plus MAX_MARKETS marchés à payout >= MIN_PAYOUT.
        Les marchés déjà suivis sont gardés (leur historique est chargé) ;
        les places libres vont aux autres, hors marchés écartés par l'apprentissage."""
        all_p = await self.client.payouts(timeout=15)
        blocked = self.journal.blocked_assets()
        eligible = {a: p for a, p in all_p.items() if p >= self.cfg.min_payout and a not in blocked}
        keep = [a for a in self.markets if a in eligible]
        others = sorted((a for a in eligible if a not in keep), key=lambda a: (-eligible[a], a))
        chosen = (keep + others)[: self.cfg.max_markets]
        self.markets = {a: eligible[a] for a in chosen}
        for a in list(self.cache):
            if a not in self.markets:
                self.cache.pop(a, None)
                self.analysis.pop(a, None)

    async def _shadow_ticks(self, asset: str, candle_time: int) -> None:
        """Suivi virtuel en secondes : 35 s après le signal, on lit les ticks du marché."""
        await asyncio.sleep(35)
        ticks = None
        try:
            ticks = await asyncio.wait_for(self.client.ticks(asset, 90), 25)
        except Exception as e:
            log.debug("Suivi virtuel %s : ticks indisponibles (%s)", asset, type(e).__name__)
        self.shadow.apply_ticks(asset, candle_time, ticks)

    def _merge(self, asset: str, candles) -> bool:
        if not candles:
            return False
        c = dict(self.cache.get(asset) or {})
        for k in candles:
            c[int(k["time"])] = k
        for t in sorted(c)[:-KEEP]:
            del c[t]
        self.cache[asset] = c
        return True

    def _fetch(self, assets: list, count: int, on_ready) -> list:
        """Lance la lecture des bougies de plusieurs marchés en parallèle (candles_many,
        une tâche par marché ; la bibliothèque limite elle-même le débit). Chaque
        marché est fusionné au cache puis passé à `on_ready` DÈS qu'il arrive, sans
        attendre les autres. Une réponse tardive reste gardée pour le scan suivant."""
        tf = self.cfg.timeframe
        client = self.client
        tasks = []

        async def one(a: str) -> None:
            try:
                res = await asyncio.wait_for(
                    client.candles_many([a], tf, count=count), FETCH_TIMEOUT * 4)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("%s : bougies indisponibles (%s)", a, type(e).__name__)
                return
            finally:
                self._inflight.discard(a)
            if a in self.markets and client is self.client and self._merge(a, res.get(a)):
                await on_ready(a)

        for a in assets:
            if a in self._inflight:
                continue
            self._inflight.add(a)
            tasks.append(asyncio.create_task(one(a)))
        return tasks

    def _candles(self, asset: str) -> list:
        c = self.cache.get(asset) or {}
        return [c[t] for t in sorted(c)]

    # ---------- boucle ----------
    async def _loop(self) -> None:
        while True:
            try:
                await self._sleep_to_next_candle()
                await self._scan()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("Erreur dans la boucle")
                await self.notify(f"⚠️ <b>Erreur</b> : {html.escape(str(e))}")
                await asyncio.sleep(10)

    async def _scan(self) -> None:
        """Un passage par bougie. Les marchés déjà chargés sont mis à jour
        d'abord (rapide) et analysés/tradés au fil de l'eau ; le temps restant
        sert à charger l'historique des nouveaux marchés, quelques-uns par bougie."""
        tf = self.cfg.timeframe
        t0 = time.time()
        candle_close = self._last_closed() + tf          # instant de clôture de la bougie
        stale_after = candle_close + tf * self.cfg.max_signal_delay
        deadline = candle_close + tf * 0.85              # au-delà on attend la bougie suivante
        await self._refresh_markets()
        blocked = self.journal.blocked_assets()
        expected = self._last_closed()
        hour_key = time.strftime("%H") + "h"
        bad_hour = self.journal.blocked_hours().get(hour_key)

        tf_ = self.cfg.timeframe
        warm = [a for a in self.markets if a in self.cache and len(self.cache[a]) >= WARMUP - 3
                and max(self.cache[a]) >= expected - (REFRESH - 1) * tf_]
        cold = [a for a in self.markets if a not in warm]
        for a in cold:
            if a not in self._inflight:
                self.cache.pop(a, None)      # trop peu d'historique ou trou -> rechargement complet
        tried = len(self.markets)
        fresh = signals = late = 0
        scan_open = True

        async def on_ready(a: str) -> None:
            """Analyse un marché dès que ses bougies arrivent, et trade s'il y a signal."""
            nonlocal fresh, signals, late
            if not scan_open or max(self.cache[a]) < expected:
                return
            fresh += 1
            an = strategy.analyze(self._candles(a), self.cfg)
            if not an:
                return
            self.analysis[a] = an
            # suivi virtuel : chaque signal est noté avec ce qu'il est devenu
            if an.get("raw_direction"):
                price = float(self.cache[a][expected]["close"]) if expected in self.cache[a] else None
                statut = ("filtré : " + an["blocked"] if an.get("blocked")
                          else "marché écarté" if a in blocked
                          else "position déjà ouverte" if a in self.open_trades
                          else "heure écartée" if bad_hour is not None
                          else "auto arrêté" if not self.running
                          else "trop tardif" if time.time() > stale_after
                          else "non pris")
                if price is not None:
                    self.shadow.add(a, an, expected, price, statut)
                    asyncio.create_task(self._shadow_ticks(a, expected))
            if an.get("blocked"):
                log.info("Signal %s filtré : %s", a, an["blocked"])
            if not an["direction"] or a in blocked or a in self.open_trades:
                return
            signals += 1
            if bad_hour is not None:
                log.info("Signal %s %s ignoré : %s écartée par l'apprentissage (%.0f%% de réussite)",
                         an["direction"].upper(), a, hour_key, bad_hour)
            elif not self.running:
                log.info("Signal %s %s ignoré : trading auto arrêté (/go)", an["direction"].upper(), a)
            elif time.time() > stale_after:
                late += 1
                log.info("Signal %s %s trop tardif (%.0fs après la clôture), ignoré",
                         an["direction"].upper(), a, time.time() - candle_close)
            else:
                await self._try_trade(a, an)
                if a in self.open_trades:
                    self.shadow.set_statut(a, expected, "tradé")

        # marchés déjà chargés d'abord (requêtes courtes), puis chargement des autres
        tasks = self._fetch(warm, REFRESH, on_ready) + self._fetch(cold, WARMUP, on_ready)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=max(1.0, deadline - time.time()))
            if pending:
                log.info("%d/%d marché(s) en retard, gardés pour le scan suivant",
                         len(pending), len(tasks))
        scan_open = False
        try:
            self.shadow.resolve(self.cache, tf)
        except Exception:
            log.exception("Suivi virtuel : erreur")

        loaded = sum(1 for a in self.markets if a in self.cache)
        self.last_info = (
            f"{len(self.markets)} marchés ≥{self.cfg.min_payout}% | {fresh} à jour"
            f" ({loaded} chargés) | scan {time.time() - t0:.0f}s | {signals} signal(s)"
            f"{f' dont {late} trop tardif(s)' if late else ''} | "
            f"{len(self.open_trades)} position(s) ouverte(s)"
        )
        log.info(self.last_info)
        await self._watchdog(fresh if tried else 1)

    async def _try_trade(self, asset: str, an: dict) -> bool:
        """Tente d'ouvrir une position (un seul à la fois, les marchés arrivant en parallèle)."""
        async with self._trade_lock:
            return await self._try_trade_locked(asset, an)

    async def _try_trade_locked(self, asset: str, an: dict) -> bool:
        if asset in self.open_trades:
            return True
        c = self.cfg
        if c.martingale and self.mg_level > 0 and self.open_trades:
            # palier de martingale : un seul trade à la fois, sinon la série devient incontrôlable
            log.info("Signal %s %s ignoré : martingale palier %d, on attend la position en cours",
                     an["direction"].upper(), asset, self.mg_level)
            return False
        until = self.cooldown.get(asset, 0)
        if time.time() < until:
            log.info("Signal %s %s ignoré : pause après une perte (encore %d min)",
                     an["direction"].upper(), asset, (until - time.time()) / 60 + 1)
            return True
        refusal = self.risk.can_trade(
            self.next_stake(), sum(self.open_trades.values()), len(self.open_trades)
        )
        if refusal:
            if "positions déjà ouvertes" in refusal:
                return False  # limite de positions : on attend, sans mettre en pause
            if self.running:
                self.running = False
                await self.notify(f"⛔ <b>Trading mis en pause</b>\n{html.escape(refusal)}")
            return False
        payout = await self.client.payout(asset)
        if payout is None or payout < c.min_payout:
            log.info("%s : payout %s%% < %s%%, signal ignoré", asset, payout, c.min_payout)
            return True
        stake = self.next_stake()
        self.open_trades[asset] = stake   # réservé tout de suite
        asyncio.create_task(self.place(an["direction"], asset=asset, analysis=an,
                                       payout=payout, stake=stake,
                                       level=self.mg_level if c.martingale else 0))
        return True

    async def place(self, direction: str, asset: Optional[str] = None,
                    analysis: Optional[dict] = None, payout=None,
                    stake: Optional[float] = None, level: Optional[int] = None) -> None:
        c = self.cfg
        asset = asset or c.asset
        an = analysis or {}
        stake = stake if stake is not None else self.next_stake()
        if level is None:
            level = self.mg_level if c.martingale else 0
        self.open_trades[asset] = stake
        trade_id = ""
        try:
            if payout is None:
                payout = await self.client.payout(asset)
            fn = self.client.buy if direction == "call" else self.client.sell
            trade_id, _ = await fn(asset, stake, c.expiry)
            log.info("TRADE %s %s mise=%s payout=%s%% score=%s id=%s",
                     direction.upper(), asset, stake, payout, an.get("score"), trade_id)
            arrow = "🟢 <b>CALL ⬆️</b>" if direction == "call" else "🔴 <b>PUT ⬇️</b>"
            if an:
                if an.get("regime") == "tendance":
                    mode = "📈 suivi de tendance" if direction == "call" else "📉 suivi de tendance"
                else:
                    mode = "↩️ retournement (range)"
                fond = {"up": "fond ↗", "down": "fond ↘", "flat": "fond →"}.get(an.get("htf"), "fond ?")
                why = (f"🎯 Score <b>{an['score']}/7</b> · {mode}\n"
                       f"ADX {an.get('adx', 0):.0f} · RSI {an['rsi']:.0f} · BB {an['bb_pos']:.2f} · {fond}")
            else:
                why = "✋ Trade manuel"
            msg_id = await self.notify(
                f"{arrow}  <b>{html.escape(asset)}</b>   {self.mode_label}\n"
                f"💵 Mise <b>{stake}</b>{f' 🎲 palier {level}' if level else ''}"
                f" · ⏱ {c.expiry}s · 💹 {payout}%\n"
                f"{why}\n"
                f"📍 Positions {len(self.open_trades)}/{c.max_open_trades}"
            )
            got = await self._wait_result(trade_id, asset, stake)
            if got is None:
                # Résultat introuvable : noté à part, sans toucher aux stats ni à la martingale
                log.warning("RÉSULTAT %s introuvable (id=%s) : vérifie l'historique Pocket Option",
                            asset, trade_id)
                self.journal.record({
                    "mode": "demo" if self.demo else "reel", "actif": asset, "sens": direction,
                    "mise": stake, "payout": payout, "score": an.get("score", ""),
                    "resultat": "inconnu", "profit": "", "trade_id": trade_id,
                })
                await self.notify(
                    f"❓ <b>Résultat introuvable</b> · {html.escape(asset)}\n"
                    "<i>Pocket Option n'a pas renvoyé le résultat (connexion lente). "
                    "Le trade n'est pas compté dans les stats ; vérifie-le dans l'historique "
                    "Pocket Option.</i>", reply_to=msg_id)
                return
            result, profit = got
            # Mise à jour de l'état AVANT toute attente (envoi Telegram…) : sinon un signal
            # arrivant pendant l'envoi utiliserait une mise de martingale périmée.
            self.risk.record(result, profit)
            if result == "loss" and c.cooldown_after_loss > 0:
                self.cooldown[asset] = time.time() + c.cooldown_after_loss * 60
            mg_msg = self._martingale_update(result, level)
            self.open_trades.pop(asset, None)
            self.journal.record({
                "mode": "demo" if self.demo else "reel", "actif": asset, "sens": direction,
                "mise": stake, "payout": payout, "score": an.get("score", ""),
                "rsi": f"{an['rsi']:.1f}" if an else "",
                "bollinger": f"{an['bb_pos']:.2f}" if an else "",
                "tendance": an.get("trend", ""), "regime": an.get("regime", ""),
                "fond": an.get("htf") or "",
                "adx": f"{an['adx']:.0f}" if an.get("adx") is not None else "",
                "resultat": result, "profit": f"{profit:.2f}",
                "trade_id": trade_id,
            })
            log.info("RÉSULTAT %s %s %+.2f | P&L jour %+.2f", asset, result, profit, self.risk.pnl)
            icon = {"win": "✅ GAGNÉ", "loss": "❌ PERDU"}.get(result, "➖ ÉGALITÉ")
            r = self.risk
            decided = r.wins + r.losses
            wr = f"{100 * r.wins / decided:.0f}%" if decided else "—"
            await self.notify(
                f"{icon}  <b>{profit:+.2f}</b>  ·  {html.escape(asset)}\n"
                f"📊 Jour : <b>{r.pnl:+.2f}</b> · {r.wins}✅ {r.losses}❌ · réussite {wr}",
                reply_to=msg_id,
            )
            if mg_msg:
                await self.notify(mg_msg)
            blocked = self.journal.blocked_assets()
            if asset in blocked:
                await self.notify(
                    f"🧠 <b>{html.escape(asset)}</b> écarté par l'apprentissage : {blocked[asset]:.0f}% de réussite "
                    f"(minimum {c.learn_min_winrate:.0f}%)."
                )
            if self.risk.locked_reason and self.running:
                self.running = False
                await self.notify(f"⛔ <b>Trading mis en pause</b>\n{html.escape(self.risk.locked_reason)}")
        except Exception as e:
            log.error("Erreur pendant le trade %s : %s", asset, e)
            await self.notify(f"⚠️ <b>Erreur trade {html.escape(asset)}</b> : {html.escape(str(e))}")
        finally:
            self.open_trades.pop(asset, None)
