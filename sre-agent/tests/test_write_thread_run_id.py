from pathlib import Path

import server_simple


def test_write_thread_run_id_overwrites(tmp_path: Path):
    workspace = tmp_path / "thread-a"
    server_simple.write_thread_run_id(workspace, "run-old")
    server_simple.write_thread_run_id(workspace, "run-new")
    path = workspace / server_simple.RUN_ID_FILENAME
    assert path.read_text(encoding="utf-8") == "run-new"


def test_write_thread_run_id_skips_blank(tmp_path: Path):
    server_simple.write_thread_run_id(tmp_path / "thread-a", "")
    assert not (tmp_path / "thread-a").exists()
