from axt_ig_trade.config import IGBaseConfig


def test_default_config() -> None:
    config = IGBaseConfig()

    assert config.base_url == "https://api.ig.com/gateway/deal"
    assert config.lightstreamer_url == "https://apd.marketdatasystems.com/"


def test_config_reads_environment(monkeypatch) -> None:
    monkeypatch.setenv("IG_BASE_URL", "https://example.test")
    monkeypatch.setenv(
        "IG_LIGHTSTREAMER_URL",
        "https://stream.example.test",
    )

    config = IGBaseConfig()

    assert config.base_url == "https://example.test"
    assert config.lightstreamer_url == "https://stream.example.test"
