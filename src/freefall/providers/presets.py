"""Canonical provider definitions for configuration and HTTP clients."""
from dataclasses import dataclass
from typing import Literal

import httpx


@dataclass(frozen=True)
class VendorPreset:
    id: str
    label: str
    protocol: Literal["openai-compatible", "openai-responses", "anthropic", "gemini", "chatgpt"]
    default_base_url: str
    default_model: str
    vision_model: str | None
    env_var: str | None
    supports_images: bool
    requires_key: bool = True
    direct_no_proxy: bool = False
    aliases: tuple[str, ...] = ()


PRESETS: tuple[VendorPreset, ...] = (
    VendorPreset("openai", "OpenAI", "openai-responses", "https://api.openai.com/v1",
                 "gpt-5.4-mini", "gpt-5.4-mini", "OPENAI_API_KEY", True, aliases=("openai-responses",)),
    VendorPreset("anthropic", "Anthropic (Claude)", "anthropic", "https://api.anthropic.com/v1",
                 "claude-haiku-5-5", "claude-haiku-5-5", "ANTHROPIC_API_KEY", True, aliases=("claude",)),
    VendorPreset("gemini", "Google Gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta",
                 "gemini-3.1-flash-lite", "gemini-3.1-flash-lite", "GEMINI_API_KEY", True, aliases=("google",)),
    VendorPreset("deepseek", "DeepSeek", "openai-compatible", "https://api.deepseek.com/v1",
                 "deepseek-chat", "deepseek-flash", "DEEPSEEK_API_KEY", True, direct_no_proxy=True),
    VendorPreset("openrouter", "OpenRouter", "openai-compatible", "https://openrouter.ai/api/v1",
                 "google/gemini-3.1-flash-lite", "google/gemini-3.1-flash-lite", "OPENROUTER_API_KEY", True),
    VendorPreset("dashscope", "通义千问 (DashScope)", "openai-compatible",
                 "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-flash", "qwen3-vl-plus",
                 "DASHSCOPE_API_KEY", True, direct_no_proxy=True, aliases=("qwen", "aliyun")),
    VendorPreset("zhipu", "智谱 GLM", "openai-compatible", "https://open.bigmodel.cn/api/paas/v4",
                 "glm-5.3-flashx", "glm-5.3-flashx", "ZHIPUAI_API_KEY", True, direct_no_proxy=True,
                 aliases=("glm", "bigmodel")),
    VendorPreset("moonshot", "Moonshot (Kimi)", "openai-compatible", "https://api.moonshot.cn/v1",
                 "kimi-k3.1-pro-highspeed", "kimi-k3.1-pro-highspeed", "MOONSHOT_API_KEY", True,
                 direct_no_proxy=True, aliases=("kimi",)),
    VendorPreset("volcengine", "豆包 (火山方舟)", "openai-compatible", "https://ark.cn-beijing.volces.com/api/v3",
                 "doubao-seed-2-0-lite-260215", "doubao-seed-2-0-lite-260215", "ARK_API_KEY", True,
                 direct_no_proxy=True, aliases=("doubao", "ark")),
    VendorPreset("minimax", "MiniMax", "openai-compatible", "https://api.minimax.cn/v1",
                 "MiniMax-M3.1-Flash", "MiniMax-M3.1-Flash", "MINIMAX_API_KEY", True, direct_no_proxy=True),
    VendorPreset("siliconflow", "硅基流动 (SiliconFlow)", "openai-compatible", "https://api.siliconflow.cn/v1",
                 "Qwen/Qwen3-VL-8B-Instruct", "Qwen/Qwen3-VL-8B-Instruct", "SILICONFLOW_API_KEY", True,
                 direct_no_proxy=True, aliases=("sf",)),
    VendorPreset("groq", "Groq", "openai-compatible", "https://api.groq.com/openai/v1",
                 "openai/gpt-oss-20b", "qwen/qwen3.8-27b", "GROQ_API_KEY", True),
    VendorPreset("xai", "xAI (Grok)", "openai-compatible", "https://api.x.ai/v1",
                 "grok-4.3", "grok-4.3", "XAI_API_KEY", True, aliases=("grok",)),
    VendorPreset("mistral", "Mistral", "openai-compatible", "https://api.mistral.ai/v1",
                 "mistral-small-latest", "mistral-small-latest", "MISTRAL_API_KEY", True),
    VendorPreset("ollama", "Ollama (本地)", "openai-compatible", "http://localhost:11434/v1",
                 "qwen3:4b", "qwen3-vl:4b", None, True, requires_key=False, direct_no_proxy=True),
    VendorPreset("lmstudio", "LM Studio (本地)", "openai-compatible", "http://localhost:1234/v1",
                 "local-model", "local-model", "LM_API_TOKEN", True, requires_key=False, direct_no_proxy=True),
    VendorPreset("vllm", "vLLM (本地)", "openai-compatible", "http://localhost:8000/v1",
                 "local-model", "local-model", "VLLM_API_KEY", True, requires_key=False, direct_no_proxy=True),
    VendorPreset("custom", "自定义 OpenAI 兼容", "openai-compatible", "http://localhost:8000/v1",
                 "gpt-5.4-mini", None, "OPENAI_COMPATIBLE_API_KEY", True, requires_key=False,
                 aliases=("openai-compatible",)),
    VendorPreset("chatgpt", "ChatGPT / Codex CLI (可选)", "chatgpt", "", "default", "default",
                 None, True, requires_key=False, aliases=("codex",)),
)
_BY_NAME = {name: p for p in PRESETS for name in (p.id, *p.aliases)}
_DIRECT = frozenset(httpx.URL(p.default_base_url).host.lower() for p in PRESETS
                    if p.direct_no_proxy and p.default_base_url)


def list_presets(*, include_chatgpt: bool = True) -> tuple[VendorPreset, ...]:
    return PRESETS if include_chatgpt else tuple(p for p in PRESETS if p.id != "chatgpt")


def resolve_preset(vendor_or_alias: str) -> VendorPreset | None:
    return _BY_NAME.get(vendor_or_alias.strip().lower())


def canonical_vendor(vendor_or_alias: str) -> str:
    preset = resolve_preset(vendor_or_alias)
    return preset.id if preset else vendor_or_alias.lower()


def resolve_spec(spec: str, *, vision: bool = False) -> tuple[VendorPreset, str]:
    name, _, model = spec.partition(":")
    preset = resolve_preset(name)
    if not preset:
        raise ValueError(f"unknown vendor {name!r}")
    return preset, model.strip() or (preset.vision_model if vision else None) or preset.default_model


def direct_no_proxy_hosts() -> frozenset[str]:
    return _DIRECT
