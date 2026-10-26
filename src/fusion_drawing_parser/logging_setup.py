import logging

from fusion_core.logging import setup_logging as core_setup_logging

from fusion_drawing_parser.config import AppConfig


def setup_logging(cfg: AppConfig) -> logging.Logger:
    log_file = cfg.data_dir / "logs" / "fusion-drawing-parser.log"
    return core_setup_logging(
        "fusion-drawing-parser",
        level="INFO",
        json_format=True,
        log_file=log_file,
    )
