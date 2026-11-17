from pydantic_settings import BaseSettings, SettingsConfigDict


class IGBaseConfig(BaseSettings):
    """IG Client Config"""

    model_config = SettingsConfigDict(env_prefix="IG_")
    base_url: str = "https://api.ig.com/gateway/deal"
    lightstreamer_url: str = "https://apd.marketdatasystems.com/"
