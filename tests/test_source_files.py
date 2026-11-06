import subprocess
from pathlib import Path

from autorefactor.extract.base import iter_source_files
from autorefactor.extract.cache import repo_fingerprint


def test_extraction_and_cache_follow_gitignore(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    source = tmp_path / "main.py"
    source.write_text("def main(): pass\n", encoding="utf-8")
    ignored = tmp_path / "ignored.py"
    ignored.write_text("def ignored(): pass\n", encoding="utf-8")
    generated = tmp_path / ".next" / "main.py"
    generated.parent.mkdir()
    generated.write_text("def generated(): pass\n", encoding="utf-8")
    assert iter_source_files(tmp_path, (".py",)) == [source]
    before = repo_fingerprint(tmp_path)
    ignored.write_text("changed ignored file\n", encoding="utf-8")
    generated.write_text("changed generated file\n", encoding="utf-8")
    assert repo_fingerprint(tmp_path) == before
    source.write_text("def main(): return 1\n", encoding="utf-8")
    assert repo_fingerprint(tmp_path) != before


def test_test_inventory_excludes_generated_and_ignored_tests(tmp_path: Path) -> None:
    from autorefactor.sensors.test_quality import _scan_repo_tests
    from autorefactor.testing.inventory import inventory_test_files

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("test_ignored.py\n", encoding="utf-8")
    for rel in ("test_main.py", "test_ignored.py", "node_modules/test_vendor.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    expected = f"{tmp_path.name}/test_main.py"
    assert inventory_test_files([tmp_path]) == [expected]
    assert [rel for rel, _ in _scan_repo_tests(tmp_path)] == [expected]


def test_freshness_ignores_gitignored_content(tmp_path: Path) -> None:
    from autorefactor.freshness import workspace_content_fingerprint

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("pass\n", encoding="utf-8")
    ignored = tmp_path / "ignored.py"
    ignored.write_text("before", encoding="utf-8")
    before = workspace_content_fingerprint(tmp_path)
    ignored.write_text("after", encoding="utf-8")
    assert workspace_content_fingerprint(tmp_path) == before
