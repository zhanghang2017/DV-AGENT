"""One request per process. Only operations registered by the application can run."""
import base64
import json
from pathlib import Path
import sys

from .doc_tools import read_document, write_document_bytes
from .errors import AppError


def render_document(fmt, content, images):
    def resolve(name):
        return Path(images[name]).read_bytes() if name in images else None

    data = write_document_bytes(fmt, content, image_resolver=resolve)
    return base64.b64encode(data).decode("ascii")


OPERATIONS = {"document.read": read_document, "document.render": render_document}


def main():
    try:
        request = json.load(sys.stdin.buffer)
        operation = OPERATIONS.get(request["operation"])
        if operation is None:
            raise AppError("未知计算操作", "INVALID_ARGUMENT")
        response = {"result": operation(**request["arguments"])}
    except AppError as exc:
        response = {"error": {"code": exc.code, "message": str(exc)}}
    except Exception:
        response = {"error": {"code": "WORKER_FAILED", "message": "本地计算失败，请检查输入文件"}}
    sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
