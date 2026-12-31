"""Configuration chargée depuis le fichier .env."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "oui")


DEVISES = set("AED ARS AUD BDT BHD BRL CAD CHF CLP CNH CNY COP CZK DKK DZD EGP EUR GBP HKD HUF IDR ILS INR "
              "JOD JPY KES KRW KWD LBP MAD MXN MYR NGN NOK NZD OMR PEN PHP PKR PLN QAR RON RUB SAR SEK SGD "
              "SYP THB TND TRY TWD UAH USD VND YER ZAR".split())


def is_forex(asset: str) -> bool:
    """EURUSD, AEDCNY_otc… : une paire de deux monnaies. Ni action, ni crypto, ni or."""
    a = asset.removesuffix("_otc")
    return len(a) == 6 and a[:3] in DEVISES and a[3:] in DEVISES


@dataclass
class Settings:
    # Telegram
    telegram_token: str = os.getenv("TELEGRAM_TOKEN", "")
    admin_id: int = int(os.getenv("TELEGRAM_ADMIN_ID", "0"))

    # Pocket Option
    # Vide => session "Try demo" invitée (aucun compte, aucun argent réel).
    po_ssid: str = os.getenv("PO_SSID", "")
    # Sécurité : même avec un SSID réel, le bot refuse de trader en réel sans ce flag.
    allow_real: bool = _bool("ALLOW_REAL_MONEY", False)
    # Récupère un SSID frais automatiquement (après `python ssid_grabber.py --login`)
    auto_ssid: bool = _bool("AUTO_SSID", True)

    # Stratégie
    asset: str = os.getenv("ASSET", "EURUSD_otc")   # pour /call et /put manuels
    timeframe: int = int(os.getenv("TIMEFRAME", "60"))      # bougies en secondes
    expiry: int = int(os.getenv("EXPIRY", "60"))            # durée du trade en secondes
    strategy: str = os.getenv("STRATEGY", "adaptative")     # au 1er lancement ; ensuite, voir /strategie
    # Stratégie « triple confirmation » : lignes du RSI, et âge maximum des croisements (bougies)
    video_rsi_low: float = float(os.getenv("VIDEO_RSI_LOW", "50"))
    video_rsi_high: float = float(os.getenv("VIDEO_RSI_HIGH", "70"))
    video_window: int = int(os.getenv("VIDEO_WINDOW", "5"))
    ema_slow: int = int(os.getenv("EMA_SLOW", "21"))
    rsi_period: int = int(os.getenv("RSI_PERIOD", "14"))
    rsi_low: float = float(os.getenv("RSI_LOW", "30"))
    rsi_high: float = float(os.getenv("RSI_HIGH", "70"))

    # Gestion du risque
    stake: float = float(os.getenv("STAKE", "1"))
    max_stake: float = float(os.getenv("MAX_STAKE", "5"))
    # Durées de trade autorisées, en secondes (possibles : 5, 15, 30, 60, 90, 120, 180, 300)
    durations: tuple = tuple(sorted({int(x) for x in os.getenv("DUREES", "5,15,30,60,90").split(",")}
                                    & {5, 15, 30, 60, 90, 120, 180, 300})) or (60,)
    # Cerveau : choisit la durée et la mise de chaque trade auto (voir cerveau.py)
    smart: bool = _bool("SMART", True)
    # Marge minimum (en points de %) au-dessus du seuil de rentabilité pour prendre un trade
    min_edge: float = float(os.getenv("MIN_EDGE", "2"))
    # Résultats nécessaires (historique + suivi en direct) avant le premier trade d'un type de signal
    min_signals: int = int(os.getenv("MIN_SIGNALS", "200"))
    # Mode observation : aucun ordre auto tant que la stratégie n'a pas fait ses preuves (observation.py)
    observation: bool = _bool("OBSERVATION", True)
    obs_min: int = int(os.getenv("OBS_SIGNAUX", "300"))     # signaux suivis avant tout accord
    kelly_fraction: float = float(os.getenv("KELLY_FRACTION", "0.25"))  # prudence de la mise
    # Écart maximum (%) entre le prix lu et le prix d'ouverture du courtier
    max_price_gap: float = float(os.getenv("MAX_PRICE_GAP", "0.05"))
    max_daily_loss: float = float(os.getenv("MAX_DAILY_LOSS", "10"))
    max_trades_per_day: int = int(os.getenv("MAX_TRADES_PER_DAY", "30"))
    max_consecutive_losses: int = int(os.getenv("MAX_CONSECUTIVE_LOSSES", "4"))
    # Martingale : après une perte, la mise suivante est multipliée par MARTINGALE_FACTOR,
    # sur MARTINGALE_STEPS paliers au plus, puis retour à la mise de base (jamais > MAX_STAKE).
    martingale: bool = _bool("MARTINGALE", False)
    martingale_factor: float = float(os.getenv("MARTINGALE_FACTOR", "2"))
    martingale_steps: int = int(os.getenv("MARTINGALE_STEPS", "3"))
    # Pause sur un marché après une perte (minutes) : évite de s'acharner sur un marché qui part
    cooldown_after_loss: int = int(os.getenv("COOLDOWN_AFTER_LOSS", "15"))
    # Filtres de compréhension du marché
    htf_filter: bool = _bool("HTF_FILTER", True)       # tendance de fond (EMA 50) obligatoire
    min_atr_ticks: float = float(os.getenv("MIN_ATR_TICKS", "4"))  # marché trop plat en dessous
    max_open_trades: int = int(os.getenv("MAX_OPEN_TRADES", "3"))   # positions simultanées
    min_score: int = int(os.getenv("MIN_SCORE", "4"))               # confluence minimum (sur 7)
    learn_min_trades: int = int(os.getenv("LEARN_MIN_TRADES", "15"))
    learn_min_winrate: float = float(os.getenv("LEARN_MIN_WINRATE", "45"))
    # Apprentissage des heures : une heure de la journée avec au moins LEARN_HOUR_MIN_TRADES
    # trades et moins de LEARN_MIN_WINRATE % de réussite n'est plus tradée.
    # L'apprentissage ne regarde que les LEARN_DAYS derniers jours : un marché ou une heure
    # écartés redeviennent jouables quand leurs mauvais résultats vieillissent.
    learn_days: int = int(os.getenv("LEARN_DAYS", "7"))
    learn_hours: bool = _bool("LEARN_HOURS", True)
    learn_hour_min_trades: int = int(os.getenv("LEARN_HOUR_MIN_TRADES", "30"))
    # Force de tendance (ADX) à partir de laquelle on suit la tendance au lieu de jouer le retournement
    adx_trend: float = float(os.getenv("ADX_TREND", "25"))
    min_payout: int = int(os.getenv("MIN_PAYOUT", "92"))     # en % — seuls ces marchés sont tradés
    markets: str = os.getenv("MARKETS", "forex").strip().lower()    # forex, ou tous (actions, cryptos…)
    max_markets: int = int(os.getenv("MAX_MARKETS", "10"))   # marchés suivis en même temps

    def allows(self, asset: str) -> bool:
        return self.markets != "forex" or is_forex(asset)

    # Un signal n'est tradé que s'il est détecté dans cette fraction de bougie après sa clôture
    max_signal_delay: float = float(os.getenv("MAX_SIGNAL_DELAY", "0.5"))

    def validate(self) -> None:
        if not self.telegram_token:
            raise SystemExit("TELEGRAM_TOKEN manquant dans .env")
        if not self.admin_id:
            raise SystemExit("TELEGRAM_ADMIN_ID manquant dans .env (ton ID Telegram numérique)")
        if self.stake > self.max_stake:
            raise SystemExit("STAKE ne peut pas dépasser MAX_STAKE")


settings = Settings()
