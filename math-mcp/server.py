#!/usr/bin/env python3
"""Exact arithmetic and symbolic algebra over MCP, backed by SymPy.

The server is deliberately small and stateless: every call parses its own
input, computes, and returns text. There is no filesystem, network or session
state, so a runaway expression can only burn CPU for one call (bounded by a
SIGALRM timeout, see _run()).

Parsing is restricted on purpose. SymPy's parse_expr() is built on eval(), and
its default globals expose __import__/open; here only a whitelist of SymPy
names is visible, the character set is validated first, and attribute access /
dunder names are rejected. Any identifier not in the whitelist becomes a plain
Symbol, which is what the algebra tools need.
"""
from __future__ import annotations

import math
import os
import re
import signal
import statistics
import sys
import traceback
from typing import Annotated, Any, Literal, Optional, Union

import sympy
from mcp.server.fastmcp import FastMCP
from pydantic import Field
from sympy.parsing.sympy_parser import (
    convert_xor,
    implicit_multiplication_application,
    parse_expr,
    standard_transformations,
)

# ---------------------------------------------------------------------------
# limits: a Pi-class CPU must answer or fail fast
# ---------------------------------------------------------------------------
MAX_EXPR = 600
MAX_EQUATIONS = 8
MAX_VARS = 8
MAX_MATRIX = 12
MAX_ORDER = 10
MAX_OUTPUT = 4000

TIMEOUT_EVAL = float(os.environ.get("MATH_TIMEOUT_EVAL", "8"))
TIMEOUT_ALGEBRA = float(os.environ.get("MATH_TIMEOUT_ALGEBRA", "20"))
TIMEOUT_SOLVE = float(os.environ.get("MATH_TIMEOUT_SOLVE", "20"))
TIMEOUT_MATRIX = float(os.environ.get("MATH_TIMEOUT_MATRIX", "15"))
TIMEOUT_STATS = float(os.environ.get("MATH_TIMEOUT_STATS", "5"))

TRANSFORMS = standard_transformations + (
    convert_xor,                       # ^ -> **
    implicit_multiplication_application,  # 2x -> 2*x
)

# Names the parser may resolve. Everything else is auto-symbolized.
_ALLOWED = {
    "Symbol": sympy.Symbol,
    "Integer": sympy.Integer,
    "Float": sympy.Float,
    "Rational": sympy.Rational,
    "sin": sympy.sin,
    "cos": sympy.cos,
    "tan": sympy.tan,
    "asin": sympy.asin,
    "acos": sympy.acos,
    "atan": sympy.atan,
    "arcsin": sympy.asin,
    "arccos": sympy.acos,
    "arctan": sympy.atan,
    "sinh": sympy.sinh,
    "cosh": sympy.cosh,
    "tanh": sympy.tanh,
    "asinh": sympy.asinh,
    "acosh": sympy.acosh,
    "atanh": sympy.atanh,
    "log": sympy.log,
    "ln": sympy.log,
    "exp": sympy.exp,
    "sqrt": sympy.sqrt,
    "cbrt": sympy.cbrt,
    "root": sympy.root,
    "Abs": sympy.Abs,
    "abs": sympy.Abs,
    "sign": sympy.sign,
    "floor": sympy.floor,
    "ceil": sympy.ceiling,
    "ceiling": sympy.ceiling,
    "factorial": sympy.factorial,
    "gamma": sympy.gamma,
    "beta": sympy.beta,
    "erf": sympy.erf,
    "erfc": sympy.erfc,
    "zeta": sympy.zeta,
    "Min": sympy.Min,
    "Max": sympy.Max,
    "gcd": sympy.gcd,
    "lcm": sympy.lcm,
    "binomial": sympy.binomial,
    "Mod": sympy.Mod,
    "re": sympy.re,
    "im": sympy.im,
    "conjugate": sympy.conjugate,
    "arg": sympy.arg,
    "pi": sympy.pi,
    "E": sympy.E,
    "I": sympy.I,
    "oo": sympy.oo,
    "nan": sympy.nan,
}

_BAD_CHARS = re.compile(r"[^0-9A-Za-z_+\-*/^().,\s]")
_KEYWORDS = re.compile(
    r"\b(?:lambda|import|from|exec|eval|open|class|def|return|yield|for|while|"
    r"if|else|elif|try|except|finally|with|as|del|raise|assert|await|async|"
    r"global|nonlocal|pass|break|continue|and|or|not|in|is)\b"
)
_ATTR = re.compile(r"[A-Za-z0-9_]\s*\.\s*[A-Za-z_]")


class MathError(Exception):
    """A bad input, reported to the model without a traceback."""


class MathTimeout(Exception):
    """A computation exceeded its per-call budget."""


def log(msg: str) -> None:
    sys.stderr.write("[math-mcp] %s\n" % msg)
    sys.stderr.flush()


def _cut(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return text[:MAX_OUTPUT] + "\n... (truncated; simplify the expression)"


# ---------------------------------------------------------------------------
# safe parsing
# ---------------------------------------------------------------------------
_FACT_NUM = re.compile(r"(?<![\w.)])(\d+(?:\.\d+)?)!")
_FACT_NAME = re.compile(r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]*)!")
_FACT_BIG = re.compile(r"factorial\(\s*(\d{5,})\s*\)")
MAX_FACTORIAL = 10000


def _expand_factorials(text: str) -> str:
    """`10!` / `x!` -> `factorial(10)` / `factorial(x)`.

    A postfix `!` is the natural way to write a factorial, and `!` would
    otherwise be rejected as an unsupported character. A literal factorial of
    a big number is refused before SymPy builds an astronomically large
    integer (the timeout bounds CPU, not RAM).
    """
    if "!=" in text:
        raise MathError("'!=' is not supported: write equations with '='")
    for _ in range(4):                  # 3!! nests; more is not worth a loop
        expanded = _FACT_NAME.sub(r"factorial(\1)", _FACT_NUM.sub(r"factorial(\1)", text))
        if expanded == text:
            break
        text = expanded
    if "!" in text:
        raise MathError("'!' must follow a number or a variable name")
    for digits in _FACT_BIG.findall(text):
        if int(digits) > MAX_FACTORIAL:
            raise MathError("factorial argument is too large (max %d)" % MAX_FACTORIAL)
    return text


def _normalize(text: str) -> str:
    text = str(text or "").strip()
    text = text.replace("×", "*").replace("÷", "/").replace("−", "-")
    text = text.replace("π", "pi")
    # 50% -> (50/100), but only when `%` is not followed by an operand:
    # "7 % 3" is a modulo the parser does not implement, and turning it into
    # "7/100 3" = 0.21 would be a silently wrong answer instead of an error.
    text = re.sub(r"(?<![\w)])\s*(\d+(?:\.\d+)?)\s*%(?!\s*[\w(])", r"(\1/100)", text)
    return _expand_factorials(text)


def _check(text: str) -> None:
    if not text:
        raise MathError("expression is empty")
    if len(text) > MAX_EXPR:
        raise MathError("expression is too long (max %d characters)" % MAX_EXPR)
    if "__" in text:
        raise MathError("dunder names are not allowed")
    # Keywords first: "lambda: 1" should be refused for what it is, not for
    # the ':' that follows.
    if _KEYWORDS.search(text):
        raise MathError("Python keywords are not allowed in an expression")
    if _BAD_CHARS.search(text):
        bad = sorted(set(_BAD_CHARS.findall(text)))
        raise MathError("unsupported characters: %s" % " ".join(bad))
    if _ATTR.search(text):
        raise MathError("attribute access is not allowed")


def _expr(text: str) -> sympy.Basic:
    text = _normalize(text)
    _check(text)
    try:
        value = parse_expr(
            text,
            local_dict={},
            global_dict=_ALLOWED,
            transformations=TRANSFORMS,
            evaluate=True,
        )
    except (MathError, MathTimeout):
        # MathTimeout must reach _run(): wrapping it as a parse error would
        # turn "your expression was too slow" into "cannot parse ''".
        raise
    except Exception as exc:  # noqa: BLE001 - the message is the useful part
        raise MathError("cannot parse %r: %s" % (text, exc)) from exc
    if not isinstance(value, sympy.Basic):
        raise MathError(
            "the expression produced a %s, not a number: use '.' as the decimal "
            "separator (',' only separates function arguments)" % type(value).__name__
        )
    if value is sympy.zoo:
        raise MathError("division by zero (the expression is undefined)")
    if value is sympy.nan:
        raise MathError("undefined result (0/0 or infinity - infinity)")
    return value


def _number(text: str, name: str) -> sympy.Basic:
    value = _expr(text)
    if value.free_symbols:
        raise MathError("%s must be a number, got %r" % (name, sympy.sstr(value)))
    if not value.is_number:
        raise MathError("%s must be numeric, got %r" % (name, sympy.sstr(value)))
    return value


def _symbol(name: str) -> sympy.Symbol:
    name = str(name or "x").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or "__" in name:
        raise MathError("invalid variable name %r" % name)
    return sympy.Symbol(name)


def _order(value: int, default: int = 1, maximum: int = MAX_ORDER) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    if n == 0:                          # 0 means "use the operation default"
        n = default
    if n < 1 or n > maximum:
        raise MathError("order must be between 1 and %d" % maximum)
    return n


# ---------------------------------------------------------------------------
# formatting
# ---------------------------------------------------------------------------
def _matrix_text(m: sympy.MatrixBase) -> str:
    rows = []
    for i in range(m.rows):
        rows.append("[" + ", ".join(sympy.sstr(m[i, j]) for j in range(m.cols)) + "]")
    return "\n".join(rows)


def _fmt(value: Any) -> str:
    # SymPy reports a division by zero as zoo and an indeterminate form as
    # nan: both are answers the model cannot use, so say what happened.
    if value is sympy.zoo:
        raise MathError("division by zero (the result is undefined)")
    if value is sympy.nan:
        raise MathError("undefined result (0/0 or infinity - infinity)")
    if isinstance(value, sympy.MatrixBase):
        return _matrix_text(value)
    if isinstance(value, dict):
        return "\n".join(
            "%s (multiplicity %s)" % (sympy.sstr(k), v) for k, v in value.items()
        )
    if isinstance(value, (list, tuple, set)):
        return "[" + ", ".join(_fmt(v) for v in value) + "]"
    text = sympy.sstr(value)
    if isinstance(value, sympy.Basic) and value.is_number and not value.is_Integer:
        try:
            approx = sympy.N(value, 15)
            if sympy.sstr(approx) != text:
                text += "\n≈ " + sympy.sstr(approx)
        except MathTimeout:
            raise
        except Exception:  # noqa: BLE001 - an exact answer is already there
            pass
    return text


def _scalar(value: Any, where: str) -> sympy.Basic:
    if isinstance(value, bool):
        raise MathError("%s must be a number, not a boolean" % where)
    if isinstance(value, int):
        return sympy.Integer(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise MathError("%s must be finite" % where)
        return sympy.Float(value)
    if isinstance(value, str):
        parsed = _expr(value)
        if not parsed.is_number:
            raise MathError("%s must be numeric, got %r" % (where, sympy.sstr(parsed)))
        return parsed
    raise MathError("%s must be an int, float or numeric string" % where)


def _matrix(rows: Any, name: str) -> sympy.Matrix:
    if not isinstance(rows, list) or not rows:
        raise MathError("%s must be a non-empty list of rows" % name)
    if len(rows) > MAX_MATRIX:
        raise MathError("%s has more than %d rows" % (name, MAX_MATRIX))
    width = None
    data = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, list) or not row:
            raise MathError("%s row %d must be a non-empty list" % (name, i))
        if len(row) > MAX_MATRIX:
            raise MathError("%s row %d has more than %d columns" % (name, i, MAX_MATRIX))
        if width is None:
            width = len(row)
        elif len(row) != width:
            raise MathError("%s rows have different lengths" % name)
        data.append([_scalar(v, "%s[%d]" % (name, i)) for v in row])
    return sympy.Matrix(data)


def _column(values: Any, name: str) -> sympy.Matrix:
    if not isinstance(values, list) or not values:
        raise MathError("%s must be a non-empty list" % name)
    if isinstance(values[0], list):
        return _matrix(values, name)
    if len(values) > MAX_MATRIX:
        raise MathError("%s has more than %d entries" % (name, MAX_MATRIX))
    return sympy.Matrix([_scalar(v, "%s[%d]" % (name, i)) for i, v in enumerate(values, 1)])


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        parts = re.split(r"[;\n]+", value)
        return [p.strip() for p in parts if p.strip()]
    if isinstance(value, list):
        return value
    raise MathError("expected a string or a list")


# ---------------------------------------------------------------------------
# per-call timeout: SIGALRM runs in the async handler (the event-loop thread)
# ---------------------------------------------------------------------------
def _on_alarm(_signum, _frame):
    raise MathTimeout()


def _run(seconds: float, fn, *args) -> str:
    try:
        try:
            previous = signal.signal(signal.SIGALRM, _on_alarm)
            signal.setitimer(signal.ITIMER_REAL, seconds)
        except (ValueError, AttributeError):
            # Not in the main thread (or no SIGALRM): still run, without the
            # budget. The input caps keep the common cases bounded.
            return _cut(fn(*args))
        try:
            return _cut(fn(*args))
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
    except MathTimeout:
        return "ERROR: computation exceeded the %gs budget; simplify the input " \
               "or split the problem into smaller calls." % seconds
    except MathError as exc:
        return "ERROR: %s" % exc
    except Exception as exc:  # noqa: BLE001 - never leak a traceback to the model
        log("unexpected failure: %s\n%s" % (exc, traceback.format_exc()))
        return "ERROR: %s: %s" % (type(exc).__name__, exc)


# ---------------------------------------------------------------------------
# implementations (sync, called inside _run)
# ---------------------------------------------------------------------------
def _eval_impl(expression: str) -> str:
    value = _expr(expression)
    text = _fmt(value)
    if value.free_symbols:
        names = ", ".join(sorted(sympy.sstr(s) for s in value.free_symbols))
        text += "\n(free symbols: %s; use math_algebra or math_solve for symbolic work)" % names
    return text


def _algebra_impl(
    expression: str,
    operation: str,
    variable: str,
    order: int,
    point: str,
    lower: str,
    upper: str,
) -> str:
    value = _expr(expression)
    var = _symbol(variable)

    if operation == "simplify":
        result = sympy.simplify(value)
    elif operation == "expand":
        result = sympy.expand(value)
    elif operation == "factor":
        result = sympy.factor(value)
    elif operation == "derive":
        result = sympy.diff(value, var, _order(order))
    elif operation == "integrate":
        has_lower = bool(str(lower or "").strip())
        has_upper = bool(str(upper or "").strip())
        if has_lower != has_upper:
            raise MathError("a definite integral needs both lower and upper")
        if has_lower:
            result = sympy.integrate(
                value, (var, _number(lower, "lower"), _number(upper, "upper"))
            )
        else:
            result = sympy.integrate(value, var)
    elif operation == "limit":
        result = sympy.limit(value, var, _number(point, "point"))
    elif operation == "series":
        result = sympy.series(value, var, _number(point, "point"), _order(order, 6, 20))
    else:  # pragma: no cover - Literal already restricts the surface
        raise MathError("unknown operation %r" % operation)

    return "%s:\n%s" % (operation, _fmt(result))


def _solve_impl(equations: Any, variables: Any) -> str:
    raw_equations = _as_list(equations)
    if not raw_equations:
        raise MathError("at least one equation is required")
    if len(raw_equations) > MAX_EQUATIONS:
        raise MathError("at most %d equations are supported" % MAX_EQUATIONS)

    parsed = []
    for raw in raw_equations:
        text = _normalize(str(raw))
        if not text:
            continue
        sides = text.split("=")
        if len(sides) > 2:
            raise MathError("equation %r has more than one '='" % text)
        if len(sides) == 2:
            parsed.append(sympy.Eq(_expr(sides[0]), _expr(sides[1])))
        else:
            parsed.append(sympy.Eq(_expr(text), sympy.Integer(0)))
    if not parsed:
        raise MathError("at least one non-empty equation is required")

    if variables:
        names = []
        if isinstance(variables, str):
            names = [n for n in re.split(r"[,\s]+", variables) if n]
        elif isinstance(variables, list):
            names = [str(n) for n in variables if str(n).strip()]
        else:
            raise MathError("variables must be a name, a comma-separated string or a list")
        symbols = [_symbol(n) for n in names]
    else:
        symbols = sorted(
            set().union(*(eq.free_symbols for eq in parsed)), key=sympy.sstr
        )
        if not symbols:
            raise MathError("the equations have no unknown; specify variables")
    if len(symbols) > MAX_VARS:
        raise MathError("at most %d variables are supported" % MAX_VARS)

    solutions = sympy.solve(parsed, symbols, dict=True)
    if not solutions:
        return "no solutions found (over the complex numbers); check the equations."

    lines = []
    for solution in solutions:
        parts = []
        for sym in symbols:
            if sym in solution:
                parts.append("%s = %s" % (sympy.sstr(sym), sympy.sstr(solution[sym])))
        for sym, value in solution.items():
            if sym not in symbols:
                parts.append("%s = %s" % (sympy.sstr(sym), sympy.sstr(value)))
        lines.append(", ".join(parts) or "(empty solution)")

    if len(lines) == 1:
        return "solution: " + lines[0]
    return "solutions (%d):\n%s" % (
        len(lines),
        "\n".join("%d. %s" % (i, line) for i, line in enumerate(lines, 1)),
    )


def _matrix_impl(operation: str, a: Any, b: Any) -> str:
    matrix = _matrix(a, "a")
    needs_b = operation in ("multiply", "add", "subtract", "solve")
    if needs_b and b is None:
        raise MathError("operation %r needs the second argument 'b'" % operation)

    if operation == "determinant":
        if not matrix.is_square:
            raise MathError("determinant needs a square matrix")
        return "determinant = " + _fmt(matrix.det())

    if operation == "inverse":
        if not matrix.is_square:
            raise MathError("inverse needs a square matrix")
        try:
            return "inverse:\n" + _fmt(matrix.inv())
        except MathTimeout:
            raise
        except Exception as exc:  # noqa: BLE001 - singular is a normal answer
            raise MathError("the matrix is not invertible (%s)" % exc) from exc

    if operation == "transpose":
        return "transpose:\n" + _fmt(matrix.T)

    if operation == "multiply":
        other = _matrix(b, "b") if isinstance(b, list) and b and isinstance(b[0], list) \
            else _column(b, "b")
        if matrix.cols != other.rows:
            raise MathError(
                "dimension mismatch: a is %dx%d, b is %dx%d"
                % (matrix.rows, matrix.cols, other.rows, other.cols)
            )
        return "product:\n" + _fmt(matrix * other)

    if operation in ("add", "subtract"):
        other = _matrix(b, "b")
        if matrix.shape != other.shape:
            raise MathError("dimension mismatch: a is %s, b is %s"
                            % (matrix.shape, other.shape))
        return "%s:\n%s" % (operation, _fmt(matrix + other if operation == "add"
                                             else matrix - other))

    if operation == "rank":
        return "rank = %d" % matrix.rank()

    if operation == "rref":
        if matrix.rows == 0:
            raise MathError("the matrix is empty")
        reduced, pivots = matrix.rref()
        return "rref:\n%s\npivot columns = %s" % (
            _fmt(reduced), ", ".join(str(p + 1) for p in pivots) or "none")

    if operation == "eigenvalues":
        if not matrix.is_square:
            raise MathError("eigenvalues need a square matrix")
        return "eigenvalues:\n" + _fmt(matrix.eigenvals())

    if operation == "solve":
        if not matrix.is_square:
            raise MathError("solve needs a square matrix a")
        vector = _column(b, "b")
        if vector.rows != matrix.rows or vector.cols != 1:
            raise MathError("b must have %d entries" % matrix.rows)
        try:
            solution = matrix.solve(vector)
        except MathTimeout:
            raise
        except Exception as exc:  # noqa: BLE001 - singular/inconsistent
            raise MathError("the system has no unique solution (%s)" % exc) from exc
        names = ["x%d" % i for i in range(1, solution.rows + 1)]
        return "solution:\n" + "\n".join(
            "%s = %s" % (names[i], sympy.sstr(solution[i, 0]))
            for i in range(solution.rows)
        )

    raise MathError("unknown operation %r" % operation)  # pragma: no cover


def _quantile(data: list[float], q: float) -> float:
    if not 0 <= q <= 100:
        raise MathError("q must be between 0 and 100")
    ordered = sorted(data)
    position = (len(ordered) - 1) * q / 100.0
    low = int(math.floor(position))
    high = min(low + 1, len(ordered) - 1)
    fraction = position - low
    return ordered[low] * (1 - fraction) + ordered[high] * fraction


def _stats_impl(values: Any, operation: str, q: float) -> str:
    if not isinstance(values, list) or not values:
        raise MathError("values must be a non-empty list")
    if len(values) > 10_000:
        raise MathError("at most 10000 values are supported")
    data = []
    for i, value in enumerate(values, 1):
        parsed = _scalar(value, "values[%d]" % i)
        if parsed.free_symbols or not parsed.is_real:
            raise MathError("values[%d] must be a real number" % i)
        data.append(float(parsed))

    if operation == "mean":
        result: Any = statistics.fmean(data)
    elif operation == "median":
        result = statistics.median(data)
    elif operation == "mode":
        modes = statistics.multimode(data)
        return "mode = " + ", ".join(_num_text(m) for m in modes)
    elif operation == "variance":
        result = statistics.variance(data)
    elif operation == "stdev":
        result = statistics.stdev(data)
    elif operation == "min":
        result = min(data)
    elif operation == "max":
        result = max(data)
    elif operation == "sum":
        result = math.fsum(data)
    elif operation == "product":
        result = math.prod(data)
    elif operation == "quantile":
        result = _quantile(data, float(q))
    else:  # pragma: no cover - Literal already restricts the surface
        raise MathError("unknown operation %r" % operation)

    extra = " (sample)" if operation in ("variance", "stdev") else ""
    return "%s = %s%s" % (operation, _num_text(result), extra)


def _num_text(value: Any) -> str:
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return "%.10g" % value
    return sympy.sstr(value)


# ---------------------------------------------------------------------------
# MCP surface
# ---------------------------------------------------------------------------
mcp = FastMCP(
    "math-mcp",
    instructions=(
        "Exact arithmetic and symbolic algebra with SymPy. Use math_eval for "
        "calculations, math_algebra for simplify/expand/factor/derivative/"
        "integral/limit/series, math_solve for equations and systems, "
        "math_matrix for linear algebra, math_stats for statistics. No network "
        "and no filesystem access; every call has a timeout."
    ),
)


@mcp.tool(
    name="math_eval",
    description=(
        "Evaluate an arithmetic or numeric expression exactly with SymPy: "
        "sqrt, sin/cos/tan, log, exp, factorial, powers with ^, fractions, "
        "pi/E/I, percentages. Use it for calculations (calcola, calcolo, "
        "aritmetica) where the exact result matters. Returns the exact value "
        "and, for irrational results, a decimal approximation. For symbolic "
        "manipulation use math_algebra; for equations use math_solve."
    ),
)
async def math_eval(
    expression: Annotated[
        str,
        Field(description="Expression, e.g. '2^10 + sqrt(2)', 'sin(pi/6)', '10!', "
                        "'50% * 240'."),
    ],
) -> str:
    return _run(TIMEOUT_EVAL, _eval_impl, expression)


@mcp.tool(
    name="math_algebra",
    description=(
        "Symbolic algebra and calculus on one expression: simplify, expand, "
        "factor, derive, integrate (indefinite or definite), limit, series. "
        "Use it for symbolic manipulation (semplifica, sviluppa, fattorizza, "
        "derivata, integrale, limite, serie). Returns an exact SymPy result, "
        "with a decimal approximation when the result is numeric."
    ),
)
async def math_algebra(
    expression: Annotated[
        str,
        Field(description="Expression in one or more variables, e.g. 'x^3 - 3*x + 2'."),
    ],
    operation: Annotated[
        Literal["simplify", "expand", "factor", "derive", "integrate", "limit", "series"],
        Field(description="What to do with the expression."),
    ] = "simplify",
    variable: Annotated[
        str,
        Field(description="Variable for derive/integrate/limit/series (default x)."),
    ] = "x",
    order: Annotated[
        int,
        Field(description="Derivative order (default 1), or number of series "
                        "terms (default 6); a value of 0 means 'use the default'."),
    ] = 0,
    point: Annotated[
        str,
        Field(description="Limit/series point, e.g. '0', 'oo', '-oo', 'pi'."),
    ] = "0",
    lower: Annotated[
        str,
        Field(description="Definite integral lower bound (needs upper)."),
    ] = "",
    upper: Annotated[
        str,
        Field(description="Definite integral upper bound (needs lower)."),
    ] = "",
) -> str:
    return _run(
        TIMEOUT_ALGEBRA,
        _algebra_impl,
        expression,
        operation,
        variable,
        order,
        point,
        lower,
        upper,
    )


@mcp.tool(
    name="math_solve",
    description=(
        "Solve one equation or a system exactly with SymPy: polynomial, "
        "trigonometric, exponential, linear and non-linear systems. Use it for "
        "solve (risolvi, equazione, equazioni, sistema, incognita, radici). "
        "Accepts 'x^2 = 4' or ['x + y = 3', 'x - y = 1']; variables can be "
        "omitted when the unknowns are unambiguous."
    ),
)
async def math_solve(
    equations: Annotated[
        Union[str, list[str]],
        Field(description="One equation or a list of equations; '=' or expression = 0."),
    ],
    variables: Annotated[
        Optional[Union[str, list[str]]],
        Field(description="Unknowns, e.g. 'x' or ['x','y']; omit to infer them."),
    ] = None,
) -> str:
    return _run(TIMEOUT_SOLVE, _solve_impl, equations, variables)


@mcp.tool(
    name="math_matrix",
    description=(
        "Linear algebra with exact SymPy matrices: determinant, inverse, "
        "transpose, multiply, add, subtract, rank, RREF, eigenvalues, and solve "
        "a square linear system. Use it for matrices (matrice, determinante, "
        "inversa, autovalori, algebra lineare). Rows are lists, e.g. "
        "[[1,2],[3,4]]; cells may be ints, floats or numeric strings."
    ),
)
async def math_matrix(
    operation: Annotated[
        Literal[
            "determinant", "inverse", "transpose", "multiply", "add",
            "subtract", "rank", "rref", "eigenvalues", "solve",
        ],
        Field(description="Matrix operation to perform."),
    ],
    a: Annotated[
        list[list[Any]],
        Field(description="First matrix as a list of rows, e.g. [[1,2],[3,4]]."),
    ],
    b: Annotated[
        Optional[list[Any]],
        Field(description="Second matrix (rows) or vector, needed by multiply/add/subtract/solve."),
    ] = None,
) -> str:
    return _run(TIMEOUT_MATRIX, _matrix_impl, operation, a, b)


@mcp.tool(
    name="math_stats",
    description=(
        "Descriptive statistics on a list of real numbers: mean, median, mode, "
        "sample variance, sample standard deviation, min, max, sum, product, "
        "quantile. Use it for statistics (statistica, media, mediana, varianza, "
        "deviazione standard, percentile). Values may be numbers or numeric strings."
    ),
)
async def math_stats(
    values: Annotated[
        list[Any],
        Field(description="List of real numbers, e.g. [1, 2, 3, 4]."),
    ],
    operation: Annotated[
        Literal[
            "mean", "median", "mode", "variance", "stdev", "min", "max",
            "sum", "product", "quantile",
        ],
        Field(description="Statistic to compute."),
    ] = "mean",
    q: Annotated[
        float,
        Field(description="Quantile percentage 0-100, used by operation=quantile."),
    ] = 50.0,
) -> str:
    return _run(TIMEOUT_STATS, _stats_impl, values, operation, q)


if __name__ == "__main__":
    log("starting (SymPy %s)" % sympy.__version__)
    mcp.run()
