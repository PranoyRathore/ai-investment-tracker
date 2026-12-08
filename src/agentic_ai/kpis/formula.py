"""Safe formula engine with named inputs. It extends the AST approach in tools/basic.py and
never uses Python's eval()."""

import ast
import operator

_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.Pow: operator.pow}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"min": min, "max": max, "abs": abs}


class FormulaError(ValueError):
    pass


def names(formula: str) -> set[str]:
    tree = ast.parse(formula, mode="eval")
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id not in _FUNCS}


def evaluate(formula: str, values: dict[str, float | None]) -> float:
    """Evaluate a formula such as "(a - b) / a * 100". A missing input or a division by zero
    raises FormulaError with the reason, which becomes the "not computable" message."""
    try:
        tree = ast.parse(formula, mode="eval")
    except SyntaxError as e:
        raise FormulaError(f"invalid formula: {formula}") from e
    return _eval(tree.body, values)


def _eval(node, values):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.Name):
        if node.id not in values or values[node.id] is None:
            raise FormulaError(f"missing input: {node.id}")
        return float(values[node.id])
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        left, right = _eval(node.left, values), _eval(node.right, values)
        if isinstance(node.op, ast.Div) and right == 0:
            raise FormulaError("division by zero")
        return _BINOPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_eval(node.operand, values))
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS
            and not node.keywords):
        return float(_FUNCS[node.func.id](*[_eval(a, values) for a in node.args]))
    raise FormulaError(f"unsupported expression: {ast.dump(node)[:80]}")
