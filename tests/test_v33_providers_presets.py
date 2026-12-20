import pytest

from freefall import config
from freefall.config import Config, load_config, save_user_config
from freefall.providers import VENDORS, _http, get_provider
from freefall.providers.presets import (
    PRESETS, canonical_vendor, direct_no_proxy_hosts, list_presets, resolve_preset, resolve_spec,
)


def test_registry():
    assert list_presets() == PRESETS
    assert [p.id for p in list_presets(include_chatgpt=False)] == (
        "openai anthropic gemini deepseek openrouter dashscope zhipu moonshot volcengine minimax "
        "siliconflow groq xai mistral ollama lmstudio vllm custom".split()
    )
    assert len(PRESETS) == 19 and PRESETS[-1].id == "chatgpt"
    for p in PRESETS:
        assert resolve_spec(p.id) == (p, p.default_model)
        assert resolve_spec(p.id + ":", vision=True) == (p, p.vision_model or p.default_model)
        for alias in p.aliases:
            assert resolve_preset(alias.upper()) == p
            assert VENDORS[alias] == VENDORS[p.id]
    assert [canonical_vendor(n) for n in "qwen glm kimi doubao grok sf claude google openai-compatible".split()] == (
        "dashscope zhipu moonshot volcengine xai siliconflow anthropic gemini custom".split()
    )
    assert resolve_spec("ollama:model:7b")[1] == "model:7b"
    assert canonical_vendor("Unknown") == "unknown"
    with pytest.raises(ValueError):
        resolve_spec("unknown")


def test_proxy(monkeypatch):
    assert direct_no_proxy_hosts() == frozenset(
        "api.deepseek.com dashscope.aliyuncs.com open.bigmodel.cn api.moonshot.cn "
        "ark.cn-beijing.volces.com api.minimaxi.com api.siliconflow.cn localhost".split()
    )
    monkeypatch.delenv("FREEFALL_RESPECT_PROXY", raising=False)
    monkeypatch.setenv("FREEFALL_DEEPSEEK_USE_PROXY", "yes")
    assert not _http._bypass_proxy("https://api.deepseek.com")
    assert _http._bypass_proxy("https://open.bigmodel.cn")
    monkeypatch.setenv("FREEFALL_RESPECT_PROXY", "TRUE")
    assert not _http._bypass_proxy("https://open.bigmodel.cn")
    assert _http._bypass_proxy("http://[::1]")


@pytest.mark.parametrize("spec", ["dashscope:qwen-plus", "zhipu:glm-4-flash", "moonshot:moonshot-v1-8k",
                                  "groq:llama", "custom:test", "qwen:test"])
def test_compatible(monkeypatch, spec):
    p, model = resolve_spec(spec)
    monkeypatch.setenv(p.env_var, "dummy-credential")
    provider = get_provider(spec)
    assert provider.model == model
    assert provider.base_url == p.default_base_url
    assert provider.headers()["authorization"] == "Bearer dummy-credential"


def test_overrides(monkeypatch):
    cfg = Config()
    cfg.base_urls.update({"openai-compatible": "https://example.org", "qwen": "https://example.net"})
    assert cfg.base_url("custom") == "https://example.org"
    assert get_provider("qwen:x", cfg).base_url == "https://example.net"
    cfg.set_key_env("qwen", "TEST_ALIAS")
    monkeypatch.setenv("TEST_ALIAS", "alias-secret")
    assert cfg.api_key("qwen") == "alias-secret"
    assert cfg.api_key_source("qwen") == "TEST_ALIAS"


def test_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    fields = ["planner_provider", "vision_provider", "chat_provider", "mcp_default_mode"]
    for name in fields:
        monkeypatch.delenv("FREEFALL_" + name.upper(), raising=False)
    config.CWD_CONFIG.write_text("".join(f'{k} = "live"\n' for k in fields), encoding="utf-8")
    cfg = load_config()
    assert [getattr(cfg, k) for k in fields] == ["", "", "", "dry-run"]
    path = tmp_path / "user.toml"
    path.write_text('fps = 3\n[keys]\nopenai = "MY_ENV"\n[base_urls]\ngroq = "https://example.org"\n',
                    encoding="utf-8")
    save_user_config({"planner_provider": "qwen:中文", "mcp_default_mode": "guide",
                      "base_urls": {"custom": "http://localhost:8000"}}, path)
    cfg = load_config(path)
    assert cfg.fps == 3 and cfg.planner_provider == "qwen:中文" and cfg.mcp_default_mode == "guide"
    assert cfg.key_envs["openai"][0] == "MY_ENV" and cfg.base_urls["groq"] == "https://example.org"
    for update in ({"mcp_default_mode": "act"}, {"keys": {"x": "plaintext"}}, {"api_key": "plaintext"}):
        with pytest.raises(ValueError):
            save_user_config(update, path)
    assert "plaintext" not in path.read_text(encoding="utf-8")
