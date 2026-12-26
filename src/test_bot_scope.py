"""Static guard: names used inside nested helpers in `_run` must resolve.

Run: `uv run python -m unittest discover -s src -p 'test_*.py'`

`_run` is hundreds of lines and its nested coroutines are started with
`asyncio.create_task`, so a name that does not exist there raises only when
the coroutine runs — and several of them catch broadly, which turns the
NameError into a silent no-op. That is exactly what happened to the
restart-recovery helper shipped in #9: it referenced `telegram_bot`, which
is a scheduler parameter and not a name in `_run`, so it ran a full agent
turn and then discarded the answer. Unit tests cannot see this; the import
succeeds and the function is unreachable from outside.
"""

import ast
import builtins
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent / "bot.py"

# Helpers nested in `_run` that are started as tasks, so their names are only
# resolved at runtime. Add to this list when another one is introduced.
GUARDED = (
    "_answer_what_the_restart_dropped",
    "_say",
    "_run_job",
    "_job_worker",
)


def _module_bindings(tree):
    bound = set(dir(builtins))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name):
                        bound.add(sub.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bound.add(node.target.id)
    return bound


def _bindings_in(func):
    bound = set()
    for sub in ast.walk(func):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
            bound.add(sub.id)
        elif isinstance(sub, ast.arg):
            bound.add(sub.arg)
        elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(sub.name)
        elif isinstance(sub, ast.ExceptHandler) and sub.name:
            bound.add(sub.name)
        elif isinstance(sub, (ast.Import, ast.ImportFrom)):
            for alias in sub.names:
                bound.add((alias.asname or alias.name).split(".")[0])
    return bound


class NestedHelperScopeTests(unittest.TestCase):
    def test_guarded_helpers_only_use_names_that_exist(self):
        tree = ast.parse(SRC.read_text())
        run = next(
            n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "_run"
        )
        available = _module_bindings(tree) | _bindings_in(run)

        for name in GUARDED:
            helper = next(
                (n for n in ast.walk(run)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name),
                None,
            )
            self.assertIsNotNone(helper, f"{name} is no longer nested in _run")
            local = _bindings_in(helper)
            used = {
                sub.id for sub in ast.walk(helper)
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
            }
            unresolved = sorted(used - local - available)
            self.assertEqual(
                unresolved, [],
                f"{name} uses name(s) that do not exist in _run or at module "
                f"level: {unresolved}. At runtime this raises NameError inside "
                f"a broad except, so the helper silently does nothing.",
            )
