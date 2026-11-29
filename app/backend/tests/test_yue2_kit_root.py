"""yue2 resolves --vae=standard/legacy against $YUE2_KIT/models.

Without YUE2_KIT it looks beside the installed package (venv/lib/pythonX.Y on
Linux and macOS), finds nothing, falls back to the Hugging Face repo id and
fails in offline mode - every render and every diagnostics run with the
default decoder setting broke that way.
"""
from __future__ import annotations

from pathlib import Path

from songforge.runners.yue2 import Yue2CliRunner, Yue2Config


def _runner(model_path: str) -> Yue2CliRunner:
    return Yue2CliRunner(Yue2Config(
        memory_efficient_attention=False, executable="yue2", model_path=model_path,
        vae_path="standard",
    ))


def test_kit_root_is_the_folder_holding_models(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("YUE2_KIT", raising=False)
    (tmp_path / "models" / "YuE2-3B").mkdir(parents=True)
    (tmp_path / "models" / "YuE2-Vae").mkdir()
    env = _runner(str(tmp_path / "models" / "YuE2-3B"))._environment()
    assert Path(env["YUE2_KIT"]) == tmp_path


def test_an_explicit_yue2_kit_is_kept(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("YUE2_KIT", "/somewhere/else")
    (tmp_path / "models" / "YuE2-3B").mkdir(parents=True)
    env = _runner(str(tmp_path / "models" / "YuE2-3B"))._environment()
    assert env["YUE2_KIT"] == "/somewhere/else"


def test_falls_back_to_the_runtime_folder(runtime_dir: Path, monkeypatch) -> None:
    monkeypatch.delenv("YUE2_KIT", raising=False)
    (runtime_dir / "models").mkdir(parents=True, exist_ok=True)
    env = _runner("/elsewhere/weights/YuE2-3B")._environment()
    assert Path(env["YUE2_KIT"]) == runtime_dir
