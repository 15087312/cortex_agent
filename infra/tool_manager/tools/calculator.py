# @link:block Calculator_Emit = Parse · Emit
"""
计算器工具 - 数学运算
"""
import math
import operator
from typing import Union, Dict, Callable, Any
from infra.tool_manager.tool_registry import ToolRegistry



ops = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.truediv,
    "**": operator.pow,
    "%": operator.mod,
}


# @link:block FnInfraToolManagerToolsCalculatorCalculate_d8b231 = Structure
@ToolRegistry.register(
    "calc",
    description="简单二元计算（旧版）。推荐统一用 calc_expr(expression)。",
    params={"a": "左操作数", "op": "运算符", "b": "右操作数"},
    core=False,
)
def calculate(a: Union[int, float], op: str, b: Union[int, float]) -> str:
    """数学计算"""
    if op not in ops:
        return f"不支持的运算符: {op}"
    
    try:
        result = ops[op](float(a), float(b))
        if result == int(result):
            result = int(result)
        
        return f"{a} {op} {b} = {result}"
    except ZeroDivisionError:
        return "错误: 除数不能为零"
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        return f"计算错误: {str(e)}"


# @link:block FnInfraToolManagerToolsCalculatorAdvancedCalc_204867 = Structure
@ToolRegistry.register(
    "calc_advanced",
    description="单参数数学函数（旧版）。推荐统一用 calc_expr(expression)。",
    params={"func": "函数名", "value": "数值"}
)
def advanced_calc(func: str, value: Union[int, float]) -> str:
    """高级数学函数"""
    func = func.lower().strip()
    value = float(value)
    
    func_map: Dict[str, Callable[[float], Any]] = {
        "sqrt": math.sqrt,
        "sin": math.sin,
        "cos": math.cos,
        "tan": math.tan,
        "log": math.log,
        "log10": math.log10,
        "exp": math.exp,
        "abs": abs,
        "floor": math.floor,
        "ceil": math.ceil,
    }
    
    if func not in func_map:
        return f"不支持的函数: {func}，可用: {list(func_map.keys())}"
    
    try:
        result = func_map[func](value)
        if result == int(result):
            result = int(result)
        return f"{func}({value}) = {result}"
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        return f"计算错误: {str(e)}"


# @link:block FnInfraToolManagerToolsCalculatorSumNumbers_fae823 = Structure
@ToolRegistry.register(
    "calc_sum",
    description="逗号分隔求和（旧版）。推荐统一用 calc_expr(expression)。",
    params={"numbers": "数字列表，逗号分隔"}
)
def sum_numbers(numbers: str) -> str:
    """求和"""
    try:
        nums = [float(x.strip()) for x in numbers.split(",")]
        result = sum(nums)
        return f"sum({nums}) = {result}"
    except (TypeError, ValueError, KeyError, AttributeError, IndexError) as e:
        return f"解析错误: {str(e)}"


# @link:block FnInfraToolManagerToolsCalculatorAvgNumbers_d611ed = Structure
@ToolRegistry.register(
    "calc_avg",
    description="逗号分隔求平均（旧版）。推荐统一用 calc_expr(expression)。",
    params={"numbers": "数字列表，逗号分隔"}
)
def avg_numbers(numbers: str) -> str:
    """求平均"""
    try:
        nums = [float(x.strip()) for x in numbers.split(",")]
        result = sum(nums) / len(nums)
        return f"avg({nums}) = {result}"
    except (TypeError, ValueError, KeyError, AttributeError, IndexError) as e:
        return f"解析错误: {str(e)}"


_CALC_FUNCS: Dict[str, Callable[[float], Any]] = {
    "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "log": math.log, "log10": math.log10, "exp": math.exp, "abs": abs,
    "floor": math.floor, "ceil": math.ceil, "round": round,
}
_CALC_CONSTS = {"pi": math.pi, "e": math.e}


# @link:block FnInfraToolManagerToolsCalculatorCalcExpr_d17ada = Structure
@ToolRegistry.register(
    "calc_expr",
    description=(
        "统一计算器（推荐）：直接传表达式，支持 + - * / ** %、括号、"
        "sqrt/sin/cos/tan/log/log10/exp/abs/floor/ceil/round、pi/e。"
        "替代 calc / calc_advanced / calc_sum / calc_avg。"
    ),
    params={"expression": "数学表达式，如 'sqrt(16) + 2 * pi'"},
    core=True,
)
def calc_expr(expression: str) -> str:
    """安全表达式计算（AST 白名单，禁止任意代码执行）"""
    if not expression or not expression.strip():
        return "表达式不能为空"
    try:
        import ast as _ast
        tree = _ast.parse(expression.strip(), mode="eval")

# @link:block FnInfraToolManagerToolsCalculatorEval_782760 = Structure
        def _eval(node):
            if isinstance(node, _ast.Expression):
                return _eval(node.body)
            if isinstance(node, _ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return float(node.value)
            if isinstance(node, _ast.UnaryOp) and isinstance(node.op, (_ast.UAdd, _ast.USub)):
                val = _eval(node.operand)
                return val if isinstance(node.op, _ast.UAdd) else -val
            if isinstance(node, _ast.BinOp):
                a, b = _eval(node.left), _eval(node.right)
                if isinstance(node.op, _ast.Add): return a + b
                if isinstance(node.op, _ast.Sub): return a - b
                if isinstance(node.op, _ast.Mult): return a * b
                if isinstance(node.op, _ast.Div): return a / b
                if isinstance(node.op, _ast.Mod): return a % b
                if isinstance(node.op, _ast.Pow): return a ** b
                return None
            if isinstance(node, _ast.Call) and isinstance(node.func, _ast.Name):
                if node.keywords or node.func.id not in _CALC_FUNCS:
                    return None
                args = [_eval(a) for a in node.args]
                if any(a is None for a in args) or len(args) != 1:
                    return None
                return _CALC_FUNCS[node.func.id](args[0])
            if isinstance(node, _ast.Name) and node.id in _CALC_CONSTS:
                return _CALC_CONSTS[node.id]
            return None

        result = _eval(tree)
        if result is None:
            return "不支持的表达式或函数"
        if isinstance(result, float) and result == int(result):
            result = int(result)
        return f"{expression.strip()} = {result}"
    except ZeroDivisionError:
        return "错误: 除数不能为零"
    except Exception as e:
        return f"计算错误: {str(e)}"
