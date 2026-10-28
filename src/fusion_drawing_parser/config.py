import logging
import os
from pathlib import Path

import yaml
from fusion_core.config import client_key, load_api_key, service_data_dir, service_port
from pydantic import BaseModel, Field, field_validator, model_validator

logger = logging.getLogger(__name__)

CONFIG_ENV = "FUSION_DRAWING_PARSER_CONFIG"
FORBIDDEN_MLX_PORT = 11434


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=11491, ge=1024, le=65535)


class GatewayConfig(BaseModel):
    base_url: str = "http://127.0.0.1:11432"

    @field_validator("base_url")
    @classmethod
    def reject_direct_mlx(cls, v: str) -> str:
        if f":{FORBIDDEN_MLX_PORT}" in v:
            raise ValueError("gateway.base_url must point at fusion-gateway (:11432), never fusion-mlx (:11434)")
        return v.rstrip("/")


class IdentityConfig(BaseModel):
    url: str = "http://127.0.0.1:11470"


class OcrConfig(BaseModel):
    model: str = "Qwen2.5-VL-7B-Instruct-4bit"
    conf_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    cloud_fallback: bool = False
    cloud_model: str = ""  # gateway-visible cloud model name; required when cloud_fallback=true
    cold_start_deadline_s: float = Field(default=300.0, gt=0.0)


class RenderConfig(BaseModel):
    dpi: int = Field(default=200, ge=72, le=600)
    max_pixels: int = Field(default=16_000_000, gt=0)
    mem_limit_gb: float = Field(default=8.0, gt=0.0)


class SliceConfig(BaseModel):
    px: int = Field(default=2048, ge=256)
    overlap_pct: int = Field(default=15, ge=0, le=50)


class WorkerConfig(BaseModel):
    concurrency: int = Field(default=2, ge=1, le=16)


class TaskConfig(BaseModel):
    ttl_days: int = Field(default=7, ge=1)


class CallbackConfig(BaseModel):
    key: str = ""
    max_retries: int = Field(default=5, ge=0)
    allowed_networks: list[str] = Field(
        default_factory=lambda: ["127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    )


class QaConfig(BaseModel):
    sample_size: int = Field(default=3, ge=0)
    consistency_floor: float = Field(default=0.7, ge=0.0, le=1.0)


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    data_dir: Path = Path("~/.fusion-drawing-parser").expanduser()
    allowed_input_dirs: list[Path] = Field(default_factory=list)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    ocr: OcrConfig = Field(default_factory=OcrConfig)
    render: RenderConfig = Field(default_factory=RenderConfig)
    slice: SliceConfig = Field(default_factory=SliceConfig)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    task: TaskConfig = Field(default_factory=TaskConfig)
    callback: CallbackConfig = Field(default_factory=CallbackConfig)
    qa: QaConfig = Field(default_factory=QaConfig)
    prompts_dir: str = ""
    api_key: str = ""

    @model_validator(mode="after")
    def expand_paths(self) -> "AppConfig":
        self.data_dir = Path(self.data_dir).expanduser()
        self.allowed_input_dirs = [Path(p).expanduser() for p in self.allowed_input_dirs]
        return self

    @model_validator(mode="after")
    def resolve_prompts(self) -> "AppConfig":
        if not self.prompts_dir:
            builtin = Path(__file__).parent / "prompts"
            self.prompts_dir = str(builtin)
        return self


def load_config(path: str | Path | None = None) -> AppConfig:
    if path is None:
        path = os.environ.get(CONFIG_ENV, "")
    raw: dict = {}
    if path and Path(path).is_file():
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        logger.info("config loaded from %s", path)
    else:
        logger.info("no config file found, using defaults")
    cfg = AppConfig(**raw)
    # single-point resolution (fusion_core.config, config-conventions §1/§2 — #4):
    # env FUSION_DRAWING_PARSER_PORT / FUSION_DRAWING_PARSER_DATA_DIR / FUSION_CLIENT_KEY
    cfg.server.port = service_port("drawing-parser", default=cfg.server.port)
    cfg.data_dir = service_data_dir("drawing-parser", default=cfg.data_dir)
    cfg.callback.key = client_key() or cfg.callback.key
    try:
        cfg.api_key = load_api_key("fusion-drawing-parser")
    except KeyError:
        logger.warning("FUSION_DRAWING_PARSER_API_KEY not set, gateway calls will be unauthenticated")
    return cfg
