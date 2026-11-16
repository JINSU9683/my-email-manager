"""질문 탭 계산기. ast 허용 목록에 있는 숫자·날짜 식만 계산한다."""

import ast
import math
import re
from collections.abc import Callable
from datetime import date, timedelta

MAX_NODES = 100
MAX_EXPONENT = 10
MAX_MAGNITUDE = 10**15
MAX_WEEKS_AHEAD = 4
WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")
FUNCTIONS = frozenset(
    {"sum", "min", "max", "round", "abs", "date", "days", "weeks", "weekday", "next_weekday"}
)

# 앞뒤가 숫자가 아닌 세 자리 묶음 숫자(1,800,000)의 쉼표는 천 단위 구분이다.
_THOUSANDS = re.compile(r"(?<![\d.])\d{1,3}(?:,\d{3})+(?![\d.])")
# 숫자에 바로 붙은 %이고 뒤가 끝·닫는 괄호·쉼표·사칙연산이면 백분율이다.
_PERCENT = re.compile(r"((?<![\d.])\d+(?:\.\d+)?)%(?=\s*(?:$|[),+\-*/]))")

Value = int | float | date | timedelta | str


class CalcError(ValueError):
    """계산하지 않은 이유. 메시지는 사용자에게 보여도 되는 짧은 한국어다."""


def _weekday_index(name: object) -> int:
    if isinstance(name, str):
        short = name.removesuffix("요일")
        if short in WEEKDAYS:
            return WEEKDAYS.index(short)
    raise CalcError("요일 이름은 월~일 또는 월요일~일요일입니다")


def _check(value: Value) -> Value:
    if isinstance(value, bool):
        raise CalcError("허용하지 않는 값입니다")
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise CalcError("계산 결과가 너무 큽니다")
        if abs(value) > MAX_MAGNITUDE:
            raise CalcError("계산 결과가 너무 큽니다")
    if isinstance(value, timedelta) and abs(value.days) > 365 * 100:
        raise CalcError("날짜 간격이 너무 깁니다")
    return value


def _number(value: Value) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalcError("숫자가 필요한 자리입니다")
    return value


def _date(value: Value) -> date:
    if not isinstance(value, date):
        raise CalcError("날짜가 필요한 자리입니다")
    return value


def _integer(value: Value) -> int:
    number = _number(value)
    if isinstance(number, float):
        if not number.is_integer():
            raise CalcError("정수가 필요한 자리입니다")
        number = int(number)
    return number


def next_weekday(base: date, name: str, weeks_ahead: int = 0) -> date:
    """weeks_ahead=0: base 다음 날부터 처음 오는 그 요일.

    n≥1: base가 속한 주(월요일 시작)의 n주 뒤 주의 그 요일. 예: 2026-06-09(화), "목", 1 → 2026-06-18.
    """
    target = _weekday_index(name)
    if weeks_ahead == 0:
        return base + timedelta(days=(target - base.weekday() - 1) % 7 + 1)
    monday = base - timedelta(days=base.weekday())
    return monday + timedelta(weeks=weeks_ahead, days=target)


def _binary(op: ast.operator, left: Value, right: Value) -> Value:
    if isinstance(op, ast.Add):
        if isinstance(left, date) and isinstance(right, timedelta):
            return left + right
        if isinstance(left, timedelta) and isinstance(right, date):
            return right + left
        if isinstance(left, timedelta) and isinstance(right, timedelta):
            return left + right
        return _number(left) + _number(right)
    if isinstance(op, ast.Sub):
        if isinstance(left, date) and isinstance(right, date):
            return (left - right).days
        if isinstance(left, date) and isinstance(right, timedelta):
            return left - right
        if isinstance(left, timedelta) and isinstance(right, timedelta):
            return left - right
        return _number(left) - _number(right)
    if isinstance(op, ast.Mult):
        if isinstance(left, timedelta):
            return left * _integer(right)
        if isinstance(right, timedelta):
            return right * _integer(left)
        return _number(left) * _number(right)
    a, b = _number(left), _number(right)
    if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)) and b == 0:
        raise CalcError("0으로 나눌 수 없습니다")
    if isinstance(op, ast.Div):
        return a / b
    if isinstance(op, ast.FloorDiv):
        return a // b
    if isinstance(op, ast.Mod):
        return a % b
    if isinstance(op, ast.Pow):
        if abs(b) > MAX_EXPONENT:
            raise CalcError("거듭제곱의 지수는 10 이하입니다")
        if a == 0 and b < 0:
            raise CalcError("0으로 나눌 수 없습니다")
        result = a**b
        if isinstance(result, complex):
            raise CalcError("실수가 아닌 결과입니다")
        return result
    raise CalcError("허용하지 않는 연산입니다")


def _string(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    raise CalcError("글자는 날짜와 요일 이름에만 씁니다")


def _call(node: ast.Call, evaluate: Callable[[ast.expr], Value]) -> Value:
    if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS:
        raise CalcError("허용하지 않는 함수입니다")
    name, args = node.func.id, node.args
    if any(isinstance(a, ast.Starred) for a in args):
        raise CalcError("허용하지 않는 식입니다")
    keywords = {k.arg: k.value for k in node.keywords}
    if None in keywords or (keywords and (name != "next_weekday" or set(keywords) != {"weeks_ahead"})):
        raise CalcError("허용하지 않는 인자입니다")
    if name == "date":
        if len(args) != 1:
            raise CalcError('date는 "YYYY-MM-DD" 하나를 받습니다')
        text = _string(args[0])
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                raise ValueError(text)
            return date.fromisoformat(text)
        except ValueError:
            raise CalcError('date는 "YYYY-MM-DD" 하나를 받습니다') from None
    if name == "next_weekday":
        values = [*args, *keywords.values()]
        if len(args) not in (2, 3) or len(values) not in (2, 3):
            raise CalcError('next_weekday(날짜, "목", weeks_ahead=0) 꼴입니다')
        base, weekday = _date(evaluate(args[0])), _string(args[1])
        ahead = _integer(evaluate(values[2])) if len(values) == 3 else 0
        if not 0 <= ahead <= MAX_WEEKS_AHEAD:
            raise CalcError("weeks_ahead는 0~4입니다")
        return next_weekday(base, weekday, ahead)
    inputs = [evaluate(a) for a in args]
    if name in {"days", "weeks"}:
        if len(inputs) != 1:
            raise CalcError(f"{name}는 정수 하나를 받습니다")
        count = _integer(inputs[0])
        return _check(timedelta(days=count) if name == "days" else timedelta(weeks=count))
    if name == "weekday":
        if len(inputs) != 1:
            raise CalcError("weekday는 날짜 하나를 받습니다")
        return WEEKDAYS[_date(inputs[0]).weekday()] + "요일"
    if name in {"sum", "min", "max"}:
        if not inputs:
            raise CalcError(f"{name}에 값이 없습니다")
        numbers = [_number(v) for v in inputs]
        return sum(numbers) if name == "sum" else min(numbers) if name == "min" else max(numbers)
    if name == "abs":
        if len(inputs) != 1:
            raise CalcError("abs는 숫자 하나를 받습니다")
        return abs(_number(inputs[0]))
    if name == "round":
        if len(inputs) not in (1, 2):
            raise CalcError("round(값, 자리 수) 꼴입니다")
        places = _integer(inputs[1]) if len(inputs) == 2 else 0
        if not 0 <= places <= 6:
            raise CalcError("round의 자리 수는 0~6입니다")
        return round(_number(inputs[0]), places)
    raise CalcError("허용하지 않는 함수입니다")


def _evaluate(node: ast.expr) -> Value:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise CalcError("글자는 날짜와 요일 이름에만 씁니다")
        return _check(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _number(_evaluate(node.operand))
        return _check(value if isinstance(node.op, ast.UAdd) else -value)
    if isinstance(node, ast.BinOp):
        return _check(_binary(node.op, _evaluate(node.left), _evaluate(node.right)))
    if isinstance(node, ast.Call):
        return _check(_call(node, _evaluate))
    raise CalcError("허용하지 않는 식입니다")


def normalize(expression: str) -> str:
    """천 단위 쉼표를 떼고 숫자에 붙은 백분율을 ÷100으로 바꾼다."""
    text = _THOUSANDS.sub(lambda m: m[0].replace(",", ""), expression)
    return _PERCENT.sub(r"(\1/100)", text)


def format_value(value: Value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, date):
        return f"{value.isoformat()}({WEEKDAYS[value.weekday()]})"
    if isinstance(value, timedelta):
        return f"{value.days}일"
    if isinstance(value, float):
        rounded = round(value, 6)
        if rounded.is_integer():
            return f"{int(rounded):,}"
        return f"{rounded:,.6f}".rstrip("0").rstrip(".")
    return f"{value:,}"


def evaluate(expression: str) -> str:
    """식을 계산해 결과 표기를 돌려준다. 계산하지 않으면 CalcError."""
    text = normalize(expression.strip())
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError):
        raise CalcError("식을 읽을 수 없습니다") from None
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise CalcError("식이 너무 깁니다")
    try:
        return format_value(_evaluate(tree.body))
    except CalcError:
        raise
    except (OverflowError, ValueError, ArithmeticError, RecursionError):
        raise CalcError("계산할 수 없는 값입니다") from None


def uses_date(expression: str) -> bool:
    """식에 date(…) 호출이 있는가. 근거 번호 없이 받는 날짜 계산의 조건이다."""
    try:
        tree = ast.parse(normalize(expression.strip()), mode="eval")
    except (SyntaxError, ValueError):
        return False
    return any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "date"
        for n in ast.walk(tree)
    )
