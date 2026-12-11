"""Tests unitaris per al hook local oportunista cap a PreddicionsLliga."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from storage import local_prediccions_hook as hook


def test_hook_ignores_non_winamax_and_failed_runs(tmp_path, monkeypatch) -> None:
    fake_db = tmp_path / "surebetmonitor.db"
    fake_db.write_bytes(b"sqlite")
    pred_dir = tmp_path / "PreddicionsLliga"
    (pred_dir / "scripts").mkdir(parents=True)
    (pred_dir / "web" / "data").mkdir(parents=True)
    (pred_dir / "scripts" / "refresh_winamax_quotes.py").write_text("# stub\n", encoding="utf-8")
    (pred_dir / "web" / "data" / "data.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("PREDICCIONS_LLIGA_DIR", str(pred_dir))

    with patch("storage.local_prediccions_hook.subprocess.Popen") as popen:
        assert hook.trigger_local_prediccions_winamax_refresh(fake_db, bookmaker="betway", status="ok", allow_in_tests=True) is False
        assert hook.trigger_local_prediccions_winamax_refresh(fake_db, bookmaker="winamax", status="blocked", allow_in_tests=True) is False
        popen.assert_not_called()


def test_hook_triggers_persist_local_refresh_on_winamax_ok(tmp_path, monkeypatch) -> None:
    fake_db = tmp_path / "surebetmonitor.db"
    fake_db.write_bytes(b"sqlite")
    pred_dir = tmp_path / "PreddicionsLliga"
    (pred_dir / "scripts").mkdir(parents=True)
    (pred_dir / "web" / "data").mkdir(parents=True)
    (pred_dir / "scripts" / "refresh_winamax_quotes.py").write_text("# stub\n", encoding="utf-8")
    (pred_dir / "web" / "data" / "data.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("PREDICCIONS_LLIGA_DIR", str(pred_dir))
    monkeypatch.setattr(hook, "_ACTIVE_PROC", None)

    fake_proc = MagicMock()
    fake_proc.poll.return_value = 0
    with patch("storage.local_prediccions_hook.subprocess.Popen", return_value=fake_proc) as popen:
        triggered = hook.trigger_local_prediccions_winamax_refresh(
            fake_db, bookmaker="winamax", status="ok", wait_seconds=5.0, allow_in_tests=True
        )

    assert triggered is True
    popen.assert_called_once()
    cmd = popen.call_args.args[0]
    assert "--persist-local" in cmd
    assert "--surebet-db" in cmd
    assert str(fake_db.resolve()) in cmd
    fake_proc.wait.assert_called_once_with(timeout=5.0)
