"""Glue lint (spec 2026-11-27 Sec 5, Resolved D/P).

Mandatory: glue must not hold a frozen expected value as a literal, and Then steps must not do
arithmetic on the step's value. Advisory (warnings only): heuristics for a re-implemented domain
formula, which cannot be detected deterministically.

The glue is PR-supplied, so it is only ever parsed with ``ast`` (never imported or executed), the
input size is capped, and parse failures become findings instead of crashes.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from scripts.acceptance_gate import literals

MAX_SOURCE_CHARS = 200_000

_TRIVIAL = {Decimal(0), Decimal(1)}
_ADVISORY_TRIVIAL = {Decimal(v) for v in ("0", "1", "2", "100", "0.5", "-1")}
_STEP_ARG_EXEMPT = {"ctx", "request"}
_DOMAIN_SIZED = Decimal(1000)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    detail: str


def _number(node: ast.AST) -> Decimal | None:
    if not isinstance(node, ast.Constant) or isinstance(node.value, bool):
        return None
    if isinstance(node.value, (int, float)):
        return Decimal(str(node.value))
    return None


def frozen_values(expected: set[literals.Key]) -> set[Decimal]:
    values: set[Decimal] = set()
    for kind, value in expected:
        values.add(value)
        if kind == "percent":
            values.add(value / 100)
    return values - _TRIVIAL


def _frozen_detail(
    node: ast.Constant, numbers: set[Decimal], keys: set[literals.Key]
) -> str | None:
    value = _number(node)
    if value is not None:
        return f"number {value} is an expected value" if value in numbers else None
    if isinstance(node.value, str):
        hits = [lit.text for lit in literals.find_literals(node.value) if lit.key in keys]
        return f"string holds expected {', '.join(hits)}" if hits else None
    return None


def _is_then_step(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in fn.decorator_list:
        func = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name == "then":
            return True
    return False


def _refs(node: ast.AST, names: set[str]) -> bool:
    return any(isinstance(n, ast.Name) and n.id in names for n in ast.walk(node))


def _target_names(node: ast.Assign | ast.AnnAssign) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    names = []
    for target in targets:
        elements = target.elts if isinstance(target, ast.Tuple) else [target]
        names += [e.id for e in elements if isinstance(e, ast.Name)]
    return names


def _tainted(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Step parameters (bar ctx/request) and the plain names assigned from them."""
    tainted = {a.arg for a in (*fn.args.args, *fn.args.kwonlyargs)} - _STEP_ARG_EXEMPT
    assigns = [n for n in ast.walk(fn) if isinstance(n, (ast.Assign, ast.AnnAssign))]
    before = -1
    while before != len(tainted):
        before = len(tainted)
        for node in assigns:
            if node.value is not None and _refs(node.value, tainted):
                tainted.update(_target_names(node))
    return tainted


def _arithmetic_findings(path: str, tree: ast.AST) -> list[Finding]:
    lines: dict[int, Finding] = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _is_then_step(fn):
            continue
        tainted = _tainted(fn)
        for node in ast.walk(fn):
            if isinstance(node, (ast.BinOp, ast.AugAssign)) and _refs(node, tainted):
                lines.setdefault(
                    node.lineno,
                    Finding(
                        path,
                        node.lineno,
                        "arithmetic_on_expected",
                        f"{fn.name} does arithmetic on a step value",
                    ),
                )
    return list(lines.values())


def _parse(path: str, source: str) -> tuple[ast.AST | None, Finding | None]:
    """Parse with ast only (no import, no exec); a refusal or parse failure is a Finding."""
    if len(source) > MAX_SOURCE_CHARS:
        return None, Finding(path, 0, "input_too_large", f"more than {MAX_SOURCE_CHARS} characters")
    try:
        return ast.parse(source, filename=path), None
    except SyntaxError as exc:
        return None, Finding(path, exc.lineno or 1, "unparsable_glue", f"syntax error: {exc.msg}")
    except RecursionError:
        return None, Finding(path, 1, "unparsable_glue", "nesting too deep to parse")
    except (ValueError, MemoryError) as exc:
        return None, Finding(path, 1, "unparsable_glue", f"cannot parse: {type(exc).__name__}")


def _constants(tree: ast.AST) -> list[tuple[int, ast.Constant]]:
    """Every constant with its line; ``-500`` / ``+500`` fold into one signed constant.

    The operand of a folded sign is not reported on its own (``-500`` is not a hit for ``500``).
    """
    signed: dict[int, ast.Constant] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, (ast.USub, ast.UAdd))
            and _number(node.operand) is not None
            and isinstance(node.operand, ast.Constant)
        ):
            operand: Any = node.operand.value
            value = -operand if isinstance(node.op, ast.USub) else operand
            signed[id(node.operand)] = ast.Constant(value=value)
    return [
        (node.lineno, signed.get(id(node), node))
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
    ]


def literal_findings(path: str, source: str, expected: set[literals.Key]) -> list[Finding]:
    """Mandatory findings for one glue file."""
    tree, refusal = _parse(path, source)
    if tree is None:
        return [refusal] if refusal else []
    numbers = frozen_values(expected)
    keys = {k for k in expected if k[1] not in _TRIVIAL}
    found = []
    for line, constant in _constants(tree):
        detail = _frozen_detail(constant, numbers, keys)
        if detail:
            found.append(Finding(path, line, "frozen_literal", detail))
    return found + _arithmetic_findings(path, tree)


def _nontrivial(node: ast.AST) -> bool:
    value = _number(node)
    return value is not None and value not in _ADVISORY_TRIVIAL


def _advisory(node: ast.AST) -> str | None:
    value = _number(node)
    if value is not None and abs(value) >= _DOMAIN_SIZED:
        return f"domain-sized constant {value} (a threshold or table value?)"
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("min", "max")
        and any(_number(a) is not None for a in node.args)
    ):
        return f"{node.func.id}() with a constant (a cap or a floor?)"
    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, (ast.Mult, ast.Div))
        and (_nontrivial(node.left) or _nontrivial(node.right))
    ):
        return "rate arithmetic with a constant"
    return None


def formula_warnings(path: str, source: str) -> list[Finding]:
    """Advisory only: possible re-implemented domain formulas.

    An unparsable or oversized file yields nothing here; ``literal_findings`` reports it.
    """
    tree, _ = _parse(path, source)
    if tree is None:
        return []
    found = []
    for node in ast.walk(tree):
        detail = _advisory(node)
        if detail:
            found.append(Finding(path, getattr(node, "lineno", 0), "formula_heuristic", detail))
    return found
