"""The layer rules of AGENTS.md that can be checked in the source.

Each layer of `medlogserver/` only talks to the layers below it, and queries live in
`db/`. These checks read the source with `ast`; they need neither a database nor a server.
"""

import ast
from pathlib import Path
from typing import Iterator, List, Tuple

import pytest

import medlogserver

pytestmark = pytest.mark.no_live_server

SERVER_SOURCE = Path(medlogserver.__file__).parent

# Calls that send a statement to the database (SQLAlchemy connection/session and the
# SQLModel session). Building a statement with `select()` is not in this list: a model
# module may offer a reusable statement that a CRUD class runs.
QUERY_RUNNING_METHODS = {"execute", "exec", "scalar", "scalars"}


def parsed_modules_of_layer(layer_folder: str) -> Iterator[Tuple[Path, ast.Module]]:
    for path in sorted(Path(SERVER_SOURCE, layer_folder).rglob("*.py")):
        yield path, ast.parse(path.read_text(), filename=str(path))


def describe(path: Path, node: ast.AST) -> str:
    return f"{path.relative_to(SERVER_SOURCE)}:{node.lineno}"


def test_model_layer_runs_no_database_queries():
    query_calls: List[str] = []
    for path, module in parsed_modules_of_layer("model"):
        for node in ast.walk(module):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in QUERY_RUNNING_METHODS
            ):
                query_calls.append(f"{describe(path, node)} .{node.func.attr}()")
    assert query_calls == [], (
        "model/ holds tables, API models and pure validation. Move these queries into "
        f"a CRUD class in db/: {query_calls}"
    )
