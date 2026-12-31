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
import os
import time
from typing import Awaitable, Callable, Dict, Optional

from BinaryOptionsToolsV2.pocketoption import PocketOptionAsync

import cerveau
import fiches
import observation
import prix
import strategy
from journal import Journal, deal_info
from shadow import Shadow
from risk import RiskManager

log = logging.getLogger("engine")
Notify = Callable[..., Awaitable[Optional[int]]]  # (texte HTML, reply_to=id) -> id du message

WARMUP = 60        # bougies chargées au premier passage (EMA 50 de la tendance de fond)
REFRESH = 3        # bougies redemandées ensuite à chaque clôture
KEEP = 120         # bougies gardées en mémoire par marché
FETCH_TIMEOUT = 25
STALE_LIMIT = 2    # scans vides de suite avant de se reconnecter
FULL_CONNECT_EVERY = 900      # secondes entre deux reconnexions complètes
STRATEGY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "strategie.txt")
RESULT_RECOVERY = 300   # secondes passées à récupérer un résultat de trade en retard

SSID_WARN_EVERY = 1800  # secondes entre deux alertes quand l'ancien SSID marche encore
SSID_HELP = (
    "🚨 <b>Reconnexion à Pocket Option nécessaire</b>\n"
    "Le SSID n'a pas pu être récupéré et le bot n'arrive pas à se connecter.\n\n"
    "1. Vérifie ta connexion internet et ferme les onglets Pocket Option.\n"
    "2. Ferme la fenêtre du bot.\n"
    "3. Dans le dossier du bot, ouvre une invite de commandes et tape :\n"
    "<code>.venv\\Scripts\\python ssid_grabber.py --login</code>\n"
    "4. Connecte-toi dans la fenêtre qui s'ouvre (5 minutes max).\n"
    "5. Relance le bot, puis /go.")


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
        self._full_connect = 0.0        # dernière reconnexion complète
        self.dead_notified = False
        self._trade_lock = asyncio.Lock()
        self.clock_offset = 0.0                        # heure du serveur - heure du PC (secondes)
        self.tz = prix.TZ_DEFAULT                      # fuseau des heures du courtier (secondes)
        self.shadow.now = self.now
        self.price_gap: Dict[str, float] = {}          # actif -> dernier écart avec le courtier (%)
        self.last_decision = ""                        # dernière décision du cerveau
        self._observed: Dict[str, float] = {}          # actif -> fin du trade simulé en cours
        self._proven = False                           # la stratégie avait-elle l'accord au dernier scan ?
        self._load_strategy()
        self._ssid_warned = 0.0                        # dernière alerte « SSID non renouvelé »
        self.mg_level = 0                              # palier de martingale (0 = mise de base)
        self.cooldown: Dict[str, float] = {}           # actif -> fin de la pause après une perte
        self._sending = 0                             # ordres en cours d'envoi
        self._link = asyncio.Event()                  # déclenché quand la connexion est remplacée
        self._live_ids: set = set()                   # ordres en cours de suivi
        self._inflight: set = set()                   # marchés dont les bougies sont en cours de lecture

    # ---------- stratégie ----------
    def _load_strategy(self) -> None:
        """Reprend la stratégie choisie avant le redémarrage."""
        try:
            with open(STRATEGY_FILE, encoding="utf-8") as f:
                self.cfg.strategy = f.read().strip()
        except (OSError, UnicodeDecodeError):
            pass
        if self.cfg.strategy not in strategy.STRATEGIES:
            log.warning("Stratégie inconnue (%s), retour à %s", self.cfg.strategy, strategy.DEFAULT)
            self.cfg.strategy = strategy.DEFAULT
        self._apply_times()

    def _apply_times(self) -> None:
        """Durée des bougies et des trades de la stratégie choisie."""
        c = self.cfg
        if not hasattr(c, "base_times"):          # valeurs du .env, lues une seule fois
            c.base_times = {"timeframe": c.timeframe, "expiry": c.expiry}
        times = {**c.base_times, **strategy.TIMES.get(c.strategy, {})}
        if times["timeframe"] != c.timeframe:
            self.cache.clear()                    # bougies d'une autre durée : à recharger
        c.timeframe, c.expiry = times["timeframe"], times["expiry"]
        if c.expiry not in c.durations:           # durée non autorisée : la plus proche
            c.expiry = min(c.durations, key=lambda d: abs(d - c.expiry))

    def set_strategy(self, key: str) -> bool:
        """Change la stratégie des prochains signaux ; les trades ouverts ne sont pas touchés.
        Retourne False si le choix n'a pas pu être gardé pour le prochain démarrage."""
        if key not in strategy.STRATEGIES:
            raise ValueError(key)
        self.cfg.strategy = key
        self._apply_times()
        self.analysis.clear()
        log.info("Stratégie : %s", key)
        try:
            with open(STRATEGY_FILE, "w", encoding="utf-8") as f:
                f.write(key)
            return True
        except OSError as e:
            log.error("Choix de stratégie non sauvegardé : %s", e)
            return False

    # ---------- mode observation ----------
    def bilan(self, key: Optional[str] = None, expiry: Optional[int] = None) -> dict:
        """Résultats des signaux d'une stratégie, et droit de trader ou non (observation.py)."""
        c = self.cfg
        return observation.bilan(self.shadow.rows, key or c.strategy, expiry or c.expiry, c.min_payout, c.obs_min)

    @property
    def proven(self) -> bool:
        """La stratégie choisie a-t-elle fait ses preuves à une durée qu'elle peut utiliser ?"""
        c = self.cfg
        return any(self.bilan(expiry=d)["ok"] for d in (c.durations if fiches.cerveau_actif(c) else (c.expiry,)))

    @property
    def observing(self) -> bool:
        """Vrai quand les signaux sont suivis sans passer d'ordre."""
        return self.cfg.observation and not self.proven

    def set_observation(self, on: bool) -> None:
        """Couper l'observation arrête aussi le trading auto : il faut redemander /go pour trader."""
        if self.cfg.observation and not on:
            self.running = False
        self.cfg.observation = on
        log.info("Mode observation : %s", "activé" if on else "coupé, trading auto arrêté")

    def _observe(self, asset: str, an: dict) -> None:
        """Suit le signal comme un vrai trade, sans ordre. Un seul à la fois par marché, comme en vrai."""
        candle, now = an.get("candle_time"), self.now()
        if candle is None:
            return
        if now < self._observed.get(asset, 0):
            self.shadow.set_statut(asset, candle, "non pris")
            return
        entry = now + observation.DELAI_ORDRE
        self._observed[asset] = entry + self.cfg.expiry
        self.shadow.set_entry(asset, candle, entry - (candle + self.cfg.timeframe), "observé")
        asyncio.create_task(self._shadow_entry(asset, candle, entry))
        log.info("OBSERVÉ %s %s (aucun ordre)", an["direction"].upper(), asset)

    async def _check_proven(self) -> None:
        """Prévient quand la stratégie obtient ou perd le droit de trader."""
        if not self.cfg.observation:
            return
        ok, before = self.proven, self._proven
        self._proven = ok
        if ok == before:
            return
        name = html.escape(strategy.STRATEGIES[self.cfg.strategy][0])
        log.info("OBSERVATION %s : %s", self.cfg.strategy, "accord pour trader" if ok else "retour en observation")
        await self.notify(
            f"👁 <b>{name}</b> dépasse nettement le seuil sur ses signaux observés : elle peut trader"
            + (" (trading auto actif)." if self.running else " après /go.")
            + "\n<i>Ce n'est pas une garantie de gain. Détails : /observation</i>" if ok else
            f"👁 <b>{name}</b> n'a pas ou plus l'accord : le bot observe, sans passer d'ordre.")

    @property
    def in_trade(self) -> bool:
        return bool(self.open_trades)

    # ---------- heure du serveur ----------
    def now(self) -> float:
        """Heure du serveur Pocket Option : l'horloge du PC peut être fausse."""
        return time.time() + self.clock_offset

    async def _sync_clock(self) -> None:
        """Mesure le fuseau du courtier et l'erreur de l'horloge du PC sur ses prix en direct."""
        try:
            payouts = await self.client.payouts(timeout=15)
        except Exception:
            payouts = {}
        otc = sorted((a for a in payouts if a.endswith("_otc")), key=lambda a: (-payouts[a], a))
        got = await prix.detect_clock(self.client, (list(self.markets) + otc)[:5], time.time)
        if not got:
            log.warning("Heure du serveur introuvable, on garde les réglages précédents")
            return
        self.tz, off = got
        self.clock_offset = off if abs(off) >= 2 else 0.0
        log.info("Heure du serveur : fuseau UTC%+g h, horloge du PC décalée de %+.0f s", self.tz / 3600, off)

    async def _ticks(self, asset: str, seconds: int) -> list:
        """Prix à la seconde [(heure, prix), …] pour le suivi virtuel."""
        return [(k["time"], k["close"])
                for k in await prix.seconds(self.client, asset, seconds, self.now(), self.tz)]

    # ---------- cerveau ----------
    def prices_ok(self) -> bool:
        """Les prix lus collent-ils à ceux du courtier (d'après les derniers ordres) ?"""
        return bool(self.price_gap) and all(
            g <= self.cfg.max_price_gap for g in list(self.price_gap.values())[-5:])

    def _check_price(self, asset: str, read, deal) -> None:
        """Compare le prix lu par le bot au prix d'ouverture donné par le courtier."""
        try:
            opened = float(deal_info(deal)["prix_ouverture"])
            gap = abs(opened / float(read) - 1) * 100
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return
        self.price_gap.pop(asset, None)          # remis à la fin : le plus récent en dernier
        self.price_gap[asset] = gap
        if gap > self.cfg.max_price_gap:
            log.warning("PRIX %s : lu %s, courtier %s (écart %.2f%%)", asset, read, opened, gap)

    async def _find_lost_order(self, asset: str, direction: str, stake: float, sent: float) -> str:
        """Ordre sans réponse : Pocket Option l'a peut-être exécuté. Retourne son id, ou ""."""
        known = {r.get("trade_id") for r in self.journal.rows} | self._live_ids
        for _ in range(3):
            for call in (self.client.opened_deals, self.client.closed_deals):
                try:
                    deals = await asyncio.wait_for(call(), 10)
                except Exception:
                    continue
                for d in deals or []:
                    try:
                        gap = float(d.get("openTimestamp") or d["open_timestamp"]) - (sent + self.clock_offset)
                        same = (d["asset"] == asset and abs(float(d["amount"]) - stake) < 0.005
                                and int(d["command"]) == (0 if direction == "call" else 1))
                        tid = str(d["id"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    gap -= round(gap / 1800) * 1800       # fuseau du courtier
                    if same and tid not in known and -10 <= gap <= 75:
                        return tid
            await asyncio.sleep(3)
        return ""

    # ---------- connexion ----------
    async def connect(self) -> None:
        ssid_failed = False
        if self.cfg.auto_ssid:
            try:
                await self._obtain_ssid()
            except Exception as ex:
                log.error("Récupération auto du SSID impossible : %s", ex or type(ex).__name__)
                ssid_failed = True
                if not self.cfg.po_ssid:
                    await self.notify(SSID_HELP)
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
                    if ssid_failed and not self.dead_notified:
                        await self.notify(SSID_HELP)
                    raise
                wait = 15 * i
                log.warning("Pocket Option ne répond pas (essai %d/%d : %s). Nouvel essai dans %ds…",
                            i, attempts, str(ex)[:120], wait)
                if i == 2 and not self.dead_notified:
                    await self.notify(
                        "⏳ <b>Pocket Option ne répond pas</b>, je réessaie.\n"
                        "<i>Vérifie qu'aucun onglet Pocket Option n'est ouvert dans Chrome "
                        "(une seule connexion à la fois).</i>")
                await asyncio.sleep(wait)
        self.demo = self.client.is_demo()
        await self._sync_clock()
        if not self.demo and not self.cfg.allow_real:
            raise SystemExit(
                "SSID de compte RÉEL détecté mais ALLOW_REAL_MONEY=false. "
                "Utilise un SSID démo, ou active ALLOW_REAL_MONEY en connaissance de cause."
            )
        log.info("Connecté (%s)", "DÉMO" if self.demo else "RÉEL")
        if ssid_failed and time.time() - self._ssid_warned > SSID_WARN_EVERY:
            self._ssid_warned = time.time()
            await self.notify(
                "🔑 <b>SSID non renouvelé</b>\nLa récupération automatique a échoué, mais l'ancien SSID "
                "marche encore : le bot est connecté.\n<i>Rien d'urgent. Si le bot se déconnecte, "
                "je t'envoie les étapes pour te reconnecter.</i>")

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

    async def _quick_connect(self) -> bool:
        """Reconnexion rapide avec le SSID actuel, sans passer par le navigateur."""
        if not self.cfg.po_ssid:
            return False
        client = PocketOptionAsync(self.cfg.po_ssid)
        try:
            await asyncio.wait_for(client.wait_for_assets(timeout=30), 35)
            await asyncio.wait_for(client.balance(), 10)
            demo = client.is_demo()
            if not demo and not self.cfg.allow_real:
                raise RuntimeError("compte réel non autorisé")
        except Exception as e:
            log.warning("Reconnexion rapide impossible (%s)", str(e)[:120] or type(e).__name__)
            try:
                await asyncio.wait_for(client.shutdown(), 10)
            except Exception:
                pass
            return False
        self.client, self.demo = client, demo
        await self._sync_clock()
        return True

    async def _reconnect(self) -> bool:
        log.warning("Aucune donnée depuis %d bougies : reconnexion…", self.stale_cycles)
        try:
            await asyncio.wait_for(self.client.shutdown(), 10)
        except Exception:
            pass
        self._link.set()                 # les résultats attendus sur l'ancienne connexion repartent
        self._link = asyncio.Event()
        self._inflight.clear()
        self.cache.clear()
        if await self._quick_connect():
            log.info("Reconnexion réussie (même SSID)")
            return True
        # connexion complète (navigateur, nouveau SSID) : longue, donc pas à chaque essai
        if time.time() - self._full_connect < FULL_CONNECT_EVERY:
            return False
        self._full_connect = time.time()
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
        if fresh > 0:
            if self.dead_notified:
                await self.notify("✅ <b>Données de marché rétablies</b>, le scan reprend.")
            self.stale_cycles = 0
            self.dead_notified = False
            return
        self.stale_cycles += 1
        limit = max(STALE_LIMIT, 60 // self.cfg.timeframe)   # bougies courtes : au moins 1 min sans données
        if self.stale_cycles < limit or self._sending:
            return                       # jamais de coupure pendant l'envoi d'un ordre
        ok = await self._reconnect()
        self.stale_cycles = 0 if ok else limit - 1     # échec : nouvel essai au prochain scan vide
        if ok:
            await self.notify("🔄 <b>Connexion Pocket Option rétablie</b> automatiquement.")
        elif not self.dead_notified:
            self.dead_notified = True
            await self.notify(
                "🚫 <b>Pocket Option ne répond plus</b> et la reconnexion échoue.\n"
                "Je réessaie à chaque scan et je te préviens dès que ça revient.\n"
                "<i>Vérifie ta connexion internet. Si elle marche, le SSID a peut-être expiré : "
                "relance le bot pour te reconnecter.</i>"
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

    async def _until_cut(self, call):
        """Attend `call`, sauf si la connexion est remplacée entre-temps (ConnectionError)."""
        work, cut = asyncio.ensure_future(call), asyncio.ensure_future(self._link.wait())
        try:
            await asyncio.wait({work, cut}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                return work.result()
            raise ConnectionError("connexion remplacée")
        finally:
            work.cancel()
            cut.cancel()

    async def _wait_result(self, trade_id: str, asset: str, stake: float,
                           first_wait: Optional[int] = None):
        """Attend le résultat d'un trade. Si Pocket Option tarde (connexion lente),
        on ne lâche pas : on interroge l'historique des trades clôturés et on
        redemande le résultat pendant RESULT_RECOVERY secondes.
        Retourne (résultat, profit, prix et heures du courtier) ou None si vraiment introuvable."""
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
            return result, profit, deal_info(t)

        opened = time.time()
        try:
            res = await self._until_cut(self.client.check_win(
                trade_id, timeout_seconds=first_wait or self.cfg.expiry + 60))
            return (res.result or "draw"), (res.profit or 0.0), deal_info(res)
        except Exception as e:
            log.warning("Résultat %s en retard (%s), récupération en cours…", asset, type(e).__name__)
        # si la connexion a été remplacée en plein trade, on compte à partir de sa fin prévue
        end = max(time.time(), opened + (first_wait or self.cfg.expiry + 60) - 60) + RESULT_RECOVERY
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
                return (res.result or "draw"), (res.profit or 0.0), deal_info(res)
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
        await asyncio.sleep(tf - (self.now() % tf) + 1.5)  # 1,5 s après la clôture

    def _last_closed(self) -> int:
        tf = self.cfg.timeframe
        return int(self.now() // tf * tf - tf)

    async def _refresh_markets(self) -> None:
        """Sélectionne au plus MAX_MARKETS marchés à payout >= MIN_PAYOUT.
        Les marchés déjà suivis sont gardés (leur historique est chargé) ;
        les places libres vont aux autres, hors marchés écartés par l'apprentissage."""
        all_p = await self.client.payouts(timeout=15)
        blocked = self.journal.blocked_assets()
        eligible = {a: p for a, p in all_p.items() if p >= self.cfg.min_payout and a not in blocked
                    and self.cfg.allows(a)}
        keep = [a for a in self.markets if a in eligible]
        others = sorted((a for a in eligible if a not in keep), key=lambda a: (-eligible[a], a))
        chosen = (keep + others)[: self.cfg.max_markets]
        self.markets = {a: eligible[a] for a in chosen}
        for a in list(self.cache):
            if a not in self.markets:
                self.cache.pop(a, None)
                self.analysis.pop(a, None)

    async def _shadow_ticks(self, asset: str, candle_time: int) -> None:
        """Suivi virtuel en secondes : 95 s après le signal, on lit les ticks du marché."""
        await asyncio.sleep(95)
        ticks = None
        try:
            ticks = await asyncio.wait_for(self._ticks(asset, 150), 25)
        except Exception as e:
            log.debug("Suivi virtuel %s : ticks indisponibles (%s)", asset, type(e).__name__)
        self.shadow.apply_ticks(asset, candle_time, ticks)

    async def _shadow_entry(self, asset: str, candle_time: int, entry_time: float) -> None:
        """Suivi virtuel depuis l'entrée réelle : on lit les ticks 5 min après l'ordre."""
        await asyncio.sleep(max(0.0, entry_time + 310 - self.now()))
        ticks = None
        try:
            ticks = await asyncio.wait_for(
                self._ticks(asset, int(self.now() - entry_time) + 60), 40)
        except Exception as e:
            log.warning("Suivi virtuel %s : ticks d'entrée indisponibles (%s)", asset, type(e).__name__)
        self.shadow.apply_entry_ticks(asset, candle_time, entry_time, ticks)

    def _need(self) -> int:
        """Bougies nécessaires à la stratégie choisie."""
        return max(WARMUP, fiches.BESOIN.get(self.cfg.strategy, 0))

    def _merge(self, asset: str, candles) -> bool:
        if not candles:
            return False
        c = dict(self.cache.get(asset) or {})
        for k in candles:
            c[int(k["time"])] = k
        for t in sorted(c)[:-max(KEEP, self._need() + 20)]:
            del c[t]
        self.cache[asset] = c
        return True

    def _fetch(self, assets: list, count: int, on_ready) -> list:
        """Lance la lecture des bougies de plusieurs marchés en parallèle (prix.py,
        une tâche par marché). Chaque
        marché est fusionné au cache puis passé à `on_ready` DÈS qu'il arrive, sans
        attendre les autres. Une réponse tardive reste gardée pour le scan suivant."""
        tf = self.cfg.timeframe
        client = self.client
        tasks = []

        async def one(a: str) -> None:
            try:
                res = await asyncio.wait_for(
                    prix.candles(client, a, tf, count, self.now, self.tz), FETCH_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("%s : bougies indisponibles (%s)", a, type(e).__name__)
                return
            finally:
                self._inflight.discard(a)
            if tf != self.cfg.timeframe:      # stratégie changée pendant la lecture
                return
            if a in self.markets and client is self.client and self._merge(a, res):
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
        # bougies de 5 s : la lecture des prix prend déjà 2 à 4 s, la moitié d'une bougie serait trop court
        stale_after = candle_close + max(tf * self.cfg.max_signal_delay, min(4.0, tf * 0.85))
        deadline = candle_close + tf * 0.85              # au-delà on attend la bougie suivante
        try:
            await self._refresh_markets()
        except Exception as e:                    # connexion morte : compte comme un scan vide
            log.warning("Liste des marchés indisponible (%s)", str(e)[:120] or type(e).__name__)
            await self._watchdog(0)
            return
        if tf != self.cfg.timeframe:              # stratégie changée : scan suivant
            return
        blocked = self.journal.blocked_assets()
        expected = self._last_closed()
        hour_key = time.strftime("%H") + "h"
        bad_hour = self.journal.blocked_hours().get(hour_key)

        tf_ = self.cfg.timeframe
        warm = [a for a in self.markets if a in self.cache and len(self.cache[a]) >= self._need() - 3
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
            if not scan_open or tf != self.cfg.timeframe or max(self.cache[a]) < expected:
                return
            fresh += 1
            an = strategy.analyze(self._candles(a), self.cfg)
            if not an:
                return
            an["candle_time"] = expected
            self.analysis[a] = an
            observing = bool(an.get("raw_direction")) and self.observing
            # suivi virtuel : chaque signal est noté avec ce qu'il est devenu
            if an.get("raw_direction"):
                price = float(self.cache[a][expected]["close"]) if expected in self.cache[a] else None
                statut = ("filtré : " + an["blocked"] if an.get("blocked")
                          else "marché écarté" if a in blocked
                          else "position déjà ouverte" if a in self.open_trades
                          else "heure écartée" if bad_hour is not None
                          else "auto arrêté" if not self.running and not observing
                          else "trop tardif" if self.now() > stale_after
                          else "observé" if observing
                          else "non pris")
                if price is not None:
                    self.shadow.add(a, an, expected, price, statut, tf)
                    asyncio.create_task(self._shadow_ticks(a, expected))
            if an.get("blocked"):
                log.info("Signal %s filtré : %s", a, an["blocked"])
            if not an["direction"] or a in blocked or a in self.open_trades:
                return
            signals += 1
            if bad_hour is not None:
                log.info("Signal %s %s ignoré : %s écartée par l'apprentissage (%.0f%% de réussite)",
                         an["direction"].upper(), a, hour_key, bad_hour)
            elif observing and self.now() <= stale_after:
                self._observe(a, an)
            elif not self.running and not observing:
                log.info("Signal %s %s ignoré : trading auto arrêté (/go)", an["direction"].upper(), a)
            elif self.now() > stale_after:
                late += 1
                log.info("Signal %s %s trop tardif (%.0fs après la clôture), ignoré",
                         an["direction"].upper(), a, self.now() - candle_close)
            else:
                await self._try_trade(a, an)
                if a in self.open_trades:
                    self.shadow.set_statut(a, expected, "tradé")

        # marchés déjà chargés d'abord (requêtes courtes), puis chargement des autres
        tasks = self._fetch(warm, REFRESH, on_ready) + self._fetch(cold, self._need(), on_ready)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=max(1.0, deadline - self.now()))
            if pending:
                log.info("%d/%d marché(s) en retard, gardés pour le scan suivant",
                         len(pending), len(tasks))
        scan_open = False
        try:
            if tf == self.cfg.timeframe:
                self.shadow.resolve(self.cache, tf)
        except Exception:
            log.exception("Suivi virtuel : erreur")
        await self._check_proven()

        loaded = sum(1 for a in self.markets if a in self.cache)
        self.last_info = (
            f"{len(self.markets)} marchés {'forex ' if self.cfg.markets == 'forex' else ''}≥{self.cfg.min_payout}% | {fresh} à jour"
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
        stake, expiry, decision = self.next_stake(), c.expiry, None
        if fiches.cerveau_actif(c, an.get("strategie")):
            try:
                balance = await asyncio.wait_for(self.client.balance(), 5)
            except Exception:
                balance = None
            decision = cerveau.decide(c, an, asset, payout, self.shadow.rows, self.journal.rows,
                                      balance, self.risk.consecutive_losses, self.prices_ok(),
                                      ref=cerveau.reference(c))
            self.last_decision = f"{asset} · {decision['raison']}"
            log.info("CERVEAU %s", self.last_decision)
            if not decision["trade"]:
                self.shadow.set_statut(asset, an.get("candle_time"), "refusé par le cerveau")
                return True
            expiry = decision["expiry"]
            if not c.martingale:           # la martingale, si activée, garde la main sur la mise
                stake = decision["stake"]
                if stake > c.stake and self.risk.can_trade(
                        stake, sum(self.open_trades.values()), len(self.open_trades)):
                    stake = c.stake        # la grosse mise dépasserait une limite : mise de base
        if c.observation and not self.bilan(an.get("strategie"), expiry)["ok"]:
            self._observe(asset, an)       # accord à une autre durée que celle choisie, ou accord perdu
            return True
        if not self.demo and self.price_gap and not self.prices_ok():
            log.warning("Signal %s ignoré : prix différents du courtier, pas d'argent réel", asset)
            return True
        self.open_trades[asset] = stake   # réservé tout de suite
        asyncio.create_task(self.place(an["direction"], asset=asset, analysis=an,
                                       payout=payout, stake=stake, expiry=expiry,
                                       decision=decision,
                                       level=self.mg_level if c.martingale else 0))
        return True

    async def place(self, direction: str, asset: Optional[str] = None,
                    analysis: Optional[dict] = None, payout=None,
                    stake: Optional[float] = None, level: Optional[int] = None,
                    expiry: Optional[int] = None, decision: Optional[dict] = None) -> None:
        c = self.cfg
        asset = asset or c.asset
        an = analysis or {}
        stake = stake if stake is not None else self.next_stake()
        if level is None:
            level = self.mg_level if c.martingale else 0
        self.open_trades[asset] = stake
        trade_id = ""
        recorded = False
        expiry, timeframe = expiry or c.expiry, c.timeframe     # la stratégie peut changer pendant le trade
        candle = an.get("candle_time")     # None pour un trade manuel
        candle_price = ((self.cache.get(asset) or {}).get(candle) or {}).get("close", "")
        try:
            if payout is None:
                payout = await self.client.payout(asset)
            fn = self.client.buy if direction == "call" else self.client.sell
            order_time = time.time()
            self._sending += 1
            try:
                trade_id, deal = await fn(asset, stake, expiry)
            except Exception:
                trade_id, deal = await self._find_lost_order(asset, direction, stake, order_time), None
                if not trade_id:
                    raise
                log.warning("Ordre %s sans réponse mais bien exécuté : retrouvé (id=%s)", asset, trade_id)
            finally:
                self._sending -= 1
            self._live_ids.add(trade_id)
            if candle_price:
                self._check_price(asset, candle_price, deal)
            if candle is not None:
                entry_time = self.now()
                self.shadow.set_entry(asset, candle, entry_time - (candle + timeframe))
                asyncio.create_task(self._shadow_entry(asset, candle, entry_time))
            log.info("TRADE %s %s mise=%s durée=%ss payout=%s%% score=%s id=%s",
                     direction.upper(), asset, stake, expiry, payout, an.get("score"), trade_id)
            # on attend le résultat tout de suite : un trade de 5 s peut finir avant l'envoi Telegram
            waiting = asyncio.create_task(self._wait_result(trade_id, asset, stake, first_wait=expiry + 60))
            arrow = "🟢 <b>CALL ⬆️</b>" if direction == "call" else "🔴 <b>PUT ⬇️</b>"
            if an:
                if an.get("regime") == "tendance":
                    mode = "📈 suivi de tendance" if direction == "call" else "📉 suivi de tendance"
                elif an.get("regime") == "triple":
                    mode = "🎬 triple confirmation"
                elif fiches.est_fiche(an.get("regime")):
                    mode = html.escape(strategy.STRATEGIES[an["regime"]][0]) + " · sans cerveau"
                elif an.get("regime") in strategy.NIVEAUX:
                    mode = "🧱 " + strategy.NIVEAUX[an["regime"]]
                else:
                    mode = "↩️ retournement (range)"
                fond = {"up": "fond ↗", "down": "fond ↘", "flat": "fond →"}.get(an.get("htf"), "fond ?")
                why = (f"🎯 Score <b>{an['score']}/{an.get('score_max', 7)}</b> · {mode}\n"
                       f"ADX {an.get('adx', 0):.0f} · RSI {an['rsi']:.0f} · BB {an['bb_pos']:.2f} · {fond}")
                if decision:
                    why += f"\n🧠 {html.escape(decision['raison'])}"
            else:
                why = "✋ Trade manuel"
            msg_id = await self.notify(
                f"{arrow}  <b>{html.escape(asset)}</b>   {self.mode_label}\n"
                f"💵 Mise <b>{stake}</b>{f' 🎲 palier {level}' if level else ''}"
                f" · ⏱ {expiry}s · 💹 {payout}%\n"
                f"{why}\n"
                f"📍 Positions {len(self.open_trades)}/{c.max_open_trades}"
            )
            got = await waiting
            if got is None:
                # Résultat introuvable : noté à part, sans toucher aux stats ni à la martingale
                log.warning("RÉSULTAT %s introuvable (id=%s) : vérifie l'historique Pocket Option",
                            asset, trade_id)
                self.journal.record({
                    "mode": "demo" if self.demo else "reel", "actif": asset, "sens": direction,
                    "mise": stake, "payout": payout, "score": an.get("score", ""),
                    "resultat": "inconnu", "profit": "", "trade_id": trade_id,
                })
                recorded = True
                await self.notify(
                    f"❓ <b>Résultat introuvable</b> · {html.escape(asset)}\n"
                    "<i>Pocket Option n'a pas renvoyé le résultat (connexion lente). "
                    "Le trade n'est pas compté dans les stats ; vérifie-le dans l'historique "
                    "Pocket Option.</i>", reply_to=msg_id)
                return
            result, profit, info = got
            try:
                lasted = float(info["cloture_courtier"]) - float(info["ouverture_courtier"])
                if abs(lasted - expiry) > 2:
                    log.warning("DURÉE %s : demandée %s s, appliquée par le courtier %.0f s", asset, expiry, lasted)
            except (KeyError, TypeError, ValueError):
                pass
            if candle_price:
                self._check_price(asset, candle_price, {"openPrice": info.get("prix_ouverture")})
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
                "trade_id": trade_id, "strategie": an.get("strategie", ""),
                "prix_bougie": candle_price, "ordre_pc": f"{order_time:.1f}", "duree": expiry,
                "proba": f"{decision['p']:.3f}" if decision else "",
                "decision": decision["raison"] if decision else "", **info,
            })
            recorded = True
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
            err = f"{type(e).__name__}: {e}"[:300]
            log.error("Erreur pendant le trade %s %s mise=%s : %s", direction.upper(), asset, stake, err)
            if not recorded:
                self.journal.record({
                    "mode": "demo" if self.demo else "reel", "actif": asset, "sens": direction,
                    "mise": stake, "payout": payout, "score": an.get("score", ""),
                    "resultat": "echec", "profit": "", "trade_id": trade_id, "erreur": err,
                })
            if candle is not None and not trade_id:
                self.shadow.set_statut(asset, candle, "échec de l'ordre")
            await self.notify(f"⚠️ <b>Erreur trade {html.escape(asset)}</b> : {html.escape(str(e))}")
        finally:
            self._live_ids.discard(trade_id)
            self.open_trades.pop(asset, None)
