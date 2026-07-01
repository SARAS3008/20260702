from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = PROJECT_ROOT / "frontend"
UPLOAD_DIR = PROJECT_ROOT / "uploads"
MODEL_DIR = PROJECT_ROOT / "models" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MODEL_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
ALLOWED_MODEL_EXTENSIONS = {".pt", ".onnx", ".engine", ".torchscript", ".mlmodel", ".tflite", ".pb", ".xml", ".bin", ".yaml", ".yml"}
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_MODEL_UPLOAD_BYTES = 512 * 1024 * 1024
