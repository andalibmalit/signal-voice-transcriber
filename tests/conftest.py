import pytest

from signal_transcriber.config import Config
import signal_transcriber.listener as listener_mod
import signal_transcriber.formatter as formatter_mod


@pytest.fixture(autouse=True)
def _reset_module_state() -> None:
    """Reset module-level state between tests (listener + formatter)."""
    listener_mod._config = None
    listener_mod._backend = None
    listener_mod._seen.clear()
    listener_mod._queues.clear()
    listener_mod._workers.clear()
    listener_mod._last_alert_monotonic.clear()
    listener_mod._alerts_in_flight.clear()
    listener_mod._alert_tasks.clear()
    formatter_mod._openai_client = None


@pytest.fixture
def config() -> Config:
    return Config(
        signal_api_url="http://localhost:8080",
        signal_number="+10000000000",
        openai_api_key="",
        whisper_model="small",
        gpt_model="gpt-4o-mini",
        enable_formatting=False,
        log_level="DEBUG",
        max_audio_size_mb=25,
        transcription_backend="local",
        transcribe_mode="own_only",
        allowed_numbers=["+11111111111", "+12222222222"],
        openai_timeout=120,
    )
