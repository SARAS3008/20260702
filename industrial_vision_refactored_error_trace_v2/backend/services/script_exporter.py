from __future__ import annotations

import ast
import inspect
import re
from collections import defaultdict
from typing import Any

from backend.algorithms.registry import CUSTOM_SCRIPT_COMPILERS
from backend.models.workflow import WorkflowRequest
from backend.services.workflow_engine import topological_sort


def _normalize_type(node_type: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    normalized = dict(params)
    if node_type == "Gray":
        normalized["mode"] = "GRAY"
        return "ColorConvert", normalized
    if node_type == "BGR2RGB":
        normalized["mode"] = "RGB"
        return "ColorConvert", normalized
    if node_type == "BatchReadImages":
        return "ReadImage", normalized
    if node_type == "SaveBatchResults":
        return "Display", normalized
    return node_type, normalized


def _safe_identifier(value: str) -> str:
    cleaned = re.sub(r"\W+", "_", value, flags=re.UNICODE).strip("_")
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"node_{cleaned}"
    return cleaned


def _statement(source: str) -> ast.stmt:
    return ast.parse(source).body[0]


def _expression(source: str) -> ast.expr:
    return ast.parse(source, mode="eval").body


def _gray_expression(variable: str, color_space: str) -> str:
    if color_space == "GRAY":
        return variable
    if color_space == "RGB":
        return f"cv2.cvtColor({variable}, cv2.COLOR_RGB2GRAY)"
    return f"cv2.cvtColor({variable}, cv2.COLOR_BGR2GRAY)"


def _bgr_expression(variable: str, color_space: str) -> str:
    if color_space == "BGR":
        return variable
    if color_space == "RGB":
        return f"cv2.cvtColor({variable}, cv2.COLOR_RGB2BGR)"
    return f"cv2.cvtColor({variable}, cv2.COLOR_GRAY2BGR)"


def _odd(value: Any, default: int, minimum: int = 1) -> int:
    try:
        result = int(float(value))
    except (TypeError, ValueError):
        result = default
    result = max(minimum, result)
    return result if result % 2 else result + 1


def _integer(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _floating(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _compile_operator(
    node_type: str,
    params: dict[str, Any],
    input_var: str,
    input_color: str,
) -> tuple[list[ast.stmt], str, str]:
    """Return statements, result expression variable placeholder, and output color space."""
    statements: list[ast.stmt] = []
    output_color = input_color

    if node_type == "Display":
        expression = input_var
    elif node_type == "ColorConvert":
        mode = str(params.get("mode", "GRAY")).upper()
        if mode == "GRAY":
            expression = _gray_expression(input_var, input_color)
            output_color = "GRAY"
        elif mode == "RGB":
            if input_color == "RGB":
                expression = f"{input_var}.copy()"
            elif input_color == "GRAY":
                expression = f"cv2.cvtColor({input_var}, cv2.COLOR_GRAY2RGB)"
            else:
                expression = f"cv2.cvtColor({input_var}, cv2.COLOR_BGR2RGB)"
            output_color = "RGB"
        else:
            raise ValueError(f"不支持的颜色转换模式：{mode}")
    elif node_type == "Invert":
        expression = f"cv2.bitwise_not({input_var})"
    elif node_type == "Normalize":
        expression = f"cv2.normalize({input_var}, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)"
    elif node_type == "EqualizeHist":
        expression = f"cv2.equalizeHist({_gray_expression(input_var, input_color)})"
        output_color = "GRAY"
    elif node_type == "CLAHE":
        clip = _floating(params.get("clip_limit", 2.0), 2.0)
        tile = max(1, _integer(params.get("tile_grid", 8), 8))
        statements.append(_statement(f"clahe = cv2.createCLAHE(clipLimit={clip!r}, tileGridSize=({tile}, {tile}))"))
        expression = f"clahe.apply({_gray_expression(input_var, input_color)})"
        output_color = "GRAY"
    elif node_type == "MeanBlur":
        size = _odd(params.get("ksize", 5), 5)
        expression = f"cv2.blur({input_var}, ({size}, {size}))"
    elif node_type == "GaussianBlur":
        size = _odd(params.get("ksize", 5), 5)
        sigma = _floating(params.get("sigma", 0), 0.0)
        expression = f"cv2.GaussianBlur({input_var}, ({size}, {size}), {sigma!r})"
    elif node_type == "MedianBlur":
        size = _odd(params.get("ksize", 5), 5)
        expression = f"cv2.medianBlur({input_var}, {size})"
    elif node_type == "BilateralFilter":
        diameter = _integer(params.get("d", 7), 7)
        sigma_color = _floating(params.get("sigma_color", 75), 75.0)
        sigma_space = _floating(params.get("sigma_space", 75), 75.0)
        expression = f"cv2.bilateralFilter({input_var}, {diameter}, {sigma_color!r}, {sigma_space!r})"
    elif node_type == "Sharpen":
        amount = _floating(params.get("amount", 1.0), 1.0)
        statements.append(_statement(f"sharpen_kernel = np.array([[0, -1, 0], [-1, {4 + amount!r}, -1], [0, -1, 0]], dtype=np.float32)"))
        expression = f"cv2.filter2D({input_var}, -1, sharpen_kernel)"
    elif node_type == "Threshold":
        threshold = _integer(params.get("threshold", 127), 127)
        maximum = _integer(params.get("max_value", 255), 255)
        expression = f"cv2.threshold({_gray_expression(input_var, input_color)}, {threshold}, {maximum}, cv2.THRESH_BINARY)[1]"
        output_color = "GRAY"
    elif node_type == "OtsuThreshold":
        expression = f"cv2.threshold({_gray_expression(input_var, input_color)}, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]"
        output_color = "GRAY"
    elif node_type == "AdaptiveThreshold":
        block = _odd(params.get("block_size", 11), 11, 3)
        constant = _integer(params.get("c", 2), 2)
        gray = _gray_expression(input_var, input_color)
        expression = f"cv2.adaptiveThreshold({gray}, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, {block}, {constant})"
        output_color = "GRAY"
    elif node_type == "Canny":
        low = _integer(params.get("threshold1", 50), 50)
        high = _integer(params.get("threshold2", 150), 150)
        expression = f"cv2.Canny({_gray_expression(input_var, input_color)}, {low}, {high})"
        output_color = "GRAY"
    elif node_type == "Sobel":
        dx = _integer(params.get("dx", 1), 1)
        dy = _integer(params.get("dy", 0), 0)
        size = _odd(params.get("ksize", 3), 3)
        statements.append(_statement(f"gradient = cv2.Sobel({_gray_expression(input_var, input_color)}, cv2.CV_16S, {dx}, {dy}, ksize={size})"))
        expression = "cv2.convertScaleAbs(gradient)"
        output_color = "GRAY"
    elif node_type == "Laplacian":
        size = _odd(params.get("ksize", 3), 3)
        statements.append(_statement(f"laplacian = cv2.Laplacian({_gray_expression(input_var, input_color)}, cv2.CV_16S, ksize={size})"))
        expression = "cv2.convertScaleAbs(laplacian)"
        output_color = "GRAY"
    elif node_type in {"Erode", "Dilate", "MorphOpen", "MorphClose", "MorphGradient"}:
        size = _odd(params.get("ksize", 3), 3)
        statements.append(_statement(f"kernel = np.ones(({size}, {size}), np.uint8)"))
        if node_type == "Erode":
            iterations = max(0, _integer(params.get("iterations", 1), 1))
            expression = f"cv2.erode({input_var}, kernel, iterations={iterations})"
        elif node_type == "Dilate":
            iterations = max(0, _integer(params.get("iterations", 1), 1))
            expression = f"cv2.dilate({input_var}, kernel, iterations={iterations})"
        else:
            operation = {
                "MorphOpen": "cv2.MORPH_OPEN",
                "MorphClose": "cv2.MORPH_CLOSE",
                "MorphGradient": "cv2.MORPH_GRADIENT",
            }[node_type]
            expression = f"cv2.morphologyEx({input_var}, {operation}, kernel)"
    elif node_type == "Resize":
        scale = max(1.0, _floating(params.get("scale_percent", 50), 50.0))
        statements.extend(
            [
                _statement(f"height, width = {input_var}.shape[:2]"),
                _statement(f"new_width = max(1, int(width * {scale!r} / 100.0))"),
                _statement(f"new_height = max(1, int(height * {scale!r} / 100.0))"),
            ]
        )
        expression = f"cv2.resize({input_var}, (new_width, new_height), interpolation=cv2.INTER_AREA)"
    elif node_type == "Flip":
        code = _integer(params.get("flip_code", 1), 1)
        code = code if code in {-1, 0, 1} else 1
        expression = f"cv2.flip({input_var}, {code})"
    elif node_type == "Rotate90":
        direction = _integer(params.get("direction", 0), 0)
        rotation = {1:"cv2.ROTATE_90_COUNTERCLOCKWISE", 2:"cv2.ROTATE_180"}.get(direction, "cv2.ROTATE_90_CLOCKWISE")
        expression = f"cv2.rotate({input_var}, {rotation})"
    elif node_type == "FindContours":
        threshold = _integer(params.get("threshold", 127), 127)
        minimum = _floating(params.get("min_area", 20), 20.0)
        gray = _gray_expression(input_var, input_color)
        bgr = _bgr_expression(input_var, input_color)
        statements.extend(
            [
                _statement(f"binary = cv2.threshold({gray}, {threshold}, 255, cv2.THRESH_BINARY)[1]"),
                _statement("contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)"),
                _statement(f"canvas = {bgr}.copy()"),
                _statement("contour_count = 0"),
                ast.parse(
                    f"""for contour in contours:
    if cv2.contourArea(contour) < {minimum!r}:
        continue
    cv2.drawContours(canvas, [contour], -1, (0, 255, 0), 2)
    x, y, w, h = cv2.boundingRect(contour)
    cv2.rectangle(canvas, (x, y), (x + w, y + h), (0, 180, 255), 1)
    contour_count += 1"""
                ).body[0],
                _statement("cv2.putText(canvas, f'contours: {contour_count}', (12, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 220, 255), 2)"),
            ]
        )
        expression = "canvas"
        output_color = "BGR"
    else:
        raise ValueError(f"算子暂不支持导出为独立算法脚本：{node_type}")

    return statements, expression, output_color


def _invoke_script_compiler(compiler, input_var: str, input_color: str, params: dict[str, Any], prefix: str):
    """调用自定义脚本编译器，并兼容 3 参数和 4 参数两种签名。"""

    try:
        signature = inspect.signature(compiler)
        accepts_prefix = any(
            parameter.kind == inspect.Parameter.VAR_POSITIONAL
            for parameter in signature.parameters.values()
        ) or len(signature.parameters) >= 4
    except (TypeError, ValueError):
        accepts_prefix = False
    if accepts_prefix:
        return compiler(input_var, input_color, params, prefix)
    return compiler(input_var, input_color, params)


def _normalize_output_specs(raw_result: Any, default_color: str) -> tuple[list[str], dict[str, dict[str, str]]]:
    """把新旧自定义 script_compiler 返回值统一成按输出端口索引的表达式。

    旧协议：([statement_source], expression, color_space)，只描述 out 图像端口。
    新协议：([statement_source], {handle: expression 或 {expression, kind, color_space}})。
    kind 支持 image/value/boolean；未指定时 out 默认为 image，其余端口默认为 value。
    """

    if not isinstance(raw_result, tuple):
        raise ValueError("script_compiler 必须返回 tuple")
    if len(raw_result) == 3:
        statement_sources, expression, output_color = raw_result
        return list(statement_sources or []), {
            "out": {
                "expression": str(expression),
                "kind": "image",
                "color_space": str(output_color or default_color or "BGR"),
            }
        }
    if len(raw_result) != 2:
        raise ValueError("script_compiler 返回值必须是 2 项或 3 项 tuple")

    statement_sources, raw_outputs = raw_result
    if not isinstance(raw_outputs, dict) or not raw_outputs:
        raise ValueError("script_compiler 的多输出协议必须返回非空 outputs 字典")

    outputs: dict[str, dict[str, str]] = {}
    for handle, spec in raw_outputs.items():
        output_handle = str(handle or "out")
        if isinstance(spec, str):
            expression = spec
            kind = "image" if output_handle == "out" else "value"
            color_space = default_color if kind == "image" else ""
        elif isinstance(spec, dict):
            expression = str(spec.get("expression") or "")
            kind = str(spec.get("kind") or ("image" if output_handle == "out" else "value"))
            color_space = str(spec.get("color_space") or (default_color if kind == "image" else ""))
        else:
            raise ValueError(f"输出端口 {output_handle} 的编译描述必须是字符串或字典")
        if not expression:
            raise ValueError(f"输出端口 {output_handle} 缺少 expression")
        outputs[output_handle] = {
            "expression": expression,
            "kind": kind,
            "color_space": color_space,
        }
    return list(statement_sources or []), outputs



def _literal_constant(value: Any, value_type: str) -> Any:
    normalized = str(value_type or "NUMBER").upper()
    if normalized == "BOOLEAN":
        if isinstance(value, str):
            return value.strip().lower() not in {"", "0", "false", "no", "off", "否", "假"}
        return bool(value)
    if normalized == "TEXT":
        return str(value)
    return _floating(value, 0.0)


def _logic_compare_expression(left: str, right: str, operator: str) -> str:
    symbol = {
        "GT": ">", "GE": ">=", "LT": "<", "LE": "<=", "NE": "!=", "EQ": "==",
    }.get(str(operator or "EQ").upper(), "==")
    return f"({left} {symbol} {right})"


def _logic_update_expression(value: str, operation: str, step: Any) -> str:
    symbol = {
        "SUBTRACT": "-", "MULTIPLY": "*", "DIVIDE": "/", "ADD": "+",
    }.get(str(operation or "ADD").upper(), "+")
    numeric_step = _floating(step, 1.0)
    if symbol == "/" and numeric_step == 0:
        raise ValueError("循环更新的除数不能为 0")
    return f"({value} {symbol} {numeric_step!r})"


def _compile_logic_operator(
    node_type: str,
    params: dict[str, Any],
    input_vars: dict[str, str],
    input_kinds: dict[str, str],
    input_colors: dict[str, str],
    prefix: str,
) -> tuple[list[ast.stmt], str, str, str]:
    statements: list[ast.stmt] = []
    output_kind = "value"
    output_color = ""

    if node_type == "LogicConstant":
        value = _literal_constant(params.get("value", 0), str(params.get("value_type", "NUMBER")))
        expression = repr(value)
        output_kind = "boolean" if isinstance(value, bool) else "value"
    elif node_type == "LogicCompare":
        expression = _logic_compare_expression(input_vars["a"], input_vars["b"], str(params.get("operator", "GT")))
        output_kind = "boolean"
    elif node_type == "LogicBoolean":
        left = f"bool({input_vars['a']})"
        right = f"bool({input_vars['b']})"
        operation = str(params.get("operation", "AND")).upper()
        expression = {
            "OR": f"({left} or {right})",
            "XOR": f"({left} != {right})",
            "NAND": f"(not ({left} and {right}))",
            "NOR": f"(not ({left} or {right}))",
        }.get(operation, f"({left} and {right})")
        output_kind = "boolean"
    elif node_type == "LogicNot":
        expression = f"(not bool({input_vars['in']}))"
        output_kind = "boolean"
    elif node_type == "LogicIfElse":
        condition = input_vars["condition"]
        true_var = input_vars["true_value"]
        false_var = input_vars["false_value"]
        true_kind = input_kinds.get("true_value", "value")
        false_kind = input_kinds.get("false_value", "value")
        if true_kind == false_kind == "image":
            true_color = input_colors.get("true_value", "BGR")
            false_color = input_colors.get("false_value", "BGR")
            if true_color != false_color:
                true_var = _bgr_expression(true_var, true_color)
                false_var = _bgr_expression(false_var, false_color)
                output_color = "BGR"
            else:
                output_color = true_color
            output_kind = "image"
        elif true_kind == false_kind:
            output_kind = true_kind
        expression = f"({true_var} if bool({condition}) else {false_var})"
    elif node_type == "LogicForLoop":
        initial = input_vars.get("in", repr(_floating(params.get("initial_value", 0), 0.0)))
        iterations = max(0, min(10000, _integer(params.get("iterations", 1), 1)))
        value_name = f"{prefix}_value"
        statements.append(_statement(f"{value_name} = {initial}"))
        update = _logic_update_expression(value_name, str(params.get("update_operation", "ADD")), params.get("step", 1))
        statements.append(ast.parse(f"for _ in range({iterations}):\n    {value_name} = {update}").body[0])
        expression = value_name
    elif node_type == "LogicWhileLoop":
        initial = input_vars.get("in", repr(_floating(params.get("initial_value", 0), 0.0)))
        value_name = f"{prefix}_value"
        count_name = f"{prefix}_iterations"
        compare_value = repr(_floating(params.get("compare_value", 10), 10.0))
        condition = _logic_compare_expression(value_name, compare_value, str(params.get("compare_operator", "LT")))
        update = _logic_update_expression(value_name, str(params.get("update_operation", "ADD")), params.get("step", 1))
        max_iterations = max(1, min(10000, _integer(params.get("max_iterations", 100), 100)))
        statements.extend([
            _statement(f"{value_name} = {initial}"),
            _statement(f"{count_name} = 0"),
            ast.parse(
                f"while {condition} and {count_name} < {max_iterations}:\n"
                f"    {value_name} = {update}\n"
                f"    {count_name} += 1"
            ).body[0],
        ])
        expression = value_name
    else:
        raise ValueError(f"逻辑节点暂不支持脚本导出：{node_type}")

    return statements, expression, output_kind, output_color

def generate_algorithm_script(workflow: WorkflowRequest) -> str:
    if not workflow.nodes:
        raise ValueError("流程为空，无法导出算法脚本")

    order = topological_sort(workflow.nodes, workflow.edges)
    nodes = {node.id: node for node in workflow.nodes}
    incoming: dict[str, list[Any]] = defaultdict(list)
    outgoing: dict[str, list[Any]] = defaultdict(list)
    for edge in workflow.edges:
        incoming[edge.target].append(edge)
        outgoing[edge.source].append(edge)

    read_nodes = [nodes[node_id] for node_id in order if nodes[node_id].type in {"ReadImage", "BatchReadImages"}]
    if len(read_nodes) != 1:
        raise ValueError("纯算法脚本要求流程中恰好包含一个单图或批量图片输入节点")

    module_body: list[ast.stmt] = [
        ast.Expr(value=ast.Constant(value="由工业视觉流程编辑器生成的纯 OpenCV 算法脚本。")),
        ast.Import(names=[ast.alias(name="argparse")]),
        ast.Import(names=[ast.alias(name="json")]),
        ast.ImportFrom(module="pathlib", names=[ast.alias(name="Path")], level=0),
        ast.Import(names=[ast.alias(name="cv2")]),
        ast.Import(names=[ast.alias(name="numpy", asname="np")]),
    ]

    function_body: list[ast.stmt] = [
        ast.If(
            test=ast.Compare(left=ast.Name(id="input_image", ctx=ast.Load()), ops=[ast.Is()], comparators=[ast.Constant(value=None)]),
            body=[ast.Raise(exc=ast.Call(func=ast.Name(id="ValueError", ctx=ast.Load()), args=[ast.Constant(value="输入图像不能为空")], keywords=[]), cause=None)],
            orelse=[],
        )
    ]
    variables: dict[tuple[str, str], str] = {}
    kinds: dict[tuple[str, str], str] = {}
    color_spaces: dict[tuple[str, str], str] = {}
    logic_types = {
        "LogicConstant", "LogicCompare", "LogicBoolean", "LogicNot",
        "LogicIfElse", "LogicForLoop", "LogicWhileLoop",
    }

    def source_key(edge: Any) -> tuple[str, str]:
        return edge.source, edge.sourceHandle or "out"

    def assign_outputs(node_id: str, base_variable: str, output_specs: dict[str, dict[str, str]]) -> None:
        for handle, spec in output_specs.items():
            output_variable = base_variable if handle == "out" else f"{base_variable}_{_safe_identifier(handle).lower()}"
            function_body.append(
                ast.Assign(
                    targets=[ast.Name(id=output_variable, ctx=ast.Store())],
                    value=_expression(spec["expression"]),
                )
            )
            key = (node_id, handle)
            variables[key] = output_variable
            kinds[key] = spec.get("kind", "value")
            color_spaces[key] = spec.get("color_space", "")

    def primary_output_key(node_id: str) -> tuple[str, str]:
        if (node_id, "out") in variables:
            return node_id, "out"
        handles = sorted(handle for item_node_id, handle in variables if item_node_id == node_id)
        if not handles:
            raise ValueError(f"节点 {node_id} 没有可返回的输出端口")
        return node_id, handles[0]

    for index, node_id in enumerate(order, start=1):
        raw_node = nodes[node_id]
        node_type, params = _normalize_type(raw_node.type, raw_node.params)
        variable = f"step_{index:02d}_{_safe_identifier(node_type).lower()}"
        if node_type == "ReadImage":
            function_body.append(_statement(f"{variable} = input_image"))
            variables[(node_id, "out")] = variable
            kinds[(node_id, "out")] = "image"
            color_spaces[(node_id, "out")] = "BGR"
            continue

        input_vars: dict[str, str] = {}
        input_kinds: dict[str, str] = {}
        input_colors: dict[str, str] = {}
        for edge in incoming[node_id]:
            handle = edge.targetHandle or "in"
            key = source_key(edge)
            if key not in variables:
                raise ValueError(f"上游节点 {edge.source} 不存在可导出的输出端口：{key[1]}")
            input_vars[handle] = variables[key]
            input_kinds[handle] = kinds.get(key, "value")
            input_colors[handle] = color_spaces.get(key, "")

        if node_type in logic_types:
            statements, expression, output_kind, output_color = _compile_logic_operator(
                node_type, params, input_vars, input_kinds, input_colors, variable
            )
            function_body.extend(statements)
            function_body.append(ast.Assign(targets=[ast.Name(id=variable, ctx=ast.Store())], value=_expression(expression)))
            variables[(node_id, "out")] = variable
            kinds[(node_id, "out")] = output_kind
            color_spaces[(node_id, "out")] = output_color
            continue

        if set(input_vars) != {"in"}:
            raise ValueError(f"图像节点 {node_id} 必须恰好连接一个 in 输入端口")
        input_var = input_vars["in"]
        if input_kinds.get("in") != "image":
            raise ValueError(f"图像节点 {node_id} 的输入不是图像")
        input_color = input_colors.get("in", "BGR")
        compiler = CUSTOM_SCRIPT_COMPILERS.get(node_type)
        if compiler is not None:
            raw_result = _invoke_script_compiler(compiler, input_var, input_color, params, variable)
            statement_sources, output_specs = _normalize_output_specs(raw_result, input_color)
            function_body.extend(_statement(source) for source in statement_sources)
            assign_outputs(node_id, variable, output_specs)
        else:
            extra_statements, expression, output_color = _compile_operator(node_type, params, input_var, input_color)
            function_body.extend(extra_statements)
            function_body.append(ast.Assign(targets=[ast.Name(id=variable, ctx=ast.Store())], value=_expression(expression)))
            variables[(node_id, "out")] = variable
            kinds[(node_id, "out")] = "image"
            color_spaces[(node_id, "out")] = output_color

    sink_ids = [node_id for node_id in order if not outgoing[node_id]]
    if not sink_ids:
        raise ValueError("流程没有终点节点")
    if len(sink_ids) == 1:
        key = primary_output_key(sink_ids[0])
        function_body.append(ast.Return(value=ast.Name(id=variables[key], ctx=ast.Load())))
    else:
        return_keys = []
        return_values = []
        for node_id in sink_ids:
            key = primary_output_key(node_id)
            return_keys.append(ast.Constant(value=node_id))
            return_values.append(ast.Name(id=variables[key], ctx=ast.Load()))
        function_body.append(ast.Return(value=ast.Dict(keys=return_keys, values=return_values)))

    run_function = ast.FunctionDef(
        name="run_algorithm",
        args=ast.arguments(posonlyargs=[], args=[ast.arg(arg="input_image")], kwonlyargs=[], kw_defaults=[], defaults=[]),
        body=function_body,
        decorator_list=[],
    )
    module_body.append(run_function)

    helpers = ast.parse(
        '''
def read_image(path):
    data = np.fromfile(str(path), dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"无法读取图片：{path}")
    return image


def save_image(path, image):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    extension = path.suffix or ".png"
    if not path.suffix:
        path = path.with_suffix(extension)
    ok, buffer = cv2.imencode(extension, image)
    if not ok:
        raise ValueError(f"无法编码结果图：{path}")
    buffer.tofile(str(path))
    return path


def save_result(path, result):
    if isinstance(result, np.ndarray):
        return save_image(path, result)
    path = Path(path)
    if path.suffix.lower() not in {".json", ".txt"}:
        path = path.with_suffix(".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return path


def main():
    parser = argparse.ArgumentParser(description="运行导出的 OpenCV 算法")
    parser.add_argument("--input", required=True, help="输入图片路径")
    parser.add_argument("--output", default="result.png", help="输出路径；多结果时作为输出目录")
    args = parser.parse_args()
    result = run_algorithm(read_image(args.input))
    if isinstance(result, dict):
        output_dir = Path(args.output)
        output_dir.mkdir(parents=True, exist_ok=True)
        for name, value in result.items():
            suffix = ".png" if isinstance(value, np.ndarray) else ".json"
            save_result(output_dir / f"{name}{suffix}", value)
    else:
        save_result(args.output, result)


if __name__ == "__main__":
    main()
'''
    )
    module_body.extend(helpers.body)

    module = ast.Module(body=module_body, type_ignores=[])
    ast.fix_missing_locations(module)
    source = "#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n" + ast.unparse(module) + "\n"
    compile(source, "vision_algorithm.py", "exec")
    forbidden = ("WORKFLOW", "topological_sort", "OPERATORS", '"nodes"', '"edges"')
    if any(token in source for token in forbidden):
        raise RuntimeError("生成脚本意外包含工作流运行时结构")
    return source


# 保留旧路由导入名，生成内容已经是纯顺序算法代码。
def generate_standalone_script(workflow: WorkflowRequest) -> str:
    return generate_algorithm_script(workflow)
