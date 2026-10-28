import pytest

from fusion_drawing_parser.config import load_config


def test_env_overrides_via_single_point(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_DRAWING_PARSER_PORT", "12345")
    monkeypatch.setenv("FUSION_DRAWING_PARSER_DATA_DIR", str(tmp_path / "dd"))
    monkeypatch.setenv("FUSION_CLIENT_KEY", "ck-single-point")
    cfg = load_config()
    assert cfg.server.port == 12345
    assert cfg.data_dir == tmp_path / "dd"
    assert cfg.callback.key == "ck-single-point"


def test_client_key_beats_config_file(tmp_path, monkeypatch):
    monkeypatch.delenv("FUSION_CLIENT_KEY", raising=False)
    monkeypatch.delenv("FUSION_MLX_API_KEY", raising=False)
    monkeypatch.delenv("MLX_API_KEY", raising=False)
    monkeypatch.delenv("FUSION_DRAWING_PARSER_API_KEY", raising=False)
    cfg_file = tmp_path / "c.yaml"
    cfg_file.write_text("callback:\n  key: from-file\n")
    monkeypatch.setenv("FUSION_DRAWING_PARSER_CONFIG", str(cfg_file))
    cfg = load_config()
    assert cfg.callback.key == "from-file"
    monkeypatch.setenv("FUSION_CLIENT_KEY", "ck-env-wins")
    cfg = load_config()
    assert cfg.callback.key == "ck-env-wins"


def test_bad_port_env_fails_visibly(monkeypatch):
    monkeypatch.setenv("FUSION_DRAWING_PARSER_PORT", "not-a-port")
    with pytest.raises(ValueError, match="FUSION_DRAWING_PARSER_PORT"):
        load_config()


def test_proc_title_dependency_available():
    import setproctitle

    assert setproctitle.getproctitle()
