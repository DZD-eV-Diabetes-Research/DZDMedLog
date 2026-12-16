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


def runtime_import_statements(module: ast.Module) -> Iterator[ast.AST]:
    """Import statements that run at runtime: an import only for type hints
    (`if TYPE_CHECKING:`) creates no dependency of the running code."""

    def is_type_checking_block(node: ast.AST) -> bool:
        return isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test)

    pending: List[ast.AST] = [module]
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        for child in ast.iter_child_nodes(node):
            if not is_type_checking_block(child):
                pending.append(child)


def imported_names(node: ast.AST) -> List[str]:
    if isinstance(node, ast.ImportFrom):
        return [node.module or ""]
    return [alias.name for alias in node.names]


def test_database_layer_does_not_call_up_into_the_access_layer():
    upward_imports: List[str] = []
    for path, module in parsed_modules_of_layer("db"):
        for node in runtime_import_statements(module):
            for name in imported_names(node):
                if name == "medlogserver.access" or name.startswith("medlogserver.access."):
                    upward_imports.append(f"{describe(path, node)} {name}")
    assert upward_imports == [], (
        "db/ sits below access/. Call the access code from the caller above both "
        f"(for startup steps: medlogserver/startup.py): {upward_imports}"
    )
