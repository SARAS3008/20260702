from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from backend.api.dependencies import get_image_store
from backend.models.workflow import WorkflowRequest
from backend.services.image_store import ImageStore
from backend.services.workflow_engine import WorkflowExecutionError, run_workflow

router = APIRouter()


@router.post("/run")
def execute_workflow(
    workflow: WorkflowRequest,
    image_store: ImageStore = Depends(get_image_store),
):
    try:
        return run_workflow(workflow, image_store)
    except WorkflowExecutionError as exc:
        return JSONResponse(
            status_code=400,
            content=exc.to_response(),
        )
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": str(exc)},
        )
    except Exception as exc:  # 最后的 JSON 兜底，避免浏览器只收到不可解析的 500 页面。
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": f"服务端未处理异常：{type(exc).__name__}: {exc}",
            },
        )
