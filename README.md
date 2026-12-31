# Bot Algo Trading binaire — Pocket Option + Telegram

Le bot applique une stratégie adaptative (retournement en range, suivi en tendance) sur Pocket Option et se pilote depuis Telegram.

> ⚠️ **Avertissement.** Les options binaires sont interdites aux particuliers dans l'UE et sont très risquées.
> La bibliothèque `BinaryOptionsToolsV2` n'est **pas officielle** : elle peut cesser de fonctionner, et
> l'automatisation peut violer les conditions de Pocket Option (risque de blocage du compte).
> Avec un payout de 80 %, il faut gagner **plus de 55,6 %** des trades rien que pour ne pas perdre d'argent.
> Utilise **le compte DÉMO** pendant des semaines avant d'envisager le réel.

## Installation

```powershell
cd C:\Users\JOKER\binary-bot
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
```

## Configuration (.env)

1. **Token Telegram** : écris à `@BotFather`, envoie `/newbot`, puis copie le token dans `TELEGRAM_TOKEN`.
2. **Ton ID Telegram** : écris à `@userinfobot` et copie l'ID dans `TELEGRAM_ADMIN_ID`. Seul cet ID peut commander le bot.
3. **SSID Pocket Option** (compte DÉMO) :
   - connecte-toi sur pocketoption.com et passe sur le **compte démo** ;
   - ouvre les outils développeur (F12), onglet **Network**, filtre **WS**, puis recharge la page ;
   - clique sur la connexion WebSocket, onglet **Messages**, et cherche le message envoyé qui commence par `42["auth",{"session":...`. Il contient `"isDemo":1` ;
   - copie le message **entier** dans `PO_SSID=`.
   - 🔒 Le SSID donne accès à ton compte : ne le partage jamais.

### Récupération automatique du SSID (par défaut)

Rien à copier : avec `AUTO_SSID=true`, **le bot récupère lui-même le SSID** au démarrage et à chaque reconnexion.
- La première fois (ou si Pocket Option t'a déconnecté), **une fenêtre Chrome s'ouvre** : connecte-toi
  (5 minutes max) et le bot continue tout seul. Tu reçois aussi un message 🔑 sur Telegram.
- Ensuite, tout se fait en arrière-plan, sans fenêtre.
- Ta session est gardée dans le dossier `.po_profile` (🔒 ne le partage jamais ; ton mot de passe n'est pas stocké).
- `python ssid_grabber.py` reste disponible pour récupérer un SSID à la main si besoin.

Le bot détecte si le SSID est réel ou démo. S'il est réel, il **refuse de démarrer** tant que `ALLOW_REAL_MONEY=true` n'est pas mis.

## Lancement

```powershell
.venv\Scripts\python bot.py
```

Le bot t'envoie « Bot connecté — 🧪 DÉMO ». Il ne trade **pas** tant que tu n'as pas envoyé `/go`.

## Interface graphique

Au lancement, le bot ouvre automatiquement **http://127.0.0.1:8080** dans ton navigateur :
solde, P&L du jour, taux de réussite comparé au seuil de rentabilité, limites de risque,
courbe du P&L cumulé, marchés scannés avec leur analyse, positions ouvertes, derniers trades,
performance par marché, et boutons Démarrer / Arrêter / Lever le verrou / changer la mise.

- Accessible uniquement depuis ton PC (127.0.0.1). Les boutons exigent un jeton secret propre à la session.
- Rafraîchissement automatique toutes les 2 secondes.
- Options `.env` : `WEB_PORT=8080`, `OPEN_BROWSER=false` pour ne pas ouvrir le navigateur au démarrage.

## Commandes Telegram

| Commande | Action |
|---|---|
| `/go` / `/stop` | démarrer / arrêter le trading auto |
| `/strategie` | choisir la stratégie (adaptative, retournement, tendance, triple confirmation, niveaux, ou une des 27 fiches du bureau) |
| `/cerveau on\|off` | mise et durée choisies par le bot, avec ses estimations |
| `/observation on\|off` | suivre les signaux sans passer d'ordre, et voir si la stratégie a fait ses preuves |
| `/status` | mode, solde, actif, indicateurs |
| `/stats` | trades, taux de réussite, P&L du jour |
| `/jour 22/12` | gains et pertes d'une date précise (`/jour hier`, `/jour 22/12/2026`) |
| `/historique` | bilan jour par jour |
| `/virtuel` | suivi virtuel : quelle durée de trade (5, 15, 30 s ; 1, 2, 3, 5 min) aurait gagné |
| `/stake 2` | changer la mise (≤ MAX_STAKE) |
| `/martingale on\|off\|reset` | martingale : mise ×2 après une perte (3 paliers max) |
| `/marches` | marchés scannés (payout ≥ 92 %) avec RSI, Bollinger, score |
| `/positions` | positions ouvertes |
| `/perf` | résultats par marché, par heure et par score (depuis `trades.csv`) |
| `/appris` | marchés écartés par l'apprentissage |
| `/asset GBPUSD_otc` | actif des trades manuels |
| `/call` / `/put` | trade manuel immédiat |
| `/reset` | lever le verrou après des pertes consécutives |

## Protections intégrées

- Mise plafonnée (`MAX_STAKE`), y compris en martingale (`MARTINGALE`, `MARTINGALE_FACTOR`, `MARTINGALE_STEPS`).
- Arrêt automatique dès que la perte du jour atteint `MAX_DAILY_LOSS` (verrou jusqu'au lendemain).
- Pause après `MAX_CONSECUTIVE_LOSSES` pertes d'affilée.
- `MAX_TRADES_PER_DAY` trades au maximum par jour.
- Le bot ignore le signal si le payout est inférieur à `MIN_PAYOUT`.
- `MARKETS=forex` (par défaut) : seulement les paires de monnaies. `MARKETS=tous` ajoute actions et cryptos.
- Au plus `MAX_OPEN_TRADES` positions simultanées, jamais deux sur le même marché, sans martingale.
- Les positions ouvertes comptent comme pertes potentielles dans la limite journalière.

## Cerveau : mise et durée automatiques (`cerveau.py`)

- **Durée** : 5, 15, 30, 60 ou 90 s (`DUREES` dans `.env`, jusqu'à 300 s), selon les résultats du suivi virtuel (stratégie, régime, marché ; le récent compte plus).
- **Mise** : `STAKE` par défaut. Elle monte (jusqu'à `MAX_STAKE`) seulement si l'avantage est prouvé par le suivi
  virtuel **et** par au moins 30 vrais trades. Retour à la mise de base après 2 pertes de suite.
- **Point de départ** : les résultats de `backtest.py`, gardés dans `bilan_historique.json` (poids limité à 1 000 trades
  par durée, pour que le suivi en direct puisse le contredire). Si les règles ou leurs réglages changent, ce bilan est
  ignoré : il faut relancer le test.
- **Observation** : aucun trade avant `MIN_SIGNALS` résultats (200), historique compris, pour chaque type de signal.
- **Refus** : pas de trade si le gain estimé ne dépasse pas le seuil de rentabilité d'au moins `MIN_EDGE` points
  (2 par défaut), ni si le signal est prouvé perdant. Les signaux refusés restent suivis virtuellement.
- **Coupures** : après `STALE_LIMIT` scans vides (2), le bot se reconnecte même avec une position ouverte, puis
  récupère son résultat. Il n'interrompt jamais l'envoi d'un ordre. Si la connexion ne revient pas, il réessaie à
  chaque scan (avec un nouveau SSID toutes les 15 min) et n'envoie qu'un seul message.
- **Prix** : le prix lu est comparé à celui du courtier à chaque ordre (`MAX_PRICE_GAP`, en %).
- **Heure et prix à jour** (`prix.py`) : la bibliothèque renvoie des bougies vieilles de 2 h (erreur de fuseau) ; le bot
  lit donc les prix à l'heure du courtier. Les trades d'avant cette correction sont exclus de l'apprentissage.
- Réglages : `SMART`, `KELLY_FRACTION`. Chaque décision est notée dans `trades.csv` (`duree`, `proba`, `decision`).
- La martingale, si elle est activée, garde la main sur la mise.

## Tester une stratégie sur l'historique (`backtest.py`)

Bot arrêté, double-clic sur `tester_strategies.bat`, ou :

```powershell
.venv\Scripts\python backtest.py                       # toutes les stratégies, 24 h, 10 marchés
.venv\Scripts\python backtest.py niveaux --heures 48   # une seule stratégie
.venv\Scripts\python backtest.py fiches              # les 27 fiches du bureau (non transmises au cerveau)
.venv\Scripts\python backtest.py --avant 48            # une période plus ancienne
.venv\Scripts\python backtest.py --hors-ligne          # bougies déjà téléchargées
```

- Aucun ordre n'est passé. Les bougies sont gardées dans `historique/` et ne sont téléchargées qu'une fois.
- **GAGNANT** : au-dessus du seuil de rentabilité, même en tenant compte du nombre de cases testées. **non prouvé** :
  impossible à distinguer du hasard. **trop peu** : moins de 200 trades.
- Les résultats sont transmis au cerveau ; pour chaque stratégie, le test qui a le plus de trades est gardé.
- Un résultat GAGNANT doit être confirmé sur une autre période (`--avant`) avant d'y croire.

## Stratégie et apprentissage

- **Menu** (`/strategie`) : le choix est gardé dans `strategie.txt` après un redémarrage.
- **Fiches du bureau** (`fiches.py`) : les 27 stratégies du dossier `Strategies_options_binaires`, numérotées comme les
  fiches. Le cerveau ne s'en occupe pas : la fiche décide seule, avec sa durée et la mise de base. La durée reste limitée à
  `DUREES` : une fiche prévue pour 3 min se joue en 1 min 30 tant que `DUREES` ne contient pas 180. Les limites de risque,
  la pause après une perte et l'apprentissage des marchés et des heures restent actifs. Aucune n'est prouvée gagnante.
- **Triple confirmation** : stratégie de la vidéo youtube.com/watch?v=2nR2bK5d-pM, bougies de 30 s, trade de 5 min.
  RSI 5, Alligator 4-3-2 et ZigZag 3-6-2 doivent aller dans le même sens. Réglages possibles dans `.env` :
  `VIDEO_RSI_LOW` (50), `VIDEO_RSI_HIGH` (70), `VIDEO_WINDOW` (5 bougies entre la première et la dernière confirmation).

- **Niveaux** (support / résistance, bougies de 1 min) : zones où le prix a déjà réagi au moins 2 fois. Trois cas, dans
  les deux sens : `rebond` (touche le niveau et repart, fausse cassure comprise), `retrace` (cassure qui s'essouffle, on
  joue le petit retour), `contact` (tendance forte vers un niveau pas encore touché). Pas de trade « pour se refaire ».
  Test sur 43 200 bougies (10 marchés OTC, du 24 au 27/12/2026) : environ 50 % de réussite, sous le seuil de 52,1 %.
  Même résultat pour l'adaptative.
- **Stratégie adaptative** (`strategy.py`) : à chaque bougie, l'ADX mesure la force de la tendance.
  - **Range** (ADX < `ADX_TREND`) : on joue le **retournement** (RSI qui sort de survente/surachat,
    rejet de bande de Bollinger, mèche, couleur de bougie).
  - **Tendance** (ADX ≥ `ADX_TREND`) : on **suit la tendance** en entrant sur un repli vers l'EMA 9,
    et on ne parie jamais contre elle.
  - Chaque marché reçoit un score sur 7 ; trade si score ≥ `MIN_SCORE`.
- **Filtres** : pas de trade contre la tendance de fond (EMA 50, `HTF_FILTER`), pas de trade sur un
  marché trop plat (`MIN_ATR_TICKS`), pas d'achat en surachat ni de vente en survente en tendance,
  pause de `COOLDOWN_AFTER_LOSS` minutes sur un marché après une perte.
- **Martingale** : un seul trade à la fois dès qu'un palier est en cours ; le palier suivant dépend
  du palier du trade perdu (deux pertes simultanées ne font monter que d'un palier).
- **Journal** : chaque trade est écrit dans `trades.csv` (ouvrable dans Excel). Un ordre qui échoue y est
  noté `echec` avec son erreur. Le log est enregistré dans `bot.log`. Les colonnes `prix_bougie`, `prix_ouverture`,
  `prix_cloture`, `ordre_pc`, `ouverture_courtier` et `cloture_courtier` servent à comparer les bougies lues par le
  bot aux prix et heures du courtier (heures en secondes Unix).
- **Suivi virtuel** (`shadow.py`) : chaque signal, tradé ou non, est suivi 5, 15, 30 s (ticks) et 1, 2, 3, 5 min après la
  clôture de sa bougie, sans argent engagé. Résultats dans `signals.csv`, `/virtuel` et l'interface : ils
  servent à choisir la meilleure durée de trade et à vérifier que les filtres écartent de mauvais signaux.
- **Mode observation** (`observation.py`, actif à chaque démarrage) : aucun ordre automatique. Chaque signal est suivi avec
  les vrais prix depuis l'instant où l'ordre serait parti. La stratégie ne peut trader que si elle a au moins
  `OBS_SIGNAUX` résultats (300), une réussite nettement au-dessus du seuil (60,7 % à 300 signaux, 56,8 % à 1000) et
  reste au-dessus du seuil dans chaque moitié. `/observation off` le coupe et arrête le trading auto.
- **Apprentissage** : un marché avec ≥ `LEARN_MIN_TRADES` trades et moins de `LEARN_MIN_WINRATE` % de réussite
  n'est plus tradé. Supprimer `trades.csv` remet l'apprentissage à zéro.
- **Apprentissage des heures** : une heure de la journée avec ≥ `LEARN_HOUR_MIN_TRADES` trades et moins de
  `LEARN_MIN_WINRATE` % de réussite n'est plus tradée (`LEARN_HOURS=false` pour désactiver).

## Fichiers

- `bot.py` : commandes Telegram et démarrage
- `engine.py` : connexion Pocket Option, boucle bougie par bougie, exécution des trades
- `strategy.py` : indicateurs RSI/EMA et signaux (c'est le fichier à modifier pour changer de stratégie)
- `backtest.py` : test des stratégies sur l'historique (`test_backtest.py` : tests)
- `prix.py` : lecture des prix à jour et de l'heure du serveur
- `cerveau.py` : choix de la mise et de la durée (`test_cerveau.py` : tests)
- `risk.py` : limites et statistiques
- `journal.py` : journal CSV, statistiques, apprentissage par marché
- `web.py` + `dashboard.html` : interface graphique locale
- `ssid_grabber.py` : récupération automatique du SSID via Chrome (ou Edge : `BOT_BROWSER=msedge`)
- `config.py` : lecture du `.env`
