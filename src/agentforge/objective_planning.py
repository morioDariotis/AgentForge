"""Untrusted planning drafts and bounded repository context for AF08."""

import ast
import re
from pathlib import PurePosixPath
from typing import Annotated

from pydantic import Field

from .development_package import MAX_DOC, Check, GateInventory, TaskInputs, Title
from .gate_engine import redact
from .gate_spec import GateError, TrustedModel
from .prompt_builder import _sensitive

Text = Annotated[str, Field(min_length=1, max_length=MAX_DOC)]


class TaskDraft(TrustedModel):
    title: Title
    objective: Title
    writes: Annotated[tuple[str, ...], Field(min_length=1, max_length=24)]
    reads: tuple[str, ...] = ()
    acceptance: Annotated[tuple[Title, ...], Field(min_length=1, max_length=12)]
    instructions: Text


class ObjectiveDraft(TrustedModel):
    name: Title
    architecture: Text
    requirements: Text
    tasks: Annotated[tuple[TaskDraft, ...], Field(min_length=1, max_length=6)]


class FixtureDraft(TrustedModel):
    path: str
    contents: Annotated[str, Field(min_length=1, max_length=16_384)]


class VerificationDraft(TrustedModel):
    task_gates: Annotated[tuple[tuple[Check, ...], ...], Field(min_length=1, max_length=6)]
    final: Annotated[tuple[Check, ...], Field(min_length=1, max_length=6)]
    fixtures: Annotated[tuple[FixtureDraft, ...], Field(max_length=16)] = ()

    def materials(self, proposal):
        if len(self.task_gates) != len(proposal.tasks):
            raise GateError("Supply verification for every proposed task in order.")
        files = {}
        for fixture in self.fixtures:
            path = PurePosixPath(fixture.path)
            if (not fixture.path.startswith("verification/") or len(path.parts) != 2
                    or not path.name.endswith(".py") or fixture.path in files
                    or _sensitive(fixture.path) or redact(fixture.contents) != fixture.contents):
                raise GateError("Fixtures must be unique, bounded Python files under verification/.")
            files[fixture.path] = fixture.contents.encode()
        inventory = GateInventory(
            tasks={task.id: TaskInputs(reads=task.reads, gates=gates)
                   for task, gates in zip(proposal.tasks, self.task_gates, strict=True)},
            final=self.final,
        )
        files["gates.json"] = inventory.model_dump_json(indent=2).encode()
        return files


def context_text(path, data):
    if (_sensitive(path) or PurePosixPath(path).name.casefold() in
            ("opencode.json", "opencode.jsonc", ".gitattributes") or len(data) > 16_384
            or not path.endswith((".py", ".md"))):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        return None
    return text if "\0" not in text and redact(text) == text else None


def context_candidates(snapshot, objective):
    """Rank only safe, bounded tracked text; use Python's AST for symbols and imports."""
    words = set(re.findall(r"[a-z0-9]{3,}", objective.casefold()))
    ranked = []
    for path, data in snapshot.files.items():
        text = context_text(path, data)
        if text is None:
            continue
        symbols = []
        if path.endswith(".py"):
            try:
                for node in ast.parse(text).body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        symbols.append(node.name)
                    elif isinstance(node, (ast.Import, ast.ImportFrom)):
                        symbols.extend(alias.name for alias in node.names)
            except (SyntaxError, RecursionError):
                pass
        path_words = set(re.findall(r"[a-z0-9]{3,}", path.casefold()))
        symbol_words = {word for symbol in symbols for word in re.findall(r"[a-z0-9]{3,}", symbol.casefold())}
        score = 5 * len(words & path_words) + 3 * len(words & symbol_words)
        score += len(words & set(re.findall(r"[a-z0-9]{3,}", text.casefold())))
        ranked.append((score, path, tuple(symbols[:20]), len(data)))
    return tuple(sorted(ranked, key=lambda row: (-row[0], row[1]))[:40])


def test_inventory(snapshot):
    """Static discovery only. Actual pytest collection belongs to the isolated verifier."""
    discovered = []
    for path, data in snapshot.files.items():
        if (not PurePosixPath(path).name.startswith("test_") or not path.endswith(".py")
                or _sensitive(path) or len(data) > 16_384):
            continue
        try:
            text = data.decode("utf-8")
            if redact(text) != text:
                continue
            nodes = ast.parse(text).body
        except (UnicodeError, SyntaxError, RecursionError):
            continue
        names = [node.name for node in nodes if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")]
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                names.extend(f"{node.name}::{method.name}" for method in node.body
                             if isinstance(method, ast.FunctionDef) and method.name.startswith("test_"))
        if names:
            discovered.append((path, tuple(names)))
    return tuple(sorted(discovered)[:32])
