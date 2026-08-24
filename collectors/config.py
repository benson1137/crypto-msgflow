"""Configuration management."""
import sys
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ImportError:
    import tomli as tomllib  # fallback for older Python

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def key_field(env_var: str):
    """API-key field readable from TOML (`api_key`) *or* an env var.

    `validation_alias` on its own replaces the field name, so a plain
    `api_key = "..."` in secrets.toml stops matching and gets dropped by
    `extra='ignore'` — the key looks configured but loads as "". Accept
    both spellings so TOML and env var are equally valid, env winning.
    """
    return Field(
        default="",
        validation_alias=AliasChoices(env_var, "api_key"),
    )


class DatabaseConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    path: str = "research.db"


class AlertsConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    telegram_token: str = ""
    telegram_chat_id: str = ""
    # Lark/Feishu via lark-cli (bot identity). Alerts go to this chat_id.
    lark_chat_id: str = ""
    # Bridge profile env for lark-cli bot identity in cron (machine paths —
    # kept out of the repo, lives in secrets.toml). Empty in bridge context.
    lark_env: dict[str, str] = Field(default_factory=dict)


class FredConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("FRED_API_KEY")
    series: list[str] = Field(
        default_factory=lambda: [
            "WALCL", "WTREGEN", "RRPONTSYD", "DGS10", "T10YIE", "DFII10",
            "FEDFUNDS",
        ]
    )


class OkxConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    instruments: list[str] = Field(default_factory=lambda: ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])


class TwitterConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("TWITTER_API_KEY")
    kols: list[str] = Field(default_factory=list)


class RssSource(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    name: str
    url: str


class RssConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    sources: list[dict[str, str]] = Field(default_factory=list)


class ProxyConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    http_proxy: str | None = None
    https_proxy: str | None = None


class BlsConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("BLS_API_KEY")  # optional: registration lifts 25→500 req/day
    series: list[str] = Field(
        default_factory=lambda: [
            "CUUR0000SA0",      # CPI-U all items
            "CUUR0000SA0L1E",   # Core CPI (all items less food & energy)
            "LNS14000000",      # Unemployment rate
            "CES0000000001",    # Nonfarm payrolls (total)
            "CES0500000003",    # Avg hourly earnings
        ]
    )


class BeaConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("BEA_API_KEY")
    # Watcher: which release tables to poll for freshly-published data.
    # Each entry: {dataset, table, freq, name}
    releases: list[dict[str, str]] = Field(default_factory=list)


class BigdataConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("BIGDATA_API_KEY")
    # Crypto-adjacent equities whose earnings calls move BTC sentiment.
    # Each entry: {ticker, entity_id, name}. Resolve via
    # POST /v1/knowledge-graph/companies/listing (MIC:Ticker).
    entities: list[dict[str, str]] = Field(default_factory=list)


class PolymarketConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    # Gamma tag_ids to pull (crypto-relevant only, avoids sports/culture noise).
    # crypto=21, economy=100328, fomc=100478, fed=159, fed-rates=100196,
    # economic-policy=101800. Verified live 2026-07.
    tag_ids: list[int] = Field(
        default_factory=lambda: [21, 100328, 100478, 159, 100196, 101800]
    )
    # Skip low-liquidity markets: their prices are noise, not signal.
    min_volume24hr: float = 5000.0
    per_tag_limit: int = 100


class OfacConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    # 0xB10C nightly-parsed SDN crypto address lists (raw txt, 'lists' branch).
    # Saves parsing the 80MB sdn_advanced.xml ourselves.
    raw_base: str = (
        "https://raw.githubusercontent.com/0xB10C/"
        "ofac-sanctioned-digital-currency-addresses/lists"
    )
    symbols: list[str] = Field(
        default_factory=lambda: [
            "ARB", "BCH", "BSC", "BSV", "BTG", "DASH", "ETC", "ETH",
            "LTC", "SOL", "TRX", "USDC", "USDT", "XBT", "XMR", "XRP", "XVG", "ZEC",
        ]
    )


class GdeltConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    # BigQuery access. Empty project → collector raises loudly (not silent skip).
    # Auth: set GOOGLE_APPLICATION_CREDENTIALS to a service-account JSON, or
    # bq_credentials_json to a path here.
    bq_project: str = ""             # billing/query project id
    bq_credentials_json: str = ""    # optional path to SA key
    lookback_minutes: int = 90       # pull last 90m each hourly run


class AlphaVantageConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("ALPHA_VANTAGE_API_KEY")
    # Major FX pairs. Gold (XAU) is premium-only on this API — the free tier
    # rejects it as an invalid call, so gold is tracked via CFTC COT instead.
    symbols: list[str] = Field(
        default_factory=lambda: ["EURUSD", "JPYUSD"]
    )


class PolygonConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("POLYGON_API_KEY")
    # Crypto-adjacent equities: Coinbase, MicroStrategy, Marathon, Riot
    tickers: list[str] = Field(
        default_factory=lambda: ["COIN", "MSTR", "MARA", "RIOT", "CLSK"]
    )


class TiingoConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("TIINGO_API_KEY")
    # Top crypto assets for price validation
    crypto_tickers: list[str] = Field(
        default_factory=lambda: ["btcusd", "ethusd", "solusd", "bnbusd"]
    )


class FmpConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("FMP_API_KEY")
    # Only the legacy /api/v3/ paths retired 2025-08-31; /stable/ serves the
    # free tier. Broad indices come from market_indicators (yfinance) — FMP
    # covers GCUSD gold futures, which no other configured source provides.
    symbols: list[str] = Field(default_factory=lambda: ["GCUSD"])


class EiaConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("EIA_API_KEY")
    # Energy prices → mining cost
    series: list[str] = Field(
        default_factory=lambda: [
            "PET.RWTC.D",      # WTI Crude Oil spot price
            "NG.RNGWHHD.D",    # Henry Hub Natural Gas spot price
            "ELEC.PRICE.US-ALL.M",  # US avg electricity price
        ]
    )


class CftcConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("CFTC_API_KEY")
    # COT report for gold (compare to BTC institutional demand)
    commodities: list[str] = Field(
        default_factory=lambda: ["GOLD", "SILVER"]
    )


class TradingEconomicsConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("TRADING_ECONOMICS_API_KEY")


class CoinMarketCalConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='', extra='ignore')

    api_key: str = key_field("COINMARKETCAL_API_KEY")


class Config(BaseSettings):
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    fred: FredConfig = Field(default_factory=FredConfig)
    okx: OkxConfig = Field(default_factory=OkxConfig)
    twitter: TwitterConfig = Field(default_factory=TwitterConfig)
    rss: RssConfig = Field(default_factory=RssConfig)
    bls: BlsConfig = Field(default_factory=BlsConfig)
    bea: BeaConfig = Field(default_factory=BeaConfig)
    bigdata: BigdataConfig = Field(default_factory=BigdataConfig)
    polymarket: PolymarketConfig = Field(default_factory=PolymarketConfig)
    ofac: OfacConfig = Field(default_factory=OfacConfig)
    gdelt: GdeltConfig = Field(default_factory=GdeltConfig)
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    alpha_vantage: AlphaVantageConfig = Field(default_factory=AlphaVantageConfig)
    polygon: PolygonConfig = Field(default_factory=PolygonConfig)
    tiingo: TiingoConfig = Field(default_factory=TiingoConfig)
    fmp: FmpConfig = Field(default_factory=FmpConfig)
    eia: EiaConfig = Field(default_factory=EiaConfig)
    cftc: CftcConfig = Field(default_factory=CftcConfig)
    trading_economics: TradingEconomicsConfig = Field(default_factory=TradingEconomicsConfig)
    coinmarketcal: CoinMarketCalConfig = Field(default_factory=CoinMarketCalConfig)


def load_config(config_path: Path | None = None) -> Config:
    """Load config from TOML file and environment variables.

    Environment variables take precedence over TOML values for API keys.
    """
    if config_path is None:
        # Default: config/secrets.toml
        config_path = Path(__file__).parent.parent / "config" / "secrets.toml"

    data = {}
    if config_path.exists():
        with open(config_path, "rb") as f:
            data = tomllib.load(f)
    else:
        print(f"⚠️  Config not found: {config_path}", file=sys.stderr)
        print("Will use defaults + environment variables", file=sys.stderr)

    # Create Config with TOML data; Pydantic will also read env vars
    return Config(**data)


# Singleton
_config: Config | None = None


def get_config() -> Config:
    """Get or create config singleton."""
    global _config
    if _config is None:
        _config = load_config()
    return _config
