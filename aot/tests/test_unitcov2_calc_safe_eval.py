# coding=utf-8
"""safe_eval 보강 시험 — 평가 단계의 방어선, 연산 의미, 경계값."""
import ast
import math

import pytest

from aot.utils.safe_eval import UnsafeExpressionError, safe_eval, validate_expression
from aot.utils import safe_eval as SE


# ------------------------------------------------------------ 연산 의미
def test_fahrenheit_conversion_matches_known_points():
    # 사용자가 가장 흔히 쓰는 환산식: 0 degC = 32 degF, 100 degC = 212 degF
    assert safe_eval('x * 1.8 + 32', {'x': 0}) == 32
    assert safe_eval('x * 1.8 + 32', {'x': 100}) == pytest.approx(212.0)
    assert safe_eval('(x - 32) / 1.8', {'x': -40}) == pytest.approx(-40.0)


def test_operator_precedence_follows_python():
    assert safe_eval('2 + 3 * 4 ** 2') == 50
    assert safe_eval('-2 ** 2') == -4
    assert safe_eval('7 // 2 + 7 % 2') == 4
    assert safe_eval('-7 // 2') == -4          # 바닥 나눗셈
    assert safe_eval('-7 % 3') == 2            # 파이썬 나머지 부호


def test_comparison_chain_requires_every_link_and_returns_bool():
    assert safe_eval('1 < x < 3', {'x': 2}) is True
    assert safe_eval('1 < x < 3', {'x': 3}) is False
    assert safe_eval('1 <= x <= 3', {'x': 3}) is True
    assert safe_eval('x == 2 != 3', {'x': 2}) is True
    assert safe_eval('x > 5', {'x': 5}) is False
    assert safe_eval('x >= 5', {'x': 5}) is True


def test_boolean_operators_return_python_operand_values():
    assert safe_eval('0 or 5') == 5
    assert safe_eval('3 and 4') == 4
    assert safe_eval('0 and 4') == 0
    assert safe_eval('not x', {'x': 0}) is True
    assert safe_eval('not x', {'x': 2}) is False
    assert safe_eval('x > 1 and y > 1', {'x': 2, 'y': 0}) is False


def test_if_expression_only_evaluates_the_taken_branch():
    assert safe_eval('x / y if y else 0', {'x': 1, 'y': 0}) == 0
    assert safe_eval('x / y if y else 0', {'x': 6, 'y': 3}) == 2


def test_unary_plus_and_double_negation():
    assert safe_eval('+x', {'x': 3}) == 3
    assert safe_eval('--x', {'x': 3}) == 3


def test_constants_are_available_and_can_be_shadowed_by_variables():
    assert safe_eval('pi') == math.pi
    assert safe_eval('e') == math.e
    assert safe_eval('tau') == math.tau
    assert safe_eval('e', {'e': 99}) == 99          # 호출자의 변수가 이긴다
    assert safe_eval('pi * 2 ', None) == pytest.approx(2 * math.pi)


def test_boolean_literals_are_numeric():
    assert safe_eval('True + True') == 2
    assert safe_eval('x * False', {'x': 7}) == 0


def test_function_whitelist_values_for_common_calls():
    assert safe_eval('round(x, 1)', {'x': 2.25}) == round(2.25, 1)
    assert safe_eval('floor(x)', {'x': -1.5}) == -2
    assert safe_eval('ceil(x)', {'x': -1.5}) == -1
    assert safe_eval('atan2(1, 1)') == pytest.approx(math.pi / 4)
    assert safe_eval('degrees(pi)') == pytest.approx(180.0)
    assert safe_eval('log(100, 10)') == pytest.approx(2.0)
    assert safe_eval('max(x, y, 3)', {'x': 1, 'y': 9}) == 9
    assert safe_eval('min(x, 0)', {'x': -2}) == -2
    assert safe_eval('pow(2, 10)') == 1024
    assert safe_eval('int(x)', {'x': -2.7}) == -2


# ------------------------------------------------------------ 지수 상한 경계
def test_exponent_cap_is_inclusive_at_1000_and_applies_to_negative_exponents():
    assert safe_eval('2 ** 1000') == 2 ** 1000
    with pytest.raises(UnsafeExpressionError):
        safe_eval('2 ** 1001')
    with pytest.raises(UnsafeExpressionError):
        safe_eval('2 ** -1001')
    assert safe_eval('2 ** -1000') == 2.0 ** -1000


def test_exponent_cap_uses_the_evaluated_exponent_not_the_literal():
    with pytest.raises(UnsafeExpressionError):
        safe_eval('2 ** (x * 10)', {'x': 101})
    assert safe_eval('2 ** (x * 10)', {'x': 3}) == 2 ** 30


def test_nested_power_tower_is_rejected_before_it_hangs():
    with pytest.raises(UnsafeExpressionError):
        safe_eval('9 ** 9 ** 9')


# ------------------------------------------------------------ 입력 거절
@pytest.mark.parametrize('expr', [
    '"abc"', 'b"x"', '1j', 'None', '...',          # 숫자가 아닌 상수
    '[1, 2]', '(1, 2)', '{1: 2}', '{1}',           # 컨테이너
    'x.real', 'x[0]', '[i for i in x]', '(lambda: 1)()',
    '__import__("os")', 'x if x else __import__("os")',
    'f"{x}"', 'x := 1', '1 if x else "a"',
    'x is x', 'x in x', 'x not in x', 'x is not x',
    'x @ x', 'x << 1', 'x >> 1', 'x & 1', 'x | 1', 'x ^ 1', '~x',
    'abs(x=1)', 'abs(*x)', 'open(x)', 'eval(x)', 'x(1)', 'sqrt.__call__(4)',
    'await x', 'yield',
])
def test_disallowed_constructs_are_rejected_at_validation(expr):
    with pytest.raises(UnsafeExpressionError):
        validate_expression(expr, ('x',))
    with pytest.raises((UnsafeExpressionError)):
        safe_eval(expr, {'x': 1})


def test_non_string_expression_is_rejected_by_both_entry_points():
    for bad in (None, 5, b'1+1', ['1']):
        with pytest.raises(UnsafeExpressionError):
            safe_eval(bad)
        with pytest.raises(UnsafeExpressionError):
            validate_expression(bad)


@pytest.mark.parametrize('expr', ['', '   ', '1 +', '1 1', 'x =', '(1', 'def f(): pass', 'import os'])
def test_unparsable_input_becomes_unsafe_expression_error(expr):
    with pytest.raises(UnsafeExpressionError):
        safe_eval(expr)
    with pytest.raises(UnsafeExpressionError):
        validate_expression(expr)


def test_validate_expression_accepts_declared_names_and_constants_only():
    validate_expression('a * b + pi', ('a', 'b'))
    validate_expression('1')
    with pytest.raises(UnsafeExpressionError):
        validate_expression('a * c', ('a', 'b'))


def test_validate_does_not_run_the_expression():
    validate_expression('1 / 0')                      # 검사만 한다 — 예외가 나지 않는다
    validate_expression('2 ** 5000')                  # 지수 상한은 평가 때 본다
    validate_expression('sqrt(-1)')


def test_leading_and_trailing_whitespace_is_tolerated_but_indented_block_is_not_needed():
    assert safe_eval('   x + 1  \n', {'x': 1}) == 2


# ------------------------------------------------------------ 평가 단계 방어선 (검증을 우회해 직접 호출)
@pytest.mark.parametrize('src', [
    'x.y', 'x[0]', '"s"', 'None', 'unknown', 'x @ x', 'x is x', '~x', 'f(x)', 'x.y()',
    'abs(x=1)', 'open(x)', '[1]', '(lambda: 1)()',
])
def test_evaluate_refuses_unsafe_nodes_even_if_validation_was_skipped(src):
    tree = ast.parse(src, mode='eval')
    with pytest.raises(UnsafeExpressionError):
        SE._evaluate(tree, {'x': 1})


def test_evaluate_rejects_exponent_directly_for_defence_in_depth():
    with pytest.raises(UnsafeExpressionError):
        SE._evaluate(ast.parse('2 ** 5000', mode='eval'), {})


# ------------------------------------------------------------ 평가 중 일반 예외
def test_division_by_zero_surfaces_as_zero_division_error():
    with pytest.raises(ZeroDivisionError):
        safe_eval('1 / x', {'x': 0})
    with pytest.raises(ZeroDivisionError):
        safe_eval('1 // x', {'x': 0})
    with pytest.raises(ZeroDivisionError):
        safe_eval('1 % x', {'x': 0})


def test_math_domain_errors_are_not_masked():
    with pytest.raises(ValueError):
        safe_eval('sqrt(x)', {'x': -1})
    with pytest.raises(ValueError):
        safe_eval('log(x)', {'x': 0})


def test_wrong_argument_count_raises_type_error():
    with pytest.raises(TypeError):
        safe_eval('sqrt()')
    with pytest.raises(TypeError):
        safe_eval('atan2(1)')


# ------------------------------------------------------------ 결함
@pytest.mark.xfail(strict=True, raises=ZeroDivisionError,
                   reason="defect: aot/utils/safe_eval.py:~186 BoolOp evaluates every operand eagerly: "
                          "'y != 0 and x / y > 1' with y=0 -> ZeroDivisionError, expected False "
                          "(module/validator docs promise short-circuits keep working)")
def test_boolean_and_short_circuits_so_guard_expressions_work():
    assert safe_eval('y != 0 and x / y > 1', {'x': 1, 'y': 0}) is False


@pytest.mark.xfail(strict=True, raises=ZeroDivisionError,
                   reason="defect: aot/utils/safe_eval.py:~186 BoolOp 'or' is eager too: "
                          "'x or 1 / y' with x=1,y=0 -> ZeroDivisionError, expected 1")
def test_boolean_or_short_circuits_when_first_operand_is_truthy():
    assert safe_eval('x or 1 / y', {'x': 1, 'y': 0}) == 1
