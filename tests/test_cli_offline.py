import json
from pathlib import Path

from typer.testing import CliRunner

from autorefactor.cli import app


def test_offline_analyze_overrides_cloud_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AUTOREFACTOR_CHAT_BACKEND", "http")
    monkeypatch.setenv("AUTOREFACTOR_EMBED_BACKEND", "http")
    monkeypatch.setenv("AUTOREFACTOR_PROFILE", "full")
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    out = tmp_path / "run"
    result = CliRunner().invoke(app, ["analyze", "-w", str(workspace), "-o", str(out), "--offline"])
    assert result.exit_code == 0, result.output
    metrics = json.loads((out / "report/metrics.json").read_text())
    runtime = metrics["pipeline"]["runtime"]
    assert runtime["chat_backend"] == "agent"
    assert runtime["embed_backend"] == "none"
    assert runtime["profile"] == "light"
    assert (out / "queue/changesets.json").is_file()
