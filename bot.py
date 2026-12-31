"""Bot Telegram : télécommande du moteur de trading. Lancer : python bot.py

Interface : un panneau de contrôle à boutons (/menu) qui se met à jour sur place,
des commandes dans le menu « / » de Telegram et des notifications de trade en cartes.
"""
import asyncio
import html
import logging
import logging.handlers
import os
import webbrowser
from datetime import date, datetime, timedelta
from typing import Optional

from telegram import (BotCommand, InlineKeyboardButton as Btn, InlineKeyboardMarkup,
                      ReplyParameters, Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          Defaults, filters)

import cerveau
import fiches
import strategy
from config import settings
from engine import TradingEngine
from web import Dashboard

# Log affiché dans la fenêtre ET enregistré dans bot.log (3 anciens fichiers de 2 Mo gardés)
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO,
    handlers=[
        logging.StreamHandler(),
        logging.handlers.RotatingFileHandler(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.log"),
            maxBytes=2_000_000, backupCount=3, encoding="utf-8"),
    ],
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

settings.validate()
ADMIN = filters.User(user_id=settings.admin_id)   # seul toi peux piloter le bot
SEP = "━━━━━━━━━━━━━━━━━━"
esc = html.escape

COMMANDS = [
    ("menu", "🎛 Panneau de contrôle"),
    ("go", "▶️ Démarrer le trading auto"),
    ("stop", "⏹ Arrêter le trading auto"),
    ("strategie", "🧭 Choisir la stratégie"),
    ("cerveau", "🧠 Mise et durée automatiques : /cerveau on|off"),
    ("status", "📟 État, solde, dernier scan"),
    ("stats", "📊 Statistiques du jour"),
    ("marches", "🌍 Marchés suivis et analyse"),
    ("positions", "📍 Positions ouvertes"),
    ("perf", "📈 Performance (historique CSV)"),
    ("jour", "📅 Gains/pertes d'une date : /jour 22/12"),
    ("historique", "🗓 Bilan jour par jour"),
    ("observation", "👁 Observer sans trader : /observation on|off"),
    ("virtuel", "🔬 Suivi virtuel : quelle durée gagne"),
    ("appris", "🧠 Marchés et heures écartés"),
    ("stake", "💵 Changer la mise : /stake 2"),
    ("martingale", "🎲 Martingale : /martingale on|off"),
    ("asset", "🎯 Actif des trades manuels"),
    ("call", "⬆️ Trade manuel CALL"),
    ("put", "⬇️ Trade manuel PUT"),
    ("reset", "🔓 Lever le verrou de pertes"),
    ("help", "❓ Aide"),
]


# ---------------------------------------------------------------- utilitaires
async def send(app: Application, text: str, reply_to: Optional[int] = None,
               markup=None, tries: int = 3) -> Optional[int]:
    """Envoie un message (HTML) à l'admin, avec nouvel essai si le réseau coupe."""
    for i in range(1, tries + 1):
        try:
            m = await app.bot.send_message(
                settings.admin_id, text, reply_markup=markup,
                reply_parameters=ReplyParameters(reply_to, allow_sending_without_reply=True)
                if reply_to else None,
            )
            return m.message_id
        except NetworkError as err:      # coupure / lenteur réseau : on réessaie
            if i == tries:
                log.warning("Message Telegram non envoyé après %d essais (%s)", tries, err)
                return None
            await asyncio.sleep(3 * i)
        except Exception:
            log.exception("Envoi Telegram impossible")
            return None


async def notify(app: Application, text: str, reply_to: Optional[int] = None) -> Optional[int]:
    return await send(app, text, reply_to)


def eng(ctx: ContextTypes.DEFAULT_TYPE) -> TradingEngine:
    return ctx.application.bot_data["engine"]


def bar(value: float, maximum: float, width: int = 10) -> str:
    n = 0 if maximum <= 0 else max(0, min(width, round(width * value / maximum)))
    return "▰" * n + "▱" * (width - n)


def short(asset: str) -> str:
    return asset.replace("_otc", "*")


def winrate(w: int, n: int) -> str:
    return f"{100 * w / n:.0f}%" if n else "—"


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[Btn(t, callback_data=d) for t, d in row] for row in rows])


def nav(refresh: str) -> list:
    return [("🔄 Actualiser", refresh), ("⬅️ Menu", "v:menu")]


def mg_line(e: TradingEngine) -> str:
    c = settings
    if not c.martingale:
        return "🎲 Martingale : désactivée"
    return (f"🎲 Martingale ×{c.martingale_factor:g} : palier <b>{e.mg_level}/{c.martingale_steps}</b>"
            f"  ·  prochaine mise <b>{e.next_stake()}</b>")


def obs_line(e: TradingEngine) -> str:
    if not settings.observation:
        return "👁 Observation : coupée, <b>les signaux sont tradés</b>"
    b = e.bilan()
    if e.proven:
        return "👁 Observation : <b>accord donné</b>, cette stratégie peut trader"
    return f"👁 <b>Observation : aucun ordre auto</b>  ·  {b['n']}/{settings.obs_min} signaux suivis"


# ---------------------------------------------------------------- vues
async def view_menu(e: TradingEngine):
    r, c = e.risk, settings
    r._roll_day()
    try:
        bal = f"{await e.balance():,.2f}".replace(",", " ")
    except Exception:
        bal = "?"
    h = e.journal.day_stats(date.today().isoformat())
    decided = h["wins"] + h["losses"]
    state = "🟢 <b>ACTIF</b>" if e.running else "⚪️ <b>ARRÊTÉ</b>"
    text = (
        f"🤖 <b>Bot Algo Trading</b>   {e.mode_label}\n{SEP}\n"
        f"Trading auto : {state}\n"
        f"{obs_line(e)}\n"
        f"💰 Solde : <b>{bal}</b>\n"
        f"📊 Aujourd'hui : <b>{h['pnl']:+.2f}</b>  ·  {h['trades']} trades  ·  {winrate(h['wins'], decided)}\n"
        f"📍 Positions : <b>{len(e.open_trades)}/{c.max_open_trades}</b>\n"
        f"🎯 Mise {c.stake}  ·  {'règle de la fiche' if fiches.est_fiche(c.strategy) else '3 confirmations' if c.strategy == 'triple' else 'support / résistance' if c.strategy == 'niveaux' else f'score ≥ {c.min_score}/7'}  ·  payout ≥ {c.min_payout}%\n"
        f"{mg_line(e)}\n"
        f"Stratégie : <b>{strategy.STRATEGIES[c.strategy][0]}</b>\n"
    )
    text += (f"⏱ Durée : <b>{fiches.duree(c, c.strategy)}</b>\n🧠 Cerveau : <b>non utilisé avec cette fiche</b>\n"
             if fiches.est_fiche(c.strategy) else f"🧠 Cerveau : <b>{'actif' if c.smart else 'arrêté'}</b>\n")
    if r.locked_reason:
        text += f"🔒 <b>Verrou :</b> {esc(r.locked_reason)}\n"
    text += f"{SEP}\n🛰 <i>{esc(e.last_info)}</i>\n🕒 <i>mis à jour {datetime.now():%H:%M:%S}</i>"
    toggle = ("⏹ Arrêter", "a:stop") if e.running else ("▶️ Démarrer", "a:go")
    rows = [
        [toggle, ("🔄 Actualiser", "v:menu")],
        [("🧭 Stratégie", "v:strategie"), ("🧠 Cerveau", "v:cerveau")],
        [("📊 Stats", "v:stats"), ("🌍 Marchés", "v:marches")],
        [("📍 Positions", "v:positions"), ("📈 Perf", "v:perf")],
        [("📅 Par date", "v:historique"), ("🧠 Appris", "v:appris")],
        [("👁 Observation", "v:observation"), ("🔬 Suivi virtuel", "v:virtuel")],
        [("❓ Aide", "v:help")],
    ]
    if r.locked_reason and "journalière" not in r.locked_reason:
        rows.insert(1, [("🔓 Lever le verrou", "a:reset")])
    return text, kb(*rows)


async def view_strategie(e: TradingEngine):
    text = f"🧭 <b>Choix de la stratégie</b>\n{SEP}\n"
    rows = []
    for key, (label, desc, _) in strategy.STRATEGIES.items():
        if fiches.est_fiche(key):
            continue
        on = key == settings.strategy
        res = [r["resultat"] for r in e.journal.rows if r.get("resultat") in ("win", "loss")
               and r.get("strategie") == key]
        t = {**settings.base_times, **strategy.TIMES.get(key, {})}
        text += (f"{'✅ ' if on else ''}<b>{label}</b>\n<i>{desc}</i>\n"
                 f"Bougies {t['timeframe']} s · trades {t['expiry']} s\n"
                 f"{len(res)} trades joués · réussite {winrate(res.count('win'), len(res))}\n\n")
        rows.append([(("✅ " if on else "") + label, "s:" + key)])
    text += ("<i>Le choix vaut pour les prochains signaux et reste après un redémarrage. "
             "Seuls les trades faits depuis l'ajout de ce menu sont comptés.</i>")
    on = "✅ " if fiches.est_fiche(settings.strategy) else ""
    return text, kb(*rows, [(f"{on}📄 Fiches du bureau ({len(fiches.CLES)}), sans cerveau", "v:fiches")],
                    [("⬅️ Menu", "v:menu")])


async def view_fiches(e: TradingEngine):
    text = (f"📄 <b>Fiches du bureau</b>\n{SEP}\n<i>Le cerveau ne s'en occupe pas : la fiche décide, "
            "mise de base. Aucune n'est prouvée gagnante.</i>\n\n")
    buttons = []
    for key in fiches.CLES:
        on = "✅ " if key == settings.strategy else ""
        name = strategy.STRATEGIES[key][0].removeprefix("📄 ")
        res = [r["resultat"] for r in e.journal.rows if r.get("resultat") in ("win", "loss")
               and r.get("strategie") == key]
        text += (f"{on}<b>{esc(name)}</b>\nbougies {cerveau.label(strategy.TIMES[key]['timeframe'])} · "
                 f"trade {fiches.duree(settings, key)}"
                 + (f" · {len(res)} trades, {winrate(res.count('win'), len(res))}" if res else "") + "\n")
        buttons.append((on + name, "s:" + key))
    return text, kb(*[buttons[i:i + 2] for i in range(0, len(buttons), 2)],
                    [("⬅️ Stratégies", "v:strategie"), ("🏠 Menu", "v:menu")])


async def view_stats(e: TradingEngine):
    r, c = e.risk, settings
    r._roll_day()
    decided = r.wins + r.losses
    loss_used = max(0.0, -r.pnl)
    text = (
        f"📊 <b>Aujourd'hui — {r.day:%d/%m/%Y}</b>\n{SEP}\n"
        f"Trades : <b>{r.trades}</b>   ✅ {r.wins}   ❌ {r.losses}   ➖ {r.draws}\n"
        f"Réussite : <b>{winrate(r.wins, decided)}</b>  <i>(rentable au-delà de ~52 %)</i>\n"
        f"P&amp;L du jour : <b>{r.pnl:+.2f}</b>\n\n"
        f"<b>Limites</b>\n"
        f"Trades  {bar(r.trades, c.max_trades_per_day)}  {r.trades}/{c.max_trades_per_day}\n"
        f"Perte  {bar(loss_used, c.max_daily_loss)}  {loss_used:.2f}/{c.max_daily_loss}\n"
        f"Série  {bar(r.consecutive_losses, c.max_consecutive_losses)}  "
        f"{r.consecutive_losses}/{c.max_consecutive_losses} pertes d'affilée\n\n"
        f"🔒 Verrou : {esc(r.locked_reason) if r.locked_reason else 'aucun'}"
    )
    return text, kb([("📅 Autres dates", "v:historique")], nav("v:stats"))


async def view_marches(e: TradingEngine):
    if not e.markets:
        return ("🌍 Aucun marché scanné pour l'instant.\n<i>Attends la prochaine bougie.</i>",
                kb(nav("v:marches")))
    blocked = e.journal.blocked_assets()
    lines = [f"{'Marché':<12}{'%':>3} {'RSI':>4} {'ADX':>4} R Sc"]
    for a, p in sorted(e.markets.items(), key=lambda x: (-x[1], x[0])):
        an = e.analysis.get(a)
        tag = " 🧠" if a in blocked else (" 📍" if a in e.open_trades else "")
        if an:
            sig = {"call": "⬆", "put": "⬇"}.get(an["direction"], " ")
            reg = {"tendance": "T", "triple": "3", "niveaux": "N", "rebond": "N",
                   "retrace": "N", "contact": "N", **dict.fromkeys(fiches.CLES, "F")}.get(an.get("regime"), "R")
            lines.append(f"{short(a)[:12]:<12}{p:>3} {an['rsi']:>4.0f} {an.get('adx', 0):>4.0f} "
                         f"{reg} {an['score']}{sig}{tag}")
        else:
            lines.append(f"{short(a)[:12]:<12}{p:>3}  … chargement{tag}")
    text = (
        f"🌍 <b>{len(e.markets)} marchés suivis</b> (payout ≥ {settings.min_payout}%)\n"
        f"<pre>{esc(chr(10).join(lines))}</pre>\n"
        f"<i>* = OTC · R = range (retournement) · T = tendance (suivi) · 3 = triple confirmation (score sur 3) · N = niveaux (score sur 5) · Sc = score/7 · "
        f"⬆⬇ signal · 📍 position · 🧠 écarté</i>"
    )
    return text, kb(nav("v:marches"))


async def view_positions(e: TradingEngine):
    if not e.open_trades:
        text = "📍 <b>Aucune position ouverte.</b>"
    else:
        rows = "\n".join(f"• <b>{esc(a)}</b> — mise {m}" for a, m in e.open_trades.items())
        text = f"📍 <b>Positions ouvertes ({len(e.open_trades)}/{settings.max_open_trades})</b>\n{SEP}\n{rows}"
    return text, kb(nav("v:positions"))


def _table(j, key: str, top: int) -> str:
    s = j.stats_by(key)
    if not s:
        return "—"
    out = [f"{'':<12}{'nb':>4} {'réus.':>5} {'P&L':>7}"]
    for k, (w, n, p) in sorted(s.items(), key=lambda x: -x[1][1])[:top]:
        out.append(f"{short(k or 'manuel')[:12]:<12}{n:>4} {winrate(w, n):>5} {p:>+7.2f}")
    return esc("\n".join(out))


async def view_perf(e: TradingEngine):
    j = e.journal
    if not j.rows:
        return "📈 <b>Pas encore de trades enregistrés.</b>", kb(nav("v:perf"))
    text = (
        f"📈 <b>Performance</b>\n<i>{esc(j.global_stats())}</i>\n\n"
        f"<b>Par marché</b>\n<pre>{_table(j, 'actif', 12)}</pre>\n"
        f"<b>Par régime</b>\n<pre>{_table(j, 'regime', 8)}</pre>\n"
        f"<b>Par tendance de fond</b>\n<pre>{_table(j, 'fond', 4)}</pre>\n"
        f"<b>Par score</b>\n<pre>{_table(j, 'score', 8)}</pre>\n"
        f"<b>Par heure</b>\n<pre>{_table(j, 'heure', 24)}</pre>"
    )
    return text, kb(nav("v:perf"))


async def view_appris(e: TradingEngine):
    c = settings
    b = e.journal.blocked_assets()
    hrs = e.journal.blocked_hours()
    text = f"🧠 <b>Apprentissage</b>\n{SEP}\n<b>Marchés écartés</b>\n"
    text += ("\n".join(f"• {esc(a)} — {w:.0f}% de réussite" for a, w in sorted(b.items()))
             if b else f"<i>aucun (il faut ≥ {c.learn_min_trades} trades et < "
                       f"{c.learn_min_winrate:.0f}% de réussite)</i>")
    text += "\n\n<b>Heures écartées</b>\n"
    if not c.learn_hours:
        text += "<i>apprentissage des heures désactivé (LEARN_HOURS=false)</i>"
    else:
        text += ("\n".join(f"• {h} — {w:.0f}% de réussite" for h, w in sorted(hrs.items()))
                 if hrs else f"<i>aucune (il faut ≥ {c.learn_hour_min_trades} trades dans "
                             f"l'heure et < {c.learn_min_winrate:.0f}% de réussite)</i>")
    return text, kb(nav("v:appris"))


async def view_cerveau(e: TradingEngine):
    c = settings
    if fiches.est_fiche(c.strategy):
        return (f"🧠 <b>Cerveau : non utilisé</b>\n{SEP}\n"
                f"Stratégie choisie : <b>{esc(strategy.STRATEGIES[c.strategy][0])}</b>\n"
                f"La fiche décide seule. Durée {fiches.duree(c, c.strategy)}, mise {c.stake:g}.\n\n"
                "<i>Il reprend tout seul si tu reviens à une autre stratégie.</i>",
                kb([("🧭 Stratégie", "v:strategie")], nav("v:cerveau")))
    be = cerveau.breakeven(c.min_payout)
    text = (f"🧠 <b>Cerveau : {'actif' if c.smart else 'arrêté'}</b>\n{SEP}\n"
            f"Il choisit la durée et la mise ({c.stake:g} à {c.max_stake:g}) de chaque trade auto.\n"
            f"Seuil de rentabilité : <b>{100 * be:.1f}%</b>  ·  il trade à partir de "
            f"<b>{100 * be + c.min_edge:.1f}%</b>\n\n")
    regimes = {"triple": ("triple",), "niveaux": ("rebond", "retrace", "contact"), "retournement": ("range",),
               "tendance": ("tendance",)}.get(c.strategy, ("range", "tendance"))
    ref = cerveau.reference(c)
    if not any(reg in ref for reg in regimes):
        text += (f"⚠️ <i>Pas de test sur l'historique pour ces règles : il observe {c.min_signals} signaux "
                 "de chaque type avant de trader (ou lance tester_strategies.bat).</i>\n\n")
    for reg in regimes:
        lines = [f"{'durée':<9}{'gain':>5}{'prudent':>9}{'suivi':>7}{'histo':>7}"]
        for d, x in cerveau.estimate(e.shadow.rows, c.strategy, reg, "", ref=ref).items():
            if d not in c.durations:
                continue
            lines.append(f"{cerveau.label(d):<9}{100 * x['p']:>4.0f}%{100 * x['low']:>8.0f}%{x['n']:>7}{x['ref']:>7}")
        text += f"<b>{reg}</b>\n<pre>{esc(chr(10).join(lines))}</pre>\n"
    w, n = cerveau.real_record(e.journal.rows, c.strategy)
    prix = ("pas encore vérifiés" if not e.price_gap else "✅ conformes au courtier" if e.prices_ok()
            else "⚠️ différents du courtier")
    text += (f"Vrais trades : <b>{w}/{n}</b> gagnés <i>(≥ {cerveau.MIN_REAL} pour augmenter la mise)</i>\n"
             f"Prix lus : {prix}\n")
    if e.last_decision:
        text += f"\nDernière décision : <i>{esc(e.last_decision)}</i>\n"
    text += "\n<i>La mise n'augmente que si « prudent » dépasse le seuil.</i>"
    toggle = ("⏹ Arrêter le cerveau", "a:smart") if c.smart else ("▶️ Activer le cerveau", "a:smart")
    return text, kb([toggle], nav("v:cerveau"))


async def view_help(e: TradingEngine):
    cmds = "\n".join(f"/{n} — {esc(d.split(' ', 1)[1])}" for n, d in COMMANDS)
    text = (
        f"❓ <b>Aide</b>\n{SEP}\n"
        "Le plus simple : utilise les <b>boutons</b> du panneau /menu.\n\n"
        f"{cmds}\n\n"
        f"🖥 Interface graphique sur le PC : http://127.0.0.1:{os.getenv('WEB_PORT', '8080')}"
    )
    return text, kb([("⬅️ Menu", "v:menu")])


def parse_day(txt: str) -> Optional[str]:
    """'22/12', '22/12/2026', '2026-12-22', 'hier', 'aujourd'hui' -> 'AAAA-MM-JJ'."""
    t = (txt or "").strip().lower()
    today = date.today()
    if t in ("", "aujourd'hui", "aujourdhui", "auj"):
        return today.isoformat()
    if t == "hier":
        return (today - timedelta(days=1)).isoformat()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            pass
    try:
        d = datetime.strptime(t, "%d/%m").date().replace(year=today.year)
        return (d.replace(year=today.year - 1) if d > today else d).isoformat()
    except ValueError:
        return None


def fr(day: str) -> str:
    return datetime.strptime(day, "%Y-%m-%d").strftime("%d/%m/%Y")


async def view_day(e: TradingEngine, day: str):
    """Gains et pertes d'UNE date, et d'elle seule."""
    j = e.journal
    st = j.day_stats(day)
    rows = j.rows_on(day)
    d = datetime.strptime(day, "%Y-%m-%d").date()
    title = "aujourd'hui" if d == date.today() else "hier" if d == date.today() - timedelta(days=1) else ""
    text = f"📅 <b>{fr(day)}</b>{f' ({title})' if title else ''}\n{SEP}\n"
    if not rows:
        text += "<i>Aucun trade ce jour-là.</i>"
    else:
        unk = f"   ❓ {st['unknown']}" if st["unknown"] else ""
        text += (f"P&amp;L : <b>{st['pnl']:+.2f}</b>\n"
                 f"Trades : <b>{st['trades']}</b>   ✅ {st['wins']}   ❌ {st['losses']}   ➖ {st['draws']}"
                 f"{unk}\n"
                 f"Réussite : <b>{winrate(st['wins'], st['wins'] + st['losses'])}</b>\n")
        lines = []
        for r in rows[-25:]:
            res = {"win": "✅", "loss": "❌", "draw": "➖"}.get(r.get("resultat"), "❓")
            sens = "⬆" if r.get("sens") == "call" else "⬇"
            try:
                p = f"{float(r.get('profit')):+.2f}"
            except (TypeError, ValueError):
                p = "  —"
            lines.append(f"{r.get('heure', '')[:5]} {short(r.get('actif', ''))[:11]:<11}{sens} {res} {p:>6}")
        more = f"\n<i>(les 25 derniers sur {len(rows)})</i>" if len(rows) > 25 else ""
        text += f"<pre>{esc(chr(10).join(lines))}</pre>{more}"
    prev_d = (d - timedelta(days=1)).isoformat()
    next_d = (d + timedelta(days=1)).isoformat()
    row = [("◀ " + fr(prev_d)[:5], "d:" + prev_d)]
    if d < date.today():
        row.append((fr(next_d)[:5] + " ▶", "d:" + next_d))
    return text, kb(row, [("🗓 Historique", "v:historique"), ("⬅️ Menu", "v:menu")])


async def view_historique(e: TradingEngine):
    days = e.journal.days()[:14]
    if not days:
        return "🗓 <b>Aucun trade enregistré.</b>", kb([("⬅️ Menu", "v:menu")])
    lines = [f"{'Date':<6}{'nb':>4} {'réus.':>5} {'P&L':>7}"]
    for d in days:
        lines.append(f"{fr(d['date'])[:5]:<6}{d['trades']:>4} {winrate(d['wins'], d['wins'] + d['losses']):>5} "
                     f"{d['pnl']:>+7.2f}")
    text = (f"🗓 <b>Bilan jour par jour</b>\n<pre>{esc(chr(10).join(lines))}</pre>\n"
            "<i>Touche une date pour voir ses trades, ou tape /jour 22/12</i>")
    btns = [(fr(d["date"])[:5], "d:" + d["date"]) for d in days]
    rows = [btns[i:i + 4] for i in range(0, len(btns), 4)]
    return text, kb(*rows, [("⬅️ Menu", "v:menu")])


async def view_virtuel(e: TradingEngine):
    sh = e.shadow
    rows = sh.table(7)
    be = 100 / (1 + settings.min_payout / 100)
    text = (f"🔬 <b>Suivi virtuel — 7 derniers jours</b>\n{SEP}\n"
            f"{sh.count(7)} signaux enregistrés · {len(sh.pending)} en cours de suivi\n")
    if not rows:
        text += "\n<i>Les premiers résultats arrivent environ 6 minutes après le premier signal.</i>"
    else:
        names = {"Range (retournement)": "Range", "Tendance (suivi)": "Tendance", "Triple confirmation": "Triple",
                 "Niveaux : rebond": "Rebond", "Niveaux : retracement": "Retrace", "Niveaux : contact": "Contact",
                 "Signaux filtrés": "Filtrés",
                 "Tradés, depuis la clôture": "Clôture", "Tradés, depuis l'entrée réelle": "Entrée"}
        lines = []
        for cols in (("5s", "15s", "30s", "90s"), ("1min", "2min", "3min", "5min")):
            lines.append(f"{'':<9}" + "".join(f"{c:>6}" for c in cols))
            for r in rows:
                cells = "".join(f"{(f'{100 * r['cells'][c][0] / n:.0f}%' if (n := r['cells'][c][1]) else '—'):>6}" for c in cols)
                lines.append(f"{names.get(r['label'], r['label'])[:9]:<9}{cells}")
                lines.append(f"{'  (nb)':<9}" + "".join(f"{r['cells'][c][1]:>6}" for c in cols))
            lines.append("")
        text += (f"\n<pre>{esc(chr(10).join(lines))}</pre>\n"
                 f"<i>Rentable au-dessus de {be:.1f} %. Fiable à partir d'environ 100 signaux "
                 f"par case. « Filtrés » montre si les filtres écartent bien de mauvais signaux. "
                 f"« Clôture » et « Entrée » comparent les mêmes trades, mesurés depuis la clôture de la "
                 f"bougie ou depuis l'entrée réelle : l'écart est le coût du retard.</i>")
    return text, kb(nav("v:virtuel"))


async def view_observation(e: TradingEngine):
    c = settings
    b = e.bilan()
    text = (f"👁 <b>Mode observation : {'actif' if c.observation else 'coupé'}</b>\n{SEP}\n"
            f"Stratégie : <b>{esc(strategy.STRATEGIES[c.strategy][0])}</b>\n")
    if not c.observation:
        text += "⚠️ Les signaux sont tradés après /go, même si la stratégie n'a rien prouvé.\n"
    elif e.proven:
        text += "✅ Elle a fait ses preuves : elle peut trader après /go.\n"
    else:
        text += "Le bot suit ses signaux avec les vrais prix, <b>sans passer d'ordre</b>.\n"
    lines = [f"{'durée':<9}{'suivis':>7}{'gagnés':>8}{'exigé':>7}"]
    for d in c.durations:
        x = e.bilan(expiry=d)
        lines.append(f"{cerveau.label(d):<9}{x['n']:>7}{(f'{100 * x['w'] / x['n']:.1f}%' if x['n'] else '—'):>8}"
                     f"{100 * x['exige']:>6.1f}%{' ✓' if x['ok'] else ''}{' ◀' if d == c.expiry else ''}")
    text += (f"\n<pre>{esc(chr(10).join(lines))}</pre>\n"
             f"<i>◀ durée de la stratégie. Pour trader, il faut au moins {c.obs_min} signaux et la réussite "
             f"exigée, au-dessus de {100 * b['seuil']:.1f}% dans chaque moitié. Plus il y a de signaux, "
             "moins l'exigence est haute. Résultat connu environ 6 min après chaque signal.\n"
             "Les trades manuels /call et /put restent possibles. L'observation se réactive à chaque "
             "démarrage du bot.</i>")
    toggle = ("⚠️ Couper et arrêter le trading", "a:obs") if c.observation else ("👁 Activer l'observation", "a:obs")
    return text, kb([toggle], nav("v:observation"))


VIEWS = {
    "menu": view_menu, "stats": view_stats, "marches": view_marches,
    "positions": view_positions, "perf": view_perf, "appris": view_appris, "help": view_help,
    "historique": view_historique, "virtuel": view_virtuel, "strategie": view_strategie, "fiches": view_fiches,
    "cerveau": view_cerveau, "observation": view_observation,
}


async def send_view(update: Update, ctx, name: str) -> None:
    text, markup = await VIEWS[name](eng(ctx))
    await update.message.reply_text(text, reply_markup=markup, disable_web_page_preview=True)


# ---------------------------------------------------------------- actions
def do_go(e: TradingEngine) -> Optional[str]:
    refusal = e.risk.can_trade(settings.stake)
    if refusal:
        return refusal
    e.running = True
    return None


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q.from_user.id != settings.admin_id:
        return await q.answer("⛔ Accès refusé", show_alert=True)
    e = eng(ctx)
    kind, _, name = (q.data or "").partition(":")
    toast = None
    if kind == "d":
        if not parse_day(name):
            return await q.answer()
        await q.answer()
        text, markup = await view_day(e, parse_day(name))
        try:
            await q.edit_message_text(text, reply_markup=markup)
        except BadRequest as err:
            if "not modified" not in str(err):
                raise
        return
    if kind == "s":
        if name not in strategy.STRATEGIES:
            return await q.answer()
        toast = f"Stratégie : {strategy.STRATEGIES[name][0]}"
        if not e.set_strategy(name):
            toast += " (non gardée au redémarrage)"
        name = "fiches" if fiches.est_fiche(name) else "strategie"
    if kind == "a":
        if name == "go":
            refusal = do_go(e)
            toast = (f"Impossible : {refusal}" if refusal else "▶️ Activé, mais en observation : aucun ordre"
                     if e.observing else "▶️ Trading auto activé")
        elif name == "stop":
            e.running = False
            toast = "⏹ Trading auto arrêté"
        elif name == "reset":
            e.risk.reset_lock()
            toast = f"Verrou : {e.risk.locked_reason or 'levé'}"
        if name == "smart":
            settings.smart = not settings.smart
            name = "cerveau"
        elif name == "obs":
            e.set_observation(not settings.observation)
            toast = "👁 Observation activée" if settings.observation else "Observation coupée, trading arrêté"
            name = "observation"
        else:
            name = "menu"
    if name not in VIEWS:
        return await q.answer()
    await q.answer(toast, show_alert=bool(toast and toast.startswith("Impossible")))
    text, markup = await VIEWS[name](e)
    try:
        await q.edit_message_text(text, reply_markup=markup, disable_web_page_preview=True)
    except BadRequest as err:   # contenu identique : rien à changer
        if "not modified" not in str(err):
            raise


# ---------------------------------------------------------------- commandes
async def cmd_menu(update: Update, ctx):
    await send_view(update, ctx, "menu")


async def cmd_help(update: Update, ctx):
    await send_view(update, ctx, "help")


async def cmd_go(update: Update, ctx):
    refusal = do_go(eng(ctx))
    if refusal:
        return await update.message.reply_text(f"⛔ Impossible : {esc(refusal)}")
    await send_view(update, ctx, "menu")


async def cmd_stop(update: Update, ctx):
    eng(ctx).running = False
    await update.message.reply_text(
        "⏹ <b>Trading auto arrêté</b>\n<i>Les positions en cours se terminent normalement.</i>")


async def cmd_status(update: Update, ctx):
    await send_view(update, ctx, "menu")


async def cmd_strategie(update: Update, ctx):
    await send_view(update, ctx, "strategie")


async def cmd_cerveau(update: Update, ctx):
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("on", "oui", "1"):
        settings.smart = True
    elif arg in ("off", "non", "0"):
        settings.smart = False
    await send_view(update, ctx, "cerveau")


async def cmd_observation(update: Update, ctx):
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("on", "oui", "1", "off", "non", "0"):
        eng(ctx).set_observation(arg in ("on", "oui", "1"))
    await send_view(update, ctx, "observation")


async def cmd_stats(update: Update, ctx):
    await send_view(update, ctx, "stats")


async def cmd_marches(update: Update, ctx):
    await send_view(update, ctx, "marches")


async def cmd_positions(update: Update, ctx):
    await send_view(update, ctx, "positions")


async def cmd_perf(update: Update, ctx):
    await send_view(update, ctx, "perf")


async def cmd_appris(update: Update, ctx):
    await send_view(update, ctx, "appris")


async def cmd_jour(update: Update, ctx):
    day = parse_day(" ".join(ctx.args))
    if not day:
        return await update.message.reply_text(
            "📅 Usage : <code>/jour 22/12</code> · <code>/jour 22/12/2026</code> · "
            "<code>/jour hier</code> · <code>/jour</code> (aujourd'hui)")
    text, markup = await view_day(eng(ctx), day)
    await update.message.reply_text(text, reply_markup=markup)


async def cmd_virtuel(update: Update, ctx):
    await send_view(update, ctx, "virtuel")


async def cmd_historique(update: Update, ctx):
    await send_view(update, ctx, "historique")


async def cmd_stake(update: Update, ctx):
    try:
        v = float(ctx.args[0].replace(",", "."))
        assert 0 < v <= settings.max_stake
    except Exception:
        return await update.message.reply_text(
            f"💵 Mise actuelle : <b>{settings.stake}</b>\n"
            f"Usage : <code>/stake 2</code> (entre 0 et {settings.max_stake})")
    settings.stake = v
    await update.message.reply_text(f"💵 Mise réglée à <b>{v}</b>")


async def cmd_asset(update: Update, ctx):
    if not ctx.args:
        return await update.message.reply_text(
            f"🎯 Actif actuel : <b>{esc(settings.asset)}</b>\nUsage : <code>/asset EURUSD_otc</code>")
    settings.asset = ctx.args[0]
    await update.message.reply_text(f"🎯 Actif des trades manuels : <b>{esc(settings.asset)}</b>")


async def _manual(update: Update, ctx, direction: str):
    e = eng(ctx)
    if settings.asset in e.open_trades:
        return await update.message.reply_text(
            f"📍 Une position est déjà ouverte sur <b>{esc(settings.asset)}</b>.")
    refusal = e.risk.can_trade(e.next_stake(), sum(e.open_trades.values()), len(e.open_trades))
    if refusal:
        return await update.message.reply_text(f"⛔ Refusé : {esc(refusal)}")
    ctx.application.create_task(e.place(direction))


async def cmd_martingale(update: Update, ctx):
    e, c = eng(ctx), settings
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("on", "oui", "1"):
        c.martingale = True
    elif arg in ("off", "non", "0"):
        c.martingale, e.mg_level = False, 0
    elif arg == "reset":
        e.mg_level = 0
    seq = [min(round(c.stake * c.martingale_factor ** i, 2), c.max_stake)
           for i in range(c.martingale_steps + 1)]
    await update.message.reply_text(
        f"{mg_line(e)}\n"
        f"Suite des mises : {' → '.join(f'{x:g}' for x in seq)} (max {c.max_stake:g})\n"
        f"Risque d'une série perdue : <b>{sum(seq):g}</b>\n\n"
        "<code>/martingale on</code> · <code>/martingale off</code> · "
        "<code>/martingale reset</code> (retour à la mise de base)")


async def cmd_call(update: Update, ctx):
    await _manual(update, ctx, "call")


async def cmd_put(update: Update, ctx):
    await _manual(update, ctx, "put")


async def cmd_reset(update: Update, ctx):
    e = eng(ctx)
    e.risk.reset_lock()
    await update.message.reply_text(f"🔓 Verrou : <b>{esc(e.risk.locked_reason or 'levé')}</b>")


# ---------------------------------------------------------------- cycle de vie
async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram.error import NetworkError, TimedOut
    if isinstance(ctx.error, (NetworkError, TimedOut)):
        log.warning("Coupure réseau Telegram (%s), nouvelle tentative automatique", ctx.error)
    else:
        log.error("Erreur Telegram", exc_info=ctx.error)


async def post_init(app: Application) -> None:
    try:
        await app.bot.set_my_commands([BotCommand(n, d) for n, d in COMMANDS])
    except Exception:
        log.warning("Menu des commandes Telegram non mis à jour")
    engine = TradingEngine(settings, lambda t, reply_to=None: notify(app, t, reply_to))
    await engine.connect()
    app.bot_data["engine"] = engine
    engine.start_loop()
    port = int(os.getenv("WEB_PORT", "8080"))
    dash = Dashboard(engine, settings, port=port)
    try:
        await dash.start()
        app.bot_data["dashboard"] = dash
        if os.getenv("OPEN_BROWSER", "true").lower() != "false":
            webbrowser.open(f"http://127.0.0.1:{port}")
    except OSError as err:
        log.error("Interface graphique indisponible (port %d occupé ?) : %s", port, err)
    text, markup = await view_menu(engine)
    await send(app, "✅ <b>Bot connecté</b>\n\n" + text, markup=markup)


async def post_shutdown(app: Application) -> None:
    d = app.bot_data.get("dashboard")
    if d:
        await d.stop()
    e = app.bot_data.get("engine")
    if e:
        await e.close()


def main() -> None:
    app = (
        Application.builder()
        .token(settings.telegram_token)
        .defaults(Defaults(parse_mode=ParseMode.HTML))
        .connect_timeout(20).read_timeout(30).write_timeout(30).pool_timeout(20)
        .get_updates_connect_timeout(20).get_updates_read_timeout(30)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    for name, fn in {
        "start": cmd_menu, "menu": cmd_menu, "help": cmd_help, "go": cmd_go, "stop": cmd_stop,
        "status": cmd_status, "strategie": cmd_strategie, "cerveau": cmd_cerveau, "observation": cmd_observation, "stats": cmd_stats, "stake": cmd_stake,
        "asset": cmd_asset, "marches": cmd_marches, "positions": cmd_positions,
        "perf": cmd_perf, "appris": cmd_appris, "martingale": cmd_martingale,
        "jour": cmd_jour, "historique": cmd_historique,
        "virtuel": cmd_virtuel, "call": cmd_call, "put": cmd_put, "reset": cmd_reset,
    }.items():
        app.add_handler(CommandHandler(name, fn, filters=ADMIN))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_error_handler(on_error)
    log.info("Bot démarré, Ctrl+C pour arrêter")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
