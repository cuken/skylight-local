"""
The codebase may not define the same top-level name twice.

#83 was a whole duplicate chore domain sitting in `routers/chores.py`,
shadowing the service layer #72 had extracted to replace it. Python takes the
last definition, so the adapters were dead and the router's private copies ran.
`webapi/` was on the service the entire time, which meant the frame and the
browser executed different implementations of completion, rollover and rrule
expansion — and #79 was the bug that fell out of it, unfixable in the service
because the service was not what ran.

It survived a long time and it was mechanically detectable the whole time. That
is what this is for. #50 and #51 are two more extractions of the same shape
against the same routers; the failure mode is not careless code, it is that an
extraction can land, pass the whole suite, and simply not be wired up.

Both checks look only at **module-level** definitions, which is what keeps them
free of false positives: a conditional import fallback, a nested helper, a
`@overload` chain and a method on a class are all somewhere other than
`tree.body`.
"""
from __future__ import annotations

import ast
import pathlib

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "skylight_local"


def _modules():
    for path in sorted(PACKAGE.rglob("*.py")):
        yield path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _rel(path: pathlib.Path) -> str:
    return str(path.relative_to(PACKAGE.parent))


def test_no_top_level_name_is_defined_twice():
    """
    `def X` ... `def X` in one module. The second silently wins and the first is
    unreachable, so one of the two is a copy nobody is maintaining.
    """
    offences = []
    for path, tree in _modules():
        seen: dict[str, int] = {}
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef)):
                continue
            if node.name in seen:
                offences.append(
                    f"{_rel(path)}: {node.name!r} defined at line {seen[node.name]} "
                    f"is dead — line {node.lineno} is what runs")
            seen[node.name] = node.lineno

    assert not offences, (
        "Duplicate top-level definitions:\n  " + "\n  ".join(offences))


def test_no_module_level_alias_is_shadowed_by_a_later_definition():
    """
    `X = svc.Y` followed by `def X`. The alias is dead; the local copy runs.

    This is the exact shape of #83, and the reason a fix to `services/` could
    change nothing at all while every test stayed green.
    """
    offences = []
    for path, tree in _modules():
        aliases: dict[str, int] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        aliases[target.id] = node.lineno
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef)):
                if node.name in aliases:
                    offences.append(
                        f"{_rel(path)}: {node.name!r} is aliased at line "
                        f"{aliases[node.name]} and then redefined at line "
                        f"{node.lineno} — the alias is dead code")

    assert not offences, (
        "Aliases shadowed by a later definition:\n  " + "\n  ".join(offences))
