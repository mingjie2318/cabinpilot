"""配置加载：单一来源（config/default.yaml），任何模块都不写魔法数字。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[2]


class LLMConfig(BaseModel):
    provider: str = "mock"
    model: str = "mock-1"
    base_url: str | None = None
    api_key_env: str = "DEEPSEEK_API_KEY"
    temperature: float = 0.1
    max_tokens: int = 1024


class LocalLLMConfig(BaseModel):
    """端侧模型（llama.cpp server 也是 OpenAI-compatible，所以共用客户端）。"""

    enabled: bool = False
    provider: str = "mock"  # mock | openai
    base_url: str = "http://127.0.0.1:8080/v1"
    model: str = "qwen3-4b-instruct-q4_k_m"
    api_key_env: str = "LOCAL_API_KEY"
    timeout_s: float = 20.0
    script: Path = Path("config/mock/demo.yaml")


class RouterConfig(BaseModel):
    complex_min_chars: int = 16
    offline_cooldown_s: float = 30.0
    probe_ttl_s: float = 15.0


class RuntimeConfig(BaseModel):
    max_steps: int = 12
    max_tokens: int = 32000
    wall_clock_s: float = 60.0
    tool_timeout_s: float = 5.0
    confirm_risk: str = "L2"
    prompt_version: str = "p0"
    # --- 上下文 ---
    context_window_tokens: int = 8192
    context_compress_at: float = 0.7
    recent_messages: int = 8
    tool_result_max_chars: int = 2000
    artifacts_dir: Path = Path("artifacts")


class GatewayConfig(BaseModel):
    backend: Literal["mock", "unix"] = "mock"
    socket: str = "/tmp/cabinpilot.sock"
    timeout_s: float = 5.0


class TraceConfig(BaseModel):
    enabled: bool = True
    dir: Path = Path("traces")


class MockConfig(BaseModel):
    script: Path = Path("config/mock/demo.yaml")


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8000


class StorageConfig(BaseModel):
    enabled: bool = True
    path: Path = Path("data/cabinpilot.db")
    lease_ttl_s: float = 120.0


class Config(BaseModel):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    trace: TraceConfig = Field(default_factory=TraceConfig)
    mock: MockConfig = Field(default_factory=MockConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    local: LocalLLMConfig = Field(default_factory=LocalLLMConfig)
    router: RouterConfig = Field(default_factory=RouterConfig)

    @classmethod
    def load(cls, path: Path | str | None = None) -> Config:
        """从 YAML 读取配置；相对路径统一按仓库根目录解析。"""
        cfg_path = Path(path) if path else ROOT / "config" / "default.yaml"
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        cfg = cls.model_validate(raw)
        cfg.trace.dir = _resolve(cfg.trace.dir)
        cfg.mock.script = _resolve(cfg.mock.script)
        cfg.runtime.artifacts_dir = _resolve(cfg.runtime.artifacts_dir)
        cfg.storage.path = _resolve(cfg.storage.path)
        cfg.local.script = _resolve(cfg.local.script)
        return cfg


def _resolve(p: Path) -> Path:
    return p if p.is_absolute() else (ROOT / p)
