"""The Tutor's calculator: a sum typed with "=" at its end gets its result, e.g. "10*5=" → "10*5=50".

Safe on purpose: the expression is parsed, never run as code. Knows + - * / (also × · ÷ and
":" for division), ^ or ** for powers, % (percent of 100), brackets, π/pi, e, √/sqrt, sin,
cos, tan (radians), ln, log (base 10), abs. A comma is a decimal point ("2,5*2=" → "5"); the
result uses the comma too then.
"""

from __future__ import annotations

import ast
import math
import operator
import re

_FUNCS = {"sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan, "ln": math.log, "log": math.log10, "abs": abs, "exp": math.exp}
_CONSTS = {"pi": math.pi, "e": math.e}
_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.Pow: operator.pow}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}

# Characters a typed sum is made of; the sum is the longest run of them before the "=".
_CHARS = re.compile(r"[0-9.,+\-*/×·÷:^%()√π\sA-Za-z]*$")
_NAMES = "|".join(sorted([*_FUNCS, *_CONSTS], key=len, reverse=True))


def _to_python(expr: str) -> str:
    s = expr.replace("×", "*").replace("·", "*").replace("÷", "/").replace(":", "/").replace("^", "**").replace("π", " pi ")
    s = re.sub(r"√\s*(\d+(?:[.,]\d+)?|pi|e)", r"sqrt(\1)", s).replace("√", "sqrt")
    s = re.sub(r"(\d),(\d)", r"\1.\2", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", s)
    s = re.sub(rf"(\d|\))\s*(\(|(?:{_NAMES})\b)", r"\1*\2", s)  # 2(3+4), 2pi, (1+2)(3+4)
    return s


def _eval(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 1000 or abs(left) > 1e6 and right > 10):
            raise ValueError("too large")
        return _BINARY[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and len(node.args) == 1 and not node.keywords:
        return _FUNCS[node.func.id](_eval(node.args[0]))
    raise ValueError("not a sum")


def evaluate(expr: str) -> float:
    """The value of ``expr``; ValueError when it is no sum this calculator knows."""
    try:
        tree = ast.parse(_to_python(expr).strip(), mode="eval")
        value = _eval(tree)
    except (SyntaxError, TypeError, ZeroDivisionError, OverflowError, ValueError, RecursionError) as exc:
        raise ValueError(str(exc)) from exc
    if isinstance(value, complex) or not math.isfinite(value):
        raise ValueError("no real result")
    return value


def format_number(value: float, comma: bool = False) -> str:
    if abs(value - round(value)) < 1e-9 * max(1.0, abs(value)) and abs(value) < 1e15:
        text = str(int(round(value)))
    else:
        text = f"{value:.10g}"
        if "e" in text:
            mantissa, exponent = text.split("e")
            text = f"{mantissa}·10^{int(exponent)}"
    return text.replace(".", ",") if comma else text


def _is_sum(expr: str) -> bool:
    """A real calculation, not a lone number or a word: an operator or a function is in it."""
    s = expr.strip()
    if not s or not re.search(r"\d|π|\bpi\b", s):
        return False
    if re.search(r"[+*/×·÷:^%√]|\d\s*-|\)\s*-|\d\s*(?:π|pi\b|\()", s):
        return True
    return bool(re.search(rf"\b(?:{'|'.join(_FUNCS)})\b", s))


def result_for(text: str) -> str | None:
    """The result to write after ``text`` when it ends with "=" after a sum; None otherwise.

    The sum is found at the end of the text, so it works inside a sentence:
    "Das sind dann 3*4+2=" → "14".
    """
    if not text.endswith("=") or text.endswith("=="):
        return None
    head = text[:-1]
    run = _CHARS.search(head)
    candidate = head[run.start() :] if run else ""
    # Try the longest piece first, then shorter ones that start at a word or operator boundary.
    starts = [0] + [m.end() for m in re.finditer(r"[\s(]|(?<=[^\d.,])(?=\d)", candidate)]
    for start in sorted(set(starts)):
        expr = candidate[start:]
        if not _is_sum(expr):
            continue
        try:
            value = evaluate(expr)
        except ValueError:
            continue
        return format_number(value, comma=bool(re.search(r"\d,\d", expr)))
    return None
