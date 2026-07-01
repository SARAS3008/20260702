from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from backend.algorithms.helpers import ensure_bgr, to_float, to_int
from backend.algorithms.types import ExecutionContext, OperatorInputs, OperatorParams, OperatorResult
from backend.config import ALLOWED_MODEL_EXTENSIONS

_VALID_TASKS = {"auto", "detect", "segment", "classify", "pose", "obb"}
_MODEL_CACHE: dict[tuple[str, str, int, int], Any] = {}


def _yes(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().upper() in {"1", "TRUE", "YES", "Y", "是", "ON"}


def _normalize_task(value: Any) -> str:
    task = str(value or "auto").strip().lower()
    aliases = {
        "": "auto",
        "detection": "detect",
        "det": "detect",
        "seg": "segment",
        "classification": "classify",
        "cls": "classify",
        "keypoint": "pose",
        "keypoints": "pose",
    }
    task = aliases.get(task, task)
    if task not in _VALID_TASKS:
        allowed = "、".join(sorted(_VALID_TASKS))
        raise ValueError(f"不支持的 YOLO 推理任务：{value}，可选值：{allowed}")
    return task


def _is_ultralytics_model_alias(raw_path: str) -> bool:
    """允许直接填写 yolov8n.pt / yolo11n.pt 等 Ultralytics 预训练模型名。

    这类名称不是本地路径，Ultralytics 会在首次使用时从官方 release 自动下载。
    为了避免把任意不存在的相对路径都当作远程模型，只接受不含路径分隔符、以
    yolo 开头且扩展名受支持的短名称。
    """

    if not raw_path:
        return False
    if "/" in raw_path or "\\" in raw_path:
        return False
    path = Path(raw_path)
    return path.name == raw_path and path.stem.lower().startswith("yolo") and path.suffix.lower() in ALLOWED_MODEL_EXTENSIONS


def _resolve_model_ref(model_path: Any, context: ExecutionContext) -> tuple[Path | str, str, str]:
    raw_path = str(model_path or "").strip()
    if not raw_path:
        raise ValueError("请先在 YOLO 推理节点选择或填写模型文件路径，或填写 yolov8n.pt 使用 Ultralytics 预训练模型")

    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = context.image_store.path_base / candidate

    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        if _is_ultralytics_model_alias(raw_path):
            return raw_path, raw_path, raw_path
        raise ValueError(f"模型文件不存在或不可访问：{raw_path}")

    if not resolved.is_file():
        raise ValueError(f"模型路径不是文件：{resolved}")
    suffix = resolved.suffix.lower()
    if suffix not in ALLOWED_MODEL_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_MODEL_EXTENSIONS))
        raise ValueError(f"不支持的模型文件类型：{suffix or '无扩展名'}；允许：{allowed}")
    return resolved, resolved.name, str(resolved)


def _load_yolo_model(model_ref: Path | str, task: str) -> Any:
    try:
        from ultralytics import YOLO  # type: ignore
    except ImportError as exc:
        raise ValueError(
            "当前环境未安装 Ultralytics YOLO。请执行：pip install ultralytics，"
            "或重新安装项目 requirements.txt 中的依赖。"
        ) from exc

    if isinstance(model_ref, Path):
        stat = model_ref.stat()
        cache_key = (str(model_ref), task, stat.st_mtime_ns, stat.st_size)
    else:
        cache_key = (str(model_ref), task, -1, -1)
    cached = _MODEL_CACHE.get(cache_key)
    if cached is not None:
        return cached

    if task == "auto":
        model = YOLO(str(model_ref))
    else:
        model = YOLO(str(model_ref), task=task)
    _MODEL_CACHE.clear()
    _MODEL_CACHE[cache_key] = model
    return model


def _image_for_yolo(image: np.ndarray, color_space: Any) -> np.ndarray:
    if not isinstance(image, np.ndarray):
        raise ValueError("YOLO 推理节点的输入必须是图像")
    if image.ndim == 2:
        return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    if str(color_space or "BGR").upper() == "RGB":
        return cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
    return ensure_bgr(image)


def _to_numpy(value: Any) -> np.ndarray | None:
    if value is None:
        return None
    try:
        if hasattr(value, "detach"):
            value = value.detach()
        if hasattr(value, "cpu"):
            value = value.cpu()
        if hasattr(value, "numpy"):
            value = value.numpy()
        if isinstance(value, np.ndarray):
            return value
        if hasattr(value, "tolist"):
            return np.asarray(value.tolist())
    except Exception:
        return None
    try:
        return np.asarray(value)
    except Exception:
        return None


def _to_list(value: Any, *, digits: int = 6) -> Any:
    array = _to_numpy(value)
    if array is None:
        return None
    if np.issubdtype(array.dtype, np.floating):
        array = np.round(array.astype(float), digits)
    if array.ndim == 0:
        scalar = array.item()
        if isinstance(scalar, np.generic):
            return scalar.item()
        return scalar
    return array.tolist()


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        scalar = _to_list(value)
        try:
            return int(scalar)
        except (TypeError, ValueError):
            return None


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), 6)
    except (TypeError, ValueError):
        scalar = _to_list(value)
        try:
            return round(float(scalar), 6)
        except (TypeError, ValueError):
            return None


def _name_for(names: Any, class_id: int | None) -> str:
    if class_id is None:
        return ""
    if isinstance(names, dict):
        return str(names.get(class_id, names.get(str(class_id), class_id)))
    if isinstance(names, (list, tuple)) and 0 <= class_id < len(names):
        return str(names[class_id])
    return str(class_id)


def _parse_class_filter(value: Any) -> set[str]:
    text = str(value or "").strip()
    if not text:
        return set()
    return {part.strip().lower() for part in text.replace("；", ",").replace(";", ",").split(",") if part.strip()}


def _parse_class_indices(value: Any) -> list[int]:
    """解析 YOLO 类别 index 白名单，例如："0,1,8"。

    该参数只表示模型类别 ID，不匹配类别名；类别名仍由 class_filter 支持。
    返回有序去重后的非负整数列表，便于直接传给 Ultralytics 的 classes 参数。
    """

    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw_parts = list(value)
    else:
        text = str(value or "").strip()
        if not text:
            return []
        for left, right in [("[", ""), ("]", ""), ("（", ""), ("）", ""), ("(", ""), (")", "")]:
            text = text.replace(left, right)
        text = text.replace("，", ",").replace("；", ",").replace(";", ",").replace(" ", ",")
        raw_parts = [part for part in text.split(",") if str(part).strip()]

    indices: list[int] = []
    seen: set[int] = set()
    for part in raw_parts:
        raw = str(part).strip()
        if not raw:
            continue
        try:
            class_id = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"类别 index 过滤只能填写非负整数，例如 0,1,8；无法解析：{raw}") from exc
        if class_id < 0:
            raise ValueError(f"类别 index 不能为负数：{class_id}")
        if class_id not in seen:
            indices.append(class_id)
            seen.add(class_id)
    return indices


def _passes_class_indices(item: dict[str, Any], class_indices: set[int]) -> bool:
    if not class_indices:
        return True
    class_id = _int_or_none(item.get("class_id"))
    return class_id in class_indices


def _passes_class_filter(item: dict[str, Any], class_filter: set[str]) -> bool:
    if not class_filter:
        return True
    class_id = item.get("class_id")
    class_name = str(item.get("class_name") or "").lower()
    return str(class_id).lower() in class_filter or class_name in class_filter


def _limit_points(points: Any, max_points: int) -> Any:
    if not isinstance(points, list) or max_points <= 0 or len(points) <= max_points:
        return points
    return points[:max_points]


def _extract_boxes(result: Any, names: Any, max_geometry_points: int) -> list[dict[str, Any]]:
    boxes = getattr(result, "boxes", None)
    if boxes is None:
        return []

    xyxy = _to_list(getattr(boxes, "xyxy", None)) or []
    cls_values = _to_list(getattr(boxes, "cls", None)) or []
    conf_values = _to_list(getattr(boxes, "conf", None)) or []
    ids = _to_list(getattr(boxes, "id", None)) or []

    detections: list[dict[str, Any]] = []
    for index, coords in enumerate(xyxy):
        class_id = _int_or_none(cls_values[index] if index < len(cls_values) else None)
        confidence = _float_or_none(conf_values[index] if index < len(conf_values) else None)
        detection: dict[str, Any] = {
            "index": index,
            "class_id": class_id,
            "class_name": _name_for(names, class_id),
            "confidence": confidence,
            "box_xyxy": _limit_points(coords, max_geometry_points),
        }
        if index < len(ids):
            detection["track_id"] = _int_or_none(ids[index])
        detections.append(detection)
    return detections


def _attach_masks(result: Any, detections: list[dict[str, Any]], max_geometry_points: int) -> int:
    masks = getattr(result, "masks", None)
    if masks is None:
        return 0
    polygons = getattr(masks, "xy", None)
    if polygons is None:
        polygons = getattr(masks, "xyn", None)
    if polygons is None:
        return 0

    count = 0
    for index, polygon in enumerate(polygons):
        points = _to_list(polygon) or []
        if index < len(detections):
            detections[index]["mask_polygon"] = _limit_points(points, max_geometry_points)
        count += 1
    return count


def _attach_keypoints(result: Any, detections: list[dict[str, Any]], max_geometry_points: int) -> int:
    keypoints = getattr(result, "keypoints", None)
    if keypoints is None:
        return 0
    xy = _to_list(getattr(keypoints, "xy", None)) or []
    conf = _to_list(getattr(keypoints, "conf", None)) or []
    count = 0
    for index, points in enumerate(xy):
        item = {
            "xy": _limit_points(points, max_geometry_points),
        }
        if index < len(conf):
            item["confidence"] = _limit_points(conf[index], max_geometry_points)
        if index < len(detections):
            detections[index]["keypoints"] = item
        else:
            detections.append({"index": index, "keypoints": item})
        count += len(points) if isinstance(points, list) else 0
    return count


def _extract_obb(result: Any, names: Any, max_geometry_points: int) -> list[dict[str, Any]]:
    obb = getattr(result, "obb", None)
    if obb is None:
        return []

    polygons = _to_list(getattr(obb, "xyxyxyxy", None)) or []
    xywhr = _to_list(getattr(obb, "xywhr", None)) or []
    cls_values = _to_list(getattr(obb, "cls", None)) or []
    conf_values = _to_list(getattr(obb, "conf", None)) or []

    detections: list[dict[str, Any]] = []
    total = max(len(polygons), len(xywhr), len(cls_values), len(conf_values))
    for index in range(total):
        class_id = _int_or_none(cls_values[index] if index < len(cls_values) else None)
        detection: dict[str, Any] = {
            "index": index,
            "class_id": class_id,
            "class_name": _name_for(names, class_id),
            "confidence": _float_or_none(conf_values[index] if index < len(conf_values) else None),
        }
        if index < len(polygons):
            detection["obb_polygon"] = _limit_points(polygons[index], max_geometry_points)
        if index < len(xywhr):
            detection["obb_xywhr"] = _limit_points(xywhr[index], max_geometry_points)
        detections.append(detection)
    return detections


def _extract_classification(result: Any, names: Any) -> dict[str, Any]:
    probs = getattr(result, "probs", None)
    if probs is None:
        return {"top5": [], "top_class": "", "top_confidence": 0.0, "probabilities": []}

    data = _to_list(getattr(probs, "data", None)) or []
    if data:
        pairs = sorted(enumerate(data), key=lambda item: float(item[1]), reverse=True)[:5]
        top5 = [
            {
                "class_id": int(class_id),
                "class_name": _name_for(names, int(class_id)),
                "confidence": round(float(confidence), 6),
            }
            for class_id, confidence in pairs
        ]
    else:
        top_ids = _to_list(getattr(probs, "top5", None)) or []
        top_conf = _to_list(getattr(probs, "top5conf", None)) or []
        top5 = [
            {
                "class_id": int(class_id),
                "class_name": _name_for(names, int(class_id)),
                "confidence": round(float(top_conf[index]), 6) if index < len(top_conf) else None,
            }
            for index, class_id in enumerate(top_ids)
        ]

    if not top5:
        top1 = _int_or_none(getattr(probs, "top1", None))
        top1conf = _float_or_none(getattr(probs, "top1conf", None)) or 0.0
        if top1 is not None:
            top5 = [{"class_id": top1, "class_name": _name_for(names, top1), "confidence": top1conf}]

    top = top5[0] if top5 else {}
    return {
        "top5": top5,
        "top_class": str(top.get("class_name") or ""),
        "top_confidence": float(top.get("confidence") or 0.0),
        "probabilities": data,
    }


def _extract_result_payload(result: Any, task: str, include_geometry: bool, max_results: int, max_geometry_points: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    names = getattr(result, "names", None)
    if names is None:
        names = getattr(getattr(result, "model", None), "names", {})

    resolved_task = task
    detections: list[dict[str, Any]] = []
    extra: dict[str, Any] = {}

    classification = _extract_classification(result, names)
    if classification["top5"] and task in {"auto", "classify"}:
        resolved_task = "classify"
        extra["classification"] = classification
    else:
        if task == "obb" or getattr(result, "obb", None) is not None:
            resolved_task = "obb"
            detections = _extract_obb(result, names, max_geometry_points)
        else:
            detections = _extract_boxes(result, names, max_geometry_points)
            if task == "segment" or getattr(result, "masks", None) is not None:
                resolved_task = "segment"
                extra["mask_count"] = _attach_masks(result, detections, max_geometry_points) if include_geometry else 0
            if task == "pose" or getattr(result, "keypoints", None) is not None:
                resolved_task = "pose"
                extra["keypoint_count"] = _attach_keypoints(result, detections, max_geometry_points) if include_geometry else 0
            if resolved_task == "auto":
                resolved_task = "detect"

    if not include_geometry:
        for detection in detections:
            for key in ["box_xyxy", "mask_polygon", "keypoints", "obb_polygon", "obb_xywhr"]:
                detection.pop(key, None)

    image_shape = getattr(result, "orig_shape", None)
    if image_shape is None:
        orig_img = getattr(result, "orig_img", None)
        if isinstance(orig_img, np.ndarray):
            image_shape = orig_img.shape[:2]
    if image_shape is not None:
        try:
            h, w = list(image_shape)[:2]
            shape_hw = [int(h), int(w)]
            for detection in detections:
                detection.setdefault("image_shape", shape_hw)
        except Exception:
            pass

    if max_results > 0:
        detections = detections[:max_results]
    return detections, {**extra, "resolved_task": resolved_task}


def _make_annotated_image(result: Any, fallback: np.ndarray) -> np.ndarray:
    try:
        annotated = result.plot()
        if isinstance(annotated, np.ndarray):
            if annotated.ndim == 2:
                return cv2.cvtColor(annotated, cv2.COLOR_GRAY2BGR)
            return ensure_bgr(annotated)
    except Exception:
        pass
    return fallback.copy()


def op_yolo_infer(inputs: OperatorInputs, params: OperatorParams, context: ExecutionContext) -> OperatorResult:
    """使用 Ultralytics YOLO 模型执行检测、分割、分类、姿态或 OBB 推理。"""

    image = inputs["in"]
    model_ref, model_name, model_location = _resolve_model_ref(params.get("model_path"), context)
    task = _normalize_task(params.get("task", "auto"))
    model = _load_yolo_model(model_ref, task)

    model_input = _image_for_yolo(image, inputs.get("in_color_space", "BGR"))
    conf = max(0.0, min(1.0, to_float(params.get("confidence", 0.25), 0.25)))
    iou = max(0.0, min(1.0, to_float(params.get("iou", 0.45), 0.45)))
    imgsz = max(1, to_int(params.get("imgsz", 640), 640))
    max_det = max(1, to_int(params.get("max_det", 300), 300))
    max_results = max(0, to_int(params.get("max_results", max_det), max_det))
    max_geometry_points = max(0, to_int(params.get("max_geometry_points", 500), 500))
    include_geometry = _yes(params.get("include_geometry"), True)
    output_mode = str(params.get("output_mode", "ANNOTATED") or "ANNOTATED").strip().upper()
    device = str(params.get("device", "") or "").strip()
    class_indices = _parse_class_indices(params.get("class_indices"))

    predict_args: dict[str, Any] = {
        "source": model_input,
        "conf": conf,
        "iou": iou,
        "imgsz": imgsz,
        "max_det": max_det,
        "verbose": False,
        "save": False,
    }
    if device:
        predict_args["device"] = device
    if class_indices and task in {"detect", "segment", "pose", "obb"}:
        # 在 Ultralytics 推理阶段先筛选类别，减少后处理负担；
        # 后面仍会再次过滤，兼容不支持 classes 参数的导出/后端模型。
        predict_args["classes"] = class_indices
    if task != "auto":
        predict_args["task"] = task

    results = model.predict(**predict_args)
    if not results:
        raise ValueError("YOLO 未返回推理结果")
    result = results[0]

    detections, extra = _extract_result_payload(result, task, include_geometry, max_results, max_geometry_points)
    if class_indices:
        class_index_set = set(class_indices)
        detections = [item for item in detections if _passes_class_indices(item, class_index_set)]
    class_filter = _parse_class_filter(params.get("class_filter"))
    if class_filter:
        detections = [item for item in detections if _passes_class_filter(item, class_filter)]

    classification = extra.get("classification") or {}
    if classification:
        top_class = classification.get("top_class", "")
        top_confidence = float(classification.get("top_confidence") or 0.0)
        count = 1 if top_class else 0
        per_class_counts: dict[str, int] = {str(top_class): 1} if top_class else {}
    else:
        top = max(detections, key=lambda item: float(item.get("confidence") or 0.0), default={})
        top_class = str(top.get("class_name") or "")
        top_confidence = float(top.get("confidence") or 0.0)
        count = len(detections)
        per_class_counts = dict(Counter(str(item.get("class_name") or item.get("class_id") or "unknown") for item in detections))

    speed = getattr(result, "speed", {}) or {}
    metrics: dict[str, Any] = {
        "task": extra.get("resolved_task", task),
        "model": model_name,
        "result_count": count,
        "top_class": top_class,
        "top_confidence": round(top_confidence, 6),
        "per_class_counts": per_class_counts,
        "class_indices": class_indices,
    }
    if isinstance(speed, dict):
        metrics["speed_ms"] = {str(key): round(float(value), 4) for key, value in speed.items() if isinstance(value, (int, float))}
    if "mask_count" in extra:
        metrics["mask_count"] = extra["mask_count"]
    if "keypoint_count" in extra:
        metrics["keypoint_count"] = extra["keypoint_count"]

    if output_mode == "ORIGINAL":
        output_image = model_input.copy()
    else:
        output_image = _make_annotated_image(result, model_input)

    data: dict[str, Any] = {
        "yolo": {
            "task": metrics["task"],
            "model_path": model_location,
            "result_count": count,
            "top_class": top_class,
            "top_confidence": round(top_confidence, 6),
            "per_class_counts": per_class_counts,
            "class_indices": class_indices,
            "class_filter": sorted(class_filter),
            "detections": detections,
        }
    }
    if classification:
        data["yolo"]["classification"] = classification

    return {
        "out": output_image,
        "out_color_space": "BGR",
        "detections": detections,
        "count": count,
        "top_class": top_class,
        "top_confidence": round(top_confidence, 6),
        "task": metrics["task"],
        "metrics": metrics,
        "data": data,
    }


def _detection_confidence(item: Any) -> float:
    if not isinstance(item, dict):
        return 0.0
    try:
        return float(item.get("confidence") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _detection_class_id(item: Any) -> int:
    if not isinstance(item, dict):
        return -1
    value = item.get("class_id")
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def _box_xyxy(item: dict[str, Any]) -> tuple[float, float, float, float] | None:
    coords = item.get("box_xyxy") or item.get("bbox") or item.get("xyxy")
    if not isinstance(coords, (list, tuple)) or len(coords) < 4:
        return None
    try:
        x1, y1, x2, y2 = [float(coords[index]) for index in range(4)]
    except (TypeError, ValueError):
        return None
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def _box_area(item: dict[str, Any]) -> float:
    box = _box_xyxy(item)
    if box is None:
        return 0.0
    x1, y1, x2, y2 = box
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def _box_center(item: dict[str, Any]) -> tuple[float, float] | None:
    box = _box_xyxy(item)
    if box is None:
        return None
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)


def _normalize_sort_by(value: Any) -> str:
    mode = str(value or "CONFIDENCE_DESC").strip().upper()
    aliases = {
        "CONF": "CONFIDENCE_DESC",
        "CONFIDENCE": "CONFIDENCE_DESC",
        "SCORE": "CONFIDENCE_DESC",
        "CLASS_ID": "CLASS_ID_DESC",
        "ID": "CLASS_ID_DESC",
        "AREA": "AREA_DESC",
        "LEFT": "LEFT_TO_RIGHT",
        "X": "LEFT_TO_RIGHT",
        "TOP": "TOP_TO_BOTTOM",
        "Y": "TOP_TO_BOTTOM",
    }
    mode = aliases.get(mode, mode)
    allowed = {"CONFIDENCE_DESC", "CLASS_ID_DESC", "AREA_DESC", "LEFT_TO_RIGHT", "TOP_TO_BOTTOM"}
    if mode not in allowed:
        allowed_text = "、".join(sorted(allowed))
        raise ValueError(f"不支持的检测结果排序方式：{value}，可选值：{allowed_text}")
    return mode


def _image_shape_from_inputs(image: Any, detections: list[dict[str, Any]]) -> tuple[int, int] | None:
    if isinstance(image, np.ndarray):
        height, width = image.shape[:2]
        return int(height), int(width)
    for item in detections:
        shape = item.get("image_shape") or item.get("image_shape_hw") or item.get("orig_shape")
        if isinstance(shape, (list, tuple)) and len(shape) >= 2:
            try:
                height, width = int(shape[0]), int(shape[1])
                if height > 0 and width > 0:
                    return height, width
            except (TypeError, ValueError):
                continue
    max_x = 0.0
    max_y = 0.0
    for item in detections:
        box = _box_xyxy(item)
        if box is None:
            continue
        _, _, x2, y2 = box
        max_x = max(max_x, x2)
        max_y = max(max_y, y2)
    if max_x > 0 and max_y > 0:
        return max(1, int(np.ceil(max_y))), max(1, int(np.ceil(max_x)))
    return None


def _polygon_points(item: dict[str, Any]) -> list[list[float]]:
    points = item.get("mask_polygon") or item.get("polygon") or item.get("segmentation")
    if not isinstance(points, list):
        return []
    if points and all(isinstance(v, (int, float)) for v in points):
        # 兼容 [x1, y1, x2, y2, ...] 扁平格式。
        return [[float(points[i]), float(points[i + 1])] for i in range(0, len(points) - 1, 2)]
    normalized: list[list[float]] = []
    for point in points:
        if isinstance(point, (list, tuple)) and len(point) >= 2:
            try:
                normalized.append([float(point[0]), float(point[1])])
            except (TypeError, ValueError):
                continue
    return normalized


def _target_mask(item: dict[str, Any], height: int, width: int) -> np.ndarray:
    mask = np.zeros((height, width), dtype=np.uint8)
    polygon = _polygon_points(item)
    if len(polygon) >= 3:
        pts = np.asarray(polygon, dtype=np.float32)
        pts[:, 0] = np.clip(pts[:, 0], 0, max(0, width - 1))
        pts[:, 1] = np.clip(pts[:, 1], 0, max(0, height - 1))
        cv2.fillPoly(mask, [np.round(pts).astype(np.int32)], 255)
        return mask
    box = _box_xyxy(item)
    if box is None:
        return mask
    x1, y1, x2, y2 = _clamp_box(box, width, height, 0)
    mask[y1:y2, x1:x2] = 255
    return mask


def _select_per_class_best(
    detections: list[dict[str, Any]],
    class_indices: list[int],
    min_confidence: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    selected: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for rank, class_id in enumerate(class_indices, start=1):
        same_class = [
            item
            for item in detections
            if _detection_class_id(item) == class_id and _box_xyxy(item) is not None
        ]
        best_any = max(same_class, key=lambda item: (_detection_confidence(item), _box_area(item)), default=None)
        qualified = [item for item in same_class if _detection_confidence(item) >= min_confidence]
        best = max(qualified, key=lambda item: (_detection_confidence(item), _box_area(item)), default=None)
        if best is None:
            missing.append(
                {
                    "class_id": class_id,
                    "found": False,
                    "best_confidence": round(_detection_confidence(best_any), 6) if best_any is not None else None,
                    "reason": "below_threshold" if best_any is not None else "not_detected",
                }
            )
            continue
        item = dict(best)
        center = _box_center(item)
        if center is not None:
            item["center"] = [round(center[0], 3), round(center[1], 3)]
        item["selected_rank"] = rank
        item["target_id"] = item.get("track_id") if item.get("track_id") is not None else item.get("class_id")
        item["found"] = True
        selected.append(item)
    return selected, missing


def op_yolo_select_top_detections(inputs: OperatorInputs, params: OperatorParams, context: ExecutionContext) -> OperatorResult:
    """从 YOLO 检测结果中筛选目标。

    支持两种模式：
    1. MIXED_TOP_K：旧行为，在所有检测中混合排序后取 Top-K。
    2. PER_CLASS_BEST：按指定类别 index 分别筛选，每个 index 只取该类置信度最高且
       大于等于阈值的一个目标；任一 index 未命中时可报错，也可在 missing_indices 中返回。
    """

    raw = inputs.get("detections")
    if not isinstance(raw, list):
        raise ValueError("检测筛选节点需要连接 YOLO 的 detections 输出")

    min_confidence = max(0.0, min(1.0, to_float(params.get("min_confidence", 0.35), 0.35)))
    top_k = max(1, to_int(params.get("top_k", 2), 2))
    sort_by = _normalize_sort_by(params.get("sort_by", "CONFIDENCE_DESC"))
    require_exact_count = _yes(params.get("require_exact_count"), True)
    class_indices = _parse_class_indices(params.get("class_indices"))
    selection_mode = str(params.get("selection_mode", "AUTO") or "AUTO").strip().upper()
    if selection_mode not in {"AUTO", "MIXED_TOP_K", "PER_CLASS_BEST"}:
        raise ValueError("selection_mode 只能是 AUTO、MIXED_TOP_K 或 PER_CLASS_BEST")
    if selection_mode == "AUTO":
        selection_mode = "PER_CLASS_BEST" if class_indices else "MIXED_TOP_K"

    detections = [dict(item) for item in raw if isinstance(item, dict)]
    valid_detections = [item for item in detections if _box_xyxy(item) is not None]
    missing_indices: list[dict[str, Any]] = []

    if selection_mode == "PER_CLASS_BEST":
        if not class_indices:
            class_indices = sorted({_detection_class_id(item) for item in valid_detections if _detection_class_id(item) >= 0})[:top_k]
        selected, missing_indices = _select_per_class_best(valid_detections, class_indices, min_confidence)
        expected_count = len(class_indices)
        if top_k != expected_count:
            # 在按类别分别筛选模式下，“保留数量”与类别 index 数量语义一致；自动修正并记录。
            top_k = expected_count or top_k
        if require_exact_count and missing_indices:
            details = ", ".join(
                f"index={item['class_id']}({item['reason']}, best={item['best_confidence']})"
                for item in missing_indices
            )
            raise ValueError(f"按类别分别筛选未找到全部目标：{details}；阈值为 {min_confidence}")
    else:
        filtered = [item for item in valid_detections if _detection_confidence(item) >= min_confidence]
        if sort_by == "CLASS_ID_DESC":
            filtered.sort(key=lambda item: (_detection_class_id(item), _detection_confidence(item)), reverse=True)
        elif sort_by == "AREA_DESC":
            filtered.sort(key=lambda item: (_box_area(item), _detection_confidence(item)), reverse=True)
        elif sort_by == "LEFT_TO_RIGHT":
            filtered.sort(key=lambda item: (_box_center(item) or (10**12, 10**12))[0])
        elif sort_by == "TOP_TO_BOTTOM":
            filtered.sort(key=lambda item: (_box_center(item) or (10**12, 10**12))[1])
        else:
            filtered.sort(key=lambda item: (_detection_confidence(item), _box_area(item)), reverse=True)
        selected = filtered[:top_k]
        expected_count = top_k
        if require_exact_count and len(selected) < top_k:
            raise ValueError(f"筛选后只有 {len(selected)} 个目标，少于要求的 {top_k} 个；请降低置信度阈值或更换测试图片")
        for index, item in enumerate(selected, start=1):
            center = _box_center(item)
            if center is not None:
                item["center"] = [round(center[0], 3), round(center[1], 3)]
            item["selected_rank"] = index
            item["target_id"] = item.get("track_id") if item.get("track_id") is not None else item.get("class_id")
            item["found"] = True

    centers = [item.get("center") for item in selected if isinstance(item.get("center"), list)]

    if selection_mode == "PER_CLASS_BEST":
        selected_by_rank = {
            int(item.get("selected_rank")): item
            for item in selected
            if isinstance(item.get("selected_rank"), int)
        }
        mask_items: list[dict[str, Any] | None] = [
            selected_by_rank.get(rank) for rank in range(1, expected_count + 1)
        ]
    else:
        mask_items = list(selected[:expected_count])

    shape = _image_shape_from_inputs(inputs.get("image"), detections)
    combined_mask: np.ndarray | None = None
    masks: list[np.ndarray] = []
    if shape is not None:
        height, width = shape
        combined_mask = np.zeros((height, width), dtype=np.uint8)
        for item in mask_items:
            if isinstance(item, dict):
                mask = _target_mask(item, height, width)
            else:
                # 按类别分别筛选且某个 index 未命中时，仍输出同序号空白 Mask，
                # 这样下游连接 maskN 的节点不会因为端口缺失而失败。
                mask = np.zeros((height, width), dtype=np.uint8)
            masks.append(mask)
            combined_mask = cv2.bitwise_or(combined_mask, mask)

    metrics = {
        "input_count": len(raw),
        "valid_count": len(valid_detections),
        "selected_count": len(selected),
        "expected_count": expected_count,
        "min_confidence": min_confidence,
        "top_k": top_k,
        "selection_mode": selection_mode,
        "class_indices": class_indices,
        "missing_indices": missing_indices,
        "sort_by": sort_by,
        "mask_output_count": len(mask_items),
        "mask_ports": [f"mask{index}" for index in range(1, len(mask_items) + 1)],
        "selected": [
            {
                "rank": item.get("selected_rank"),
                "target_id": item.get("target_id"),
                "class_id": item.get("class_id"),
                "class_name": item.get("class_name"),
                "confidence": item.get("confidence"),
                "center": item.get("center"),
                "box_xyxy": item.get("box_xyxy"),
                "found": item.get("found", True),
            }
            for item in selected
        ],
    }

    result: dict[str, Any] = {
        "selected": selected,
        "count": len(selected),
        "expected_count": expected_count,
        "missing_indices": missing_indices,
        "first": selected[0] if selected else None,
        "second": selected[1] if len(selected) > 1 else None,
        "centers": centers,
        "metrics": metrics,
        "data": {"yolo_selected": metrics},
    }
    if combined_mask is not None:
        result["mask"] = combined_mask
        result["mask_color_space"] = "GRAY"
        result["out"] = combined_mask
        result["out_color_space"] = "GRAY"
    for index, mask in enumerate(masks, start=1):
        result[f"mask{index}"] = mask
        result[f"mask{index}_color_space"] = "GRAY"
    return result


def _clamp_box(box: tuple[float, float, float, float], width: int, height: int, padding: int = 0) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = box
    x1_i = max(0, min(width - 1, int(round(x1)) - padding))
    y1_i = max(0, min(height - 1, int(round(y1)) - padding))
    x2_i = max(1, min(width, int(round(x2)) + padding))
    y2_i = max(1, min(height, int(round(y2)) + padding))
    if x2_i <= x1_i:
        x2_i = min(width, x1_i + 1)
    if y2_i <= y1_i:
        y2_i = min(height, y1_i + 1)
    return x1_i, y1_i, x2_i, y2_i


def _edge_roi(image: np.ndarray, box: tuple[int, int, int, int], threshold1: int, threshold2: int, aperture_size: int) -> np.ndarray:
    x1, y1, x2, y2 = box
    roi = image[y1:y2, x1:x2]
    if roi.size == 0:
        return np.zeros((1, 1), dtype=np.uint8)
    gray = cv2.cvtColor(ensure_bgr(roi), cv2.COLOR_BGR2GRAY) if roi.ndim == 3 else roi
    return cv2.Canny(gray, threshold1, threshold2, apertureSize=aperture_size)


def _make_pair_canvas(
    image: np.ndarray,
    detections: list[dict[str, Any]],
    boxes: list[tuple[int, int, int, int]],
    centers: list[tuple[float, float]],
    distance: float,
    edge_images: list[np.ndarray],
) -> np.ndarray:
    base = ensure_bgr(image).copy()
    # 标出两个目标区域、中心点和中心连线。
    for index, (item, box, center) in enumerate(zip(detections, boxes, centers), start=1):
        x1, y1, x2, y2 = box
        cx, cy = int(round(center[0])), int(round(center[1]))
        cv2.rectangle(base, (x1, y1), (x2, y2), (0, 220, 255), 2)
        cv2.circle(base, (cx, cy), 5, (0, 80, 255), -1)
        label = f"#{index} id={item.get('target_id', item.get('class_id'))} conf={float(item.get('confidence') or 0):.2f}"
        cv2.putText(base, label, (x1, max(18, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 220, 255), 2, cv2.LINE_AA)
    if len(centers) >= 2:
        p1 = tuple(int(round(v)) for v in centers[0])
        p2 = tuple(int(round(v)) for v in centers[1])
        cv2.line(base, p1, p2, (0, 80, 255), 2)
        mid = (int(round((p1[0] + p2[0]) / 2)), int(round((p1[1] + p2[1]) / 2)))
        cv2.putText(base, f"distance={distance:.2f}px", (max(8, mid[0] - 70), max(24, mid[1] - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 80, 255), 2, cv2.LINE_AA)

    # 右侧拼接两个 ROI 的边缘检测结果，方便在一个预览里看完整流程。
    if not edge_images:
        return base
    target_width = max(180, min(320, base.shape[1] // 3))
    panels = []
    for index, edge in enumerate(edge_images, start=1):
        edge_bgr = cv2.cvtColor(edge, cv2.COLOR_GRAY2BGR)
        scale = target_width / max(1, edge_bgr.shape[1])
        new_h = max(1, int(round(edge_bgr.shape[0] * scale)))
        resized = cv2.resize(edge_bgr, (target_width, new_h), interpolation=cv2.INTER_NEAREST)
        title = np.zeros((28, target_width, 3), dtype=np.uint8)
        cv2.putText(title, f"ROI {index} Canny", (8, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 1, cv2.LINE_AA)
        panels.append(np.vstack([title, resized]))
    panel = np.vstack(panels)
    if panel.shape[0] < base.shape[0]:
        pad = np.zeros((base.shape[0] - panel.shape[0], panel.shape[1], 3), dtype=np.uint8)
        panel = np.vstack([panel, pad])
    elif panel.shape[0] > base.shape[0]:
        pad = np.zeros((panel.shape[0] - base.shape[0], base.shape[1], 3), dtype=np.uint8)
        base = np.vstack([base, pad])
    return np.hstack([base, panel])


def op_roi_pair_edge_distance(inputs: OperatorInputs, params: OperatorParams, context: ExecutionContext) -> OperatorResult:
    """对两个检测区域分别做 Canny 边缘检测，并计算两个区域中心点距离。"""

    image = inputs.get("image")
    detections = inputs.get("detections")
    if not isinstance(image, np.ndarray):
        raise ValueError("ROI边缘距离节点需要连接原图 image 输入")
    if not isinstance(detections, list):
        raise ValueError("ROI边缘距离节点需要连接筛选后的 detections 输入")
    if len(detections) < 2:
        raise ValueError("ROI边缘距离节点至少需要 2 个检测目标")

    pair = [dict(item) for item in detections[:2] if isinstance(item, dict)]
    if len(pair) < 2:
        raise ValueError("前两个检测目标格式无效")

    padding = max(0, to_int(params.get("padding", 0), 0))
    threshold1 = max(0, to_int(params.get("threshold1", 50), 50))
    threshold2 = max(0, to_int(params.get("threshold2", 150), 150))
    aperture_size = to_int(params.get("aperture_size", 3), 3)
    if aperture_size not in {3, 5, 7}:
        aperture_size = 3

    bgr = _image_for_yolo(image, inputs.get("image_color_space", inputs.get("in_color_space", "BGR")))
    height, width = bgr.shape[:2]
    boxes: list[tuple[int, int, int, int]] = []
    centers: list[tuple[float, float]] = []
    edge_images: list[np.ndarray] = []

    for item in pair:
        box_float = _box_xyxy(item)
        if box_float is None:
            raise ValueError("检测目标缺少有效 box_xyxy，YOLO 节点需要打开 include_geometry")
        box = _clamp_box(box_float, width, height, padding)
        boxes.append(box)
        x1, y1, x2, y2 = box
        center = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        centers.append(center)
        item["center"] = [round(center[0], 3), round(center[1], 3)]
        item["target_id"] = item.get("track_id") if item.get("track_id") is not None else item.get("class_id")
        edge_images.append(_edge_roi(bgr, box, threshold1, threshold2, aperture_size))

    distance = float(np.hypot(centers[0][0] - centers[1][0], centers[0][1] - centers[1][1]))
    canvas = _make_pair_canvas(bgr, pair, boxes, centers, distance, edge_images)

    metrics = {
        "distance_px": round(distance, 6),
        "center1": [round(centers[0][0], 3), round(centers[0][1], 3)],
        "center2": [round(centers[1][0], 3), round(centers[1][1], 3)],
        "target1": {
            "target_id": pair[0].get("target_id"),
            "class_id": pair[0].get("class_id"),
            "class_name": pair[0].get("class_name"),
            "confidence": pair[0].get("confidence"),
            "box_xyxy": list(boxes[0]),
            "edge_pixel_count": int(np.count_nonzero(edge_images[0])),
        },
        "target2": {
            "target_id": pair[1].get("target_id"),
            "class_id": pair[1].get("class_id"),
            "class_name": pair[1].get("class_name"),
            "confidence": pair[1].get("confidence"),
            "box_xyxy": list(boxes[1]),
            "edge_pixel_count": int(np.count_nonzero(edge_images[1])),
        },
    }

    return {
        "out": canvas,
        "out_color_space": "BGR",
        "edge1": edge_images[0],
        "edge1_color_space": "GRAY",
        "edge2": edge_images[1],
        "edge2_color_space": "GRAY",
        "distance": round(distance, 6),
        "center1": metrics["center1"],
        "center2": metrics["center2"],
        "metrics": metrics,
        "data": {"roi_pair_edge_distance": metrics},
    }
