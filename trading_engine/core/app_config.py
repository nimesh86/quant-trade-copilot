"""
Trading Engine Application & Global Configuration Manager.
─────────────────────────────────────────────────────────
Provides a unified, type-safe, and persistent configuration system
for the entire application (General, Live, Paper Trading, and Backtest).
"""
import os
import json
import logging
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Dict, Any, Optional

logger = logging.getLogger("AppConfigManager")

CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"
CONFIG_FILE = CONFIG_DIR / "app_config.json"


@dataclass
class GeneralConfig:
    """General & multi-broker data provider settings."""
    provider: str = "kite"  # "kite" or "breeze"
    hist_source: str = "vps"  # "vps" (Cloud VPS), "local", "broker", "custom"
    hist_endpoint: str = "https://kesarisoft.com"
    live_feed_url: str = "wss://kesarisoft.com/ws"


@dataclass
class LiveConfig:
    """Authoritative live execution & indicator plug-in settings."""
    indicator_adapter: str = "bss_pro_v5"
    freeze_lots: int = 27
    slice_delay_ms: int = 250
    auto_square_off_time: str = "15:15"
    passive_limit_entry: bool = False
    passive_limit_timeout_sec: float = 3.0
    passive_limit_max_depth_age_sec: float = 2.0


@dataclass
class PaperConfig:
    """Paper trading capital allocation and risk management."""
    initial_capital: float = 500000.0
    risk_per_trade_pct: float = 7.0
    consecutive_losses_for_cooldown: int = 2
    loss_cooldown_mins: int = 15


@dataclass
class BacktestConfig:
    """Default simulated execution parameters for backtesting."""
    slippage_per_side: float = 0.50
    depth_slip_per_slice: float = 0.25


@dataclass
class ChargesConfig:
    """Brokerage & statutory charges configuration for both brokers (ICICI Breeze & Zerodha Kite)."""
    breeze_plan_name: str = "iValue"
    breeze_pricing_mode: str = "per_order"   # "per_lot" or "per_order"
    breeze_brokerage_rate: float = 20.0

    kite_plan_name: str = "Standard Flat"
    kite_pricing_mode: str = "per_order"   # "per_lot" or "per_order"
    kite_brokerage_rate: float = 20.0

    stt_sell_pct: float = 0.15             # 0.15% on option sell turnover
    nse_txn_pct: float = 0.03553           # 0.03553% on NSE option turnover
    bse_txn_pct: float = 0.0325            # 0.0325% on BSE option turnover
    sebi_pct: float = 0.0001               # 0.0001% (₹10 per crore)
    stamp_buy_pct: float = 0.003           # 0.003% on buy turnover
    gst_pct: float = 18.0                  # 18% on (Brokerage + Txn + SEBI)
    round_per_component: bool = True       # Round each charge to 2 decimals per order leg


@dataclass
class ScreenerConfig:
    """Pre-breakout equity and F&O option screener configuration."""
    default_min_price: float = 0.0
    default_max_price: float = 5000.0
    default_price_tier: str = "all"
    default_sectors: list = field(default_factory=lambda: ["all"])
    default_setup: str = "all"
    min_possibility_score: int = 85
    min_buyer_strength: int = 70
    gemini_model: str = "gemini-3.8-flash"
    ai_temperature: float = 0.2
    auto_scan_enabled: bool = True
    auto_scan_time: str = "08:45"
    auto_purge_fo_ban: bool = True
    auto_purge_z_group: bool = True
    max_mwpl_threshold: float = 90.0
    news_source: str = "google_rss"
    preferred_execution: str = "both"


@dataclass
class AppConfig:
    """Master application configuration hierarchy."""
    general: GeneralConfig = field(default_factory=GeneralConfig)
    live: LiveConfig = field(default_factory=LiveConfig)
    paper: PaperConfig = field(default_factory=PaperConfig)
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    screener: ScreenerConfig = field(default_factory=ScreenerConfig)
    charges: ChargesConfig = field(default_factory=ChargesConfig)

    def to_dict(self) -> Dict[str, Any]:
        """Serializes configuration to nested dictionary."""
        return {
            "general": asdict(self.general),
            "live": asdict(self.live),
            "paper": asdict(self.paper),
            "backtest": asdict(self.backtest),
            "screener": asdict(self.screener),
            "charges": asdict(self.charges)
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppConfig":
        """Instantiates AppConfig from dictionary with validation."""
        if not isinstance(data, dict):
            return cls()

        # Handle flat payload from frontend if provided
        gen_data = data.get("general", {})
        live_data = data.get("live", {})
        paper_data = data.get("paper", {})
        bt_data = data.get("backtest", {})
        scr_data = data.get("screener", {})
        chg_data = data.get("charges", {})

        # Also support flat keys from UI form submit
        if not gen_data and "histSource" in data:
            gen_data = {
                "provider": data.get("provider", "kite"),
                "hist_source": data.get("histSource", "vps"),
                "hist_endpoint": data.get("histEndpoint", "https://kesarisoft.com"),
                "live_feed_url": data.get("liveFeedUrl", "wss://kesarisoft.com/ws")
            }
        if not live_data and "liveAdapter" in data:
            live_data = {
                "indicator_adapter": data.get("liveAdapter", "bss_pro_v5"),
                "freeze_lots": int(data.get("liveFreeze", 27)),
                "slice_delay_ms": int(data.get("liveDelay", 250)),
                "auto_square_off_time": data.get("liveSquareOff", "15:15")
            }
        if not paper_data and "paperCapital" in data:
            paper_data = {
                "initial_capital": float(data.get("paperCapital", 500000.0)),
                "risk_per_trade_pct": float(data.get("paperRisk", 7.0)),
                "consecutive_losses_for_cooldown": int(data.get("paperConsecLoss", 2)),
                "loss_cooldown_mins": int(data.get("paperCooldown", 15))
            }
        if not bt_data and "btSlip" in data:
            bt_data = {
                "slippage_per_side": float(data.get("btSlip", 0.50))
            }

        return cls(
            general=GeneralConfig(**{k: v for k, v in gen_data.items() if k in GeneralConfig.__annotations__}),
            live=LiveConfig(**{k: v for k, v in live_data.items() if k in LiveConfig.__annotations__}),
            paper=PaperConfig(**{k: v for k, v in paper_data.items() if k in PaperConfig.__annotations__}),
            backtest=BacktestConfig(**{k: v for k, v in bt_data.items() if k in BacktestConfig.__annotations__}),
            screener=ScreenerConfig(**{k: v for k, v in scr_data.items() if k in ScreenerConfig.__annotations__}),
            charges=ChargesConfig(**{k: v for k, v in chg_data.items() if k in ChargesConfig.__annotations__})
        )


class AppConfigManager:
    """
    Central thread-safe configuration manager singleton.
    Manages loading, updating, and saving configuration to disk.
    """
    _instance: Optional["AppConfigManager"] = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._config = AppConfig()
            cls._instance.load()
        return cls._instance

    def load(self) -> AppConfig:
        """Loads configuration from persistent JSON file if present."""
        if CONFIG_FILE.exists():
            try:
                raw_text = CONFIG_FILE.read_text(encoding="utf-8")
                data = json.loads(raw_text)
                self._config = AppConfig.from_dict(data)
                logger.info(f"Loaded application configuration from {CONFIG_FILE}")
            except Exception as e:
                logger.warning(f"Failed to parse {CONFIG_FILE}, using defaults: {e}")
                self._config = AppConfig()
        else:
            self._config = AppConfig()
            self.save()
        return self._config

    def save(self) -> bool:
        """Persists current configuration to JSON file."""
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            data = self._config.to_dict()
            CONFIG_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
            logger.info(f"Saved application configuration to {CONFIG_FILE}")
            return True
        except Exception as e:
            logger.error(f"Failed to save {CONFIG_FILE}: {e}")
            return False

    def get_config(self) -> AppConfig:
        """Returns the active AppConfig instance."""
        return self._config

    def update(self, data: Dict[str, Any]) -> AppConfig:
        """Updates configuration fields and persists to disk with partial merge."""
        current = self._config.to_dict()
        merged = {
            "general": {**current.get("general", {}), **data.get("general", {})},
            "live": {**current.get("live", {}), **data.get("live", {})},
            "paper": {**current.get("paper", {}), **data.get("paper", {})},
            "backtest": {**current.get("backtest", {}), **data.get("backtest", {})},
            "screener": {**current.get("screener", {}), **data.get("screener", {})},
            "charges": {**current.get("charges", {}), **data.get("charges", {})}
        }
        # Flat key mappings support
        if "provider" in data:
            merged["general"]["provider"] = data["provider"]
        if "histSource" in data:
            merged["general"]["hist_source"] = data["histSource"]
        if "histEndpoint" in data:
            merged["general"]["hist_endpoint"] = data["histEndpoint"]
        if "liveFeedUrl" in data:
            merged["general"]["live_feed_url"] = data["liveFeedUrl"]

        if "liveAdapter" in data:
            merged["live"]["indicator_adapter"] = data["liveAdapter"]
        if "liveFreeze" in data:
            merged["live"]["freeze_lots"] = int(data["liveFreeze"])
        if "liveDelay" in data:
            merged["live"]["slice_delay_ms"] = int(data["liveDelay"])
        if "liveSquareOff" in data:
            merged["live"]["auto_square_off_time"] = str(data["liveSquareOff"])

        if "paperCapital" in data:
            merged["paper"]["initial_capital"] = float(data["paperCapital"])
        if "paperRisk" in data:
            merged["paper"]["risk_per_trade_pct"] = float(data["paperRisk"])
        if "paperConsecLoss" in data:
            merged["paper"]["consecutive_losses_for_cooldown"] = int(data["paperConsecLoss"])
        if "paperCooldown" in data:
            merged["paper"]["loss_cooldown_mins"] = int(data["paperCooldown"])

        if "btSlip" in data:
            merged["backtest"]["slippage_per_side"] = float(data["btSlip"])

        self._config = AppConfig.from_dict(merged)
        self.save()
        return self._config

    def reset_defaults(self) -> AppConfig:
        """Resets configuration to default factory values."""
        self._config = AppConfig()
        self.save()
        return self._config

    def get_hist_source(self) -> tuple[str, str]:
        """Returns (hist_source, hist_endpoint)."""
        gen = self._config.general
        return gen.hist_source, gen.hist_endpoint


# Global singleton instance
app_config_manager = AppConfigManager()
