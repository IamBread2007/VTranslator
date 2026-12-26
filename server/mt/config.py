from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # extra="ignore": an older .env still carrying MT_TOKEN must not fail startup.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    # A text-only remote (llama.cpp GGUF) must not receive page images.
    llm_vision: bool = True
    # Optional JSON array of backup LlmOptions objects for .env-driven failover.
    llm_fallbacks_json: str = ""
    llm_strategy: Literal["failover", "round_robin"] = "failover"
    ocr_engine: str = "auto"  # auto | paddle | ppocrv6 | manga_ocr
    inpainter: str = "opencv"  # opencv | lama
    style_engine: str = "kmeans"  # kmeans | yuzu
    cache_dir: str = ".cache"
    llm_timeout_s: float = 90.0
    host: str = "127.0.0.1"
    port: int = 8765
    max_image_bytes: int = 25 * 1024 * 1024
    max_dimension: int = 20_000
    max_pixels: int = 30_000_000
