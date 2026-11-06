from __future__ import annotations

from pathlib import Path
from typing import Protocol

from autorefactor.config import MAX_SOURCE_CHARS
from autorefactor.models import CodeSpan, CodeUnit, UnitKind, content_hash, unit_id
from autorefactor.workspace_sync import list_workspace_files


def truncate(text: str, limit: int = MAX_SOURCE_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n/* ... truncated ... */"


def make_unit(
    *,
    repo: str,
    path: str,
    qualified_name: str,
    kind: UnitKind,
    language: str,
    snippet: str,
    parent_id: str | None = None,
    start_line: int = 0,
    end_line: int = 0,
    start_byte: int = 0,
    end_byte: int = 0,
    role: str = "",
) -> CodeUnit:
    snippet = truncate(snippet)
    return CodeUnit(
        id=unit_id(repo, path, kind.value, qualified_name, content_hash(snippet)),
        repo=repo,
        path=path,
        qualified_name=qualified_name,
        kind=kind,
        language=language,
        source_snippet=snippet,
        content_hash=content_hash(snippet),
        parent_id=parent_id,
        role=role,
        span=CodeSpan(
            start_line=start_line,
            end_line=end_line,
            start_byte=start_byte,
            end_byte=end_byte,
        ),
    )


def iter_source_files(repo_path: Path, suffixes: tuple[str, ...]) -> list[Path]:
    return [
        repo_path / rel
        for rel in list_workspace_files(repo_path)
        if Path(rel).suffix.lower() in suffixes
    ]


class LanguageExtractor(Protocol):
    language: str
    suffixes: tuple[str, ...]

    def extract(self, repo_name: str, repo_path: Path) -> list[CodeUnit]:
        ...
