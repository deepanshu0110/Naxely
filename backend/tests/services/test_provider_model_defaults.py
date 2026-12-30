"""Phase 2 Step 2: provider default models must be current (2026 retirements), retired stored IDs fall back."""
import logging
import pytest


def test_gemini_default_is_current():
    from app.services.ai_service import PROVIDER_CONFIG
    assert PROVIDER_CONFIG["gemini"]["model"] == "gemini-3.5-flash-lite"


def test_openai_default_is_current():
    from app.services.ai_service import PROVIDER_CONFIG
    assert PROVIDER_CONFIG["openai"]["model"] == "gpt-6-luna"


def test_deepseek_default_is_current():
    from app.services.ai_service import PROVIDER_CONFIG
    assert PROVIDER_CONFIG["deepseek"]["model"] == "deepseek-flash"


def test_together_default_is_current():
    from app.services.ai_service import PROVIDER_CONFIG
    assert PROVIDER_CONFIG["together"]["model"] == "meta-models/Muse-Glimmer-30B"


@pytest.mark.parametrize("provider,retired", [
    ("gemini", "gemini-2.0-flash"),
    ("openai", "gpt-4o"),
    ("deepseek", "deepseek-chat"),
    ("together", "meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo"),
])
def test_retired_stored_model_falls_back_to_default(provider, retired):
    from app.services.ai_service import PROVIDER_CONFIG, resolve_model
    assert resolve_model(provider, retired) == PROVIDER_CONFIG[provider]["model"]


def test_non_retired_stored_model_passes_through():
    from app.services.ai_service import resolve_model
    assert resolve_model("openai", "some-custom-model") == "some-custom-model"
    assert resolve_model("gemini", None) == "gemini-3.5-flash-lite"


def test_retired_fallback_logs_once(caplog):
    import app.services.ai_service as m
    m._fallback_logged.clear()
    from app.services.ai_service import resolve_model
    with caplog.at_level(logging.WARNING, logger="app.services.ai_service"):
        resolve_model("deepseek", "deepseek-chat")
        resolve_model("deepseek", "deepseek-chat")
    hits = [r for r in caplog.records if "deepseek-chat" in r.getMessage()]
    assert len(hits) == 1


def test_deepseek_flash_disables_thinking():
    from unittest.mock import patch, MagicMock
    from app.services.ai_service import call_openai_compat
    captured = {}

    def capture_create(*a, **kw):
        captured.update(kw)
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = "ok"
        return mock_resp

    with patch("app.services.ai_service.OpenAI") as MockOpenAI:
        MockOpenAI.return_value.chat.completions.create = capture_create
        call_openai_compat(prompt="hi", system="", api_key="sk-x",
                           base_url="https://api.deepseek.com/v1", model="deepseek-flash")
    assert captured.get("model") == "deepseek-flash"
    assert captured.get("extra_body") == {"thinking": {"type": "disabled"}}
