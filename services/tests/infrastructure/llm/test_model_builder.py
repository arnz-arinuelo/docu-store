from __future__ import annotations

import pytest
from azure.core.exceptions import ClientAuthenticationError

from infrastructure.llm import model_builder


@pytest.fixture
def capture(monkeypatch):
    seen: dict = {}

    def fake_init(**kwargs):
        seen.clear()
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(model_builder, "init_chat_model", fake_init)
    return seen


def test_ollama_passes_base_url_no_key(capture) -> None:
    model_builder.build_chat_model(
        provider="ollama", model_name="gemma4:27b", temperature=0.1,
        base_url="http://host:11434",
    )
    assert capture["model"] == "gemma4:27b"
    assert capture["model_provider"] == "ollama"
    assert capture["base_url"] == "http://host:11434"
    assert "api_key" not in capture


def test_openai_maps_to_provider_and_key(capture) -> None:
    model_builder.build_chat_model(
        provider="openai", model_name="gpt-5", temperature=0.2, api_key="sk",
        allow_cloud=True,
    )
    assert capture["model_provider"] == "openai"
    assert capture["api_key"] == "sk"


def test_openai_sets_stream_usage(capture) -> None:
    model_builder.build_chat_model(
        provider="openai", model_name="gpt-5", temperature=0.1, api_key="sk",
        allow_cloud=True,
    )
    assert capture["stream_usage"] is True


def test_gemini_uses_google_genai_and_google_api_key(capture) -> None:
    model_builder.build_chat_model(
        provider="gemini", model_name="gemini-2.5", temperature=0.2, api_key="g",
        allow_cloud=True,
    )
    assert capture["model_provider"] == "google_genai"
    assert capture["google_api_key"] == "g"


def test_azure_foundry_uses_workload_identity_and_no_api_key(monkeypatch) -> None:
    credential = object()
    token_provider = lambda: "mock-token"
    seen: dict = {}
    monkeypatch.setattr(model_builder, "WorkloadIdentityCredential", lambda: credential)

    def fake_bearer_provider(actual_credential, scope):
        seen["credential"] = actual_credential
        seen["scope"] = scope
        return token_provider

    monkeypatch.setattr(model_builder, "get_bearer_token_provider", fake_bearer_provider)
    monkeypatch.setattr(
        model_builder,
        "ChatOpenAI",
        lambda **kwargs: seen.update(kwargs) or object(),
    )

    model_builder.build_chat_model(
        provider="azure_foundry",
        model_name="test-deployment",
        temperature=0.1,
        base_url="https://foundry.example/",
        request_timeout_seconds=45,
        allow_cloud=True,
    )

    assert seen["credential"] is credential
    assert seen["scope"] == "https://cognitiveservices.azure.com/.default"
    assert seen["base_url"] == "https://foundry.example/openai/v1/"
    assert seen["model"] == "test-deployment"
    assert seen["api_key"]() == "mock-token"
    assert seen["timeout"] == 45
    assert seen["max_retries"] == 0
    assert "temperature" not in seen
    assert "api_version" not in seen


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("https://acct.openai.azure.com", "https://acct.openai.azure.com/openai/v1/"),
        ("https://acct.openai.azure.com/", "https://acct.openai.azure.com/openai/v1/"),
        ("https://acct.openai.azure.com/openai/v1", "https://acct.openai.azure.com/openai/v1/"),
        ("https://acct.openai.azure.com/openai/v1/", "https://acct.openai.azure.com/openai/v1/"),
    ],
)
def test_azure_foundry_v1_base_url(endpoint: str, expected: str) -> None:
    assert model_builder._azure_foundry_v1_base_url(endpoint) == expected


@pytest.mark.parametrize(
    ("reasoning", "expected"),
    [(None, "none"), ("off", "none"), ("low", "low"), ("high", "high")],
)
def test_azure_foundry_reasoning_effort_is_always_explicit(
    monkeypatch, reasoning, expected
) -> None:
    seen: dict = {}
    monkeypatch.setattr(model_builder, "WorkloadIdentityCredential", object)
    monkeypatch.setattr(model_builder, "get_bearer_token_provider", lambda *_: lambda: "t")
    monkeypatch.setattr(model_builder, "ChatOpenAI", lambda **kwargs: seen.update(kwargs))

    model_builder.build_chat_model(
        provider="azure_foundry",
        model_name="deployment",
        temperature=0.1,
        base_url="https://foundry.example/",
        reasoning=reasoning,
        allow_cloud=True,
    )

    assert seen["reasoning_effort"] == expected


def test_azure_foundry_constructs_with_installed_langchain_openai(monkeypatch) -> None:
    monkeypatch.setattr(model_builder, "WorkloadIdentityCredential", object)
    monkeypatch.setattr(
        model_builder,
        "get_bearer_token_provider",
        lambda *_: lambda: "mock-token",
    )

    model = model_builder.build_chat_model(
        provider="azure_foundry",
        model_name="test-deployment",
        temperature=0.1,
        base_url="https://foundry.example/",
        request_timeout_seconds=45,
        allow_cloud=True,
    )

    assert isinstance(model, model_builder.ChatOpenAI)
    assert str(model.root_client.base_url) == "https://foundry.example/openai/v1/"
    assert model.model_name == "test-deployment"
    assert model.request_timeout == 45
    assert model.max_retries == 0


def test_azure_foundry_wire_request_is_versionless_v1_with_bearer_and_tools(monkeypatch) -> None:
    import json

    import httpx

    monkeypatch.setattr(model_builder, "WorkloadIdentityCredential", object)
    monkeypatch.setattr(
        model_builder, "get_bearer_token_provider", lambda *_: lambda: "mock-token"
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 0,
                "model": "test-deployment",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "ok"},
                    }
                ],
            },
        )

    real_chat_openai = model_builder.ChatOpenAI
    monkeypatch.setattr(
        model_builder,
        "ChatOpenAI",
        lambda **kw: real_chat_openai(
            **kw, http_client=httpx.Client(transport=httpx.MockTransport(handler))
        ),
    )
    model = model_builder.build_chat_model(
        provider="azure_foundry",
        model_name="test-deployment",
        temperature=0.1,
        base_url="https://acct.openai.azure.com/",
        allow_cloud=True,
    )

    def lookup(term: str) -> str:
        """Look something up."""
        return term

    model.bind_tools([lookup]).invoke("hi")

    request = seen[0]
    body = json.loads(request.content)
    assert str(request.url) == "https://acct.openai.azure.com/openai/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer mock-token"
    assert "api-key" not in request.headers
    assert body["model"] == "test-deployment"
    assert body["reasoning_effort"] == "none"
    assert "temperature" not in body
    assert body["tools"]


def test_azure_foundry_sanitizes_credential_initialization_failure(monkeypatch) -> None:
    from domain.exceptions import LLMAuthError

    def unavailable():
        raise ClientAuthenticationError(message="private identity detail")

    monkeypatch.setattr(model_builder, "WorkloadIdentityCredential", unavailable)

    with pytest.raises(LLMAuthError, match="could not be initialized") as error:
        model_builder.build_chat_model(
            provider="azure_foundry",
            model_name="deployment",
            temperature=0.1,
            base_url="https://foundry.example/",
            allow_cloud=True,
        )
    assert "private identity detail" not in str(error.value)


def test_azure_foundry_sanitizes_token_acquisition_failure(monkeypatch) -> None:
    from domain.exceptions import LLMAuthError

    def unavailable():
        raise ClientAuthenticationError(message="private identity detail")

    monkeypatch.setattr(model_builder, "WorkloadIdentityCredential", object)
    monkeypatch.setattr(model_builder, "get_bearer_token_provider", lambda *_: unavailable)
    monkeypatch.setattr(model_builder, "ChatOpenAI", lambda **kwargs: kwargs)

    model = model_builder.build_chat_model(
        provider="azure_foundry",
        model_name="deployment",
        temperature=0.1,
        base_url="https://foundry.example/",
        allow_cloud=True,
    )
    with pytest.raises(LLMAuthError, match="token acquisition failed") as error:
        model["api_key"]()
    assert "private identity detail" not in str(error.value)


def test_azure_foundry_requires_endpoint(capture) -> None:
    from domain.exceptions import LLMNotConfiguredError

    with pytest.raises(LLMNotConfiguredError, match="AZURE_FOUNDRY_ENDPOINT"):
        model_builder.build_chat_model(
            provider="azure_foundry",
            model_name="deployment",
            temperature=0.1,
            allow_cloud=True,
        )
    assert capture == {}


def test_azure_foundry_rejects_non_https_or_credential_endpoints(capture) -> None:
    for endpoint in (
        "http://foundry.example/",
        "https://user:password@foundry.example/",
        "https://foundry.example/?token=secret",
    ):
        with pytest.raises(ValueError, match="HTTPS URL"):
            model_builder.build_chat_model(
                provider="azure_foundry",
                model_name="deployment",
                temperature=0.1,
                base_url=endpoint,
                allow_cloud=True,
            )
    assert capture == {}


def test_azure_foundry_rejects_api_key_auth(capture) -> None:
    with pytest.raises(ValueError, match="Workload Identity"):
        model_builder.build_chat_model(
            provider="azure_foundry",
            model_name="deployment",
            temperature=0.1,
            api_key="must-not-be-used",
            base_url="https://foundry.example/",
            allow_cloud=True,
        )
    assert capture == {}


def test_anthropic_reasoning_enables_thinking_and_forces_temp(capture) -> None:
    model_builder.build_chat_model(
        provider="anthropic", model_name="claude-sonnet-4-6", temperature=0.1,
        api_key="k", reasoning="high", allow_cloud=True,
    )
    assert capture["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert capture["temperature"] == 1.0


def test_cloud_guard_refuses_when_disabled(capture) -> None:
    with pytest.raises(ValueError, match="disabled"):
        model_builder.build_chat_model(
            provider="anthropic", model_name="claude", temperature=0.1,
            api_key="k", allow_cloud=False,
        )


def test_ollama_allowed_when_cloud_disabled(capture) -> None:
    model_builder.build_chat_model(
        provider="ollama", model_name="gemma4:27b", temperature=0.1,
        allow_cloud=False,
    )
    assert capture["model_provider"] == "ollama"


def test_cloud_refused_by_default(capture) -> None:
    # allow_cloud defaults to False (fail-closed) — a forgotten flag must not
    # let a cloud provider through.
    with pytest.raises(ValueError, match="disabled"):
        model_builder.build_chat_model(
            provider="anthropic", model_name="claude", temperature=0.1, api_key="k",
        )


def test_cloud_requires_api_key(capture) -> None:
    from domain.exceptions import LLMNotConfiguredError

    with pytest.raises(LLMNotConfiguredError):
        model_builder.build_chat_model(
            provider="openai", model_name="gpt-5", temperature=0.1, allow_cloud=True,
        )
    assert capture == {}  # never reached init_chat_model


def test_openai_forwards_base_url(capture) -> None:
    model_builder.build_chat_model(
        provider="openai", model_name="gpt-5", temperature=0.1, api_key="sk",
        base_url="https://openrouter.ai/api/v1", allow_cloud=True,
    )
    assert capture["base_url"] == "https://openrouter.ai/api/v1"


def test_gemini_forwards_base_url(capture) -> None:
    model_builder.build_chat_model(
        provider="gemini", model_name="g", temperature=0.1, api_key="g",
        base_url="https://proxy.example/v1", allow_cloud=True,
    )
    assert capture["base_url"] == "https://proxy.example/v1"


def test_cloud_without_base_url_omits_it(capture) -> None:
    model_builder.build_chat_model(
        provider="openai", model_name="gpt-5", temperature=0.1, api_key="sk", allow_cloud=True,
    )
    assert "base_url" not in capture


def test_unknown_provider_raises(capture) -> None:
    with pytest.raises(ValueError, match="Unsupported"):
        model_builder.build_chat_model(
            provider="grok", model_name="x", temperature=0.1,
        )


@pytest.mark.parametrize("env_var", ["OPENAI_BASE_URL", "OPENAI_API_BASE"])
def test_endpoint_host_resolves_the_env_redirect_the_sdk_would_take(env_var, monkeypatch) -> None:
    """No base_url for openai means the SDK reads the process env, so the build log
    must name the host we actually reach -- not nothing.
    """
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    assert model_builder._endpoint_host("openai", None) is None

    monkeypatch.setenv(env_var, "https://openrouter.ai/api/v1")
    assert model_builder._endpoint_host("openai", None) == "openrouter.ai"
    # An explicit base_url wins, and the env never leaks into another provider.
    assert model_builder._endpoint_host("openai", "https://gw.internal/v1") == "gw.internal"
    assert model_builder._endpoint_host("anthropic", None) is None


def test_endpoint_host_logs_no_credentials(monkeypatch) -> None:
    """Host only -- a base URL can carry a key in userinfo or the query string."""
    monkeypatch.setenv("OPENAI_BASE_URL", "https://user:sk-secret@gw.example/v1?token=sk-abc")
    assert model_builder._endpoint_host("openai", None) == "gw.example"
