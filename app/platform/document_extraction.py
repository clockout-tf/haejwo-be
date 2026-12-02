"""문서 형식별 추출 기능을 연결한다."""

from pathlib import Path

from app.core.exceptions import AppError
from app.modules.document.extraction import (
    ExtractedDocument,
    docx_extract,
    pdfplumber_extract,
    txt_extract,
)


class PdfPlumberAdapter:
    def extract(self, data: bytes, name: str, media: str) -> ExtractedDocument:
        suffix = Path(name).suffix.lower()
        try:
            if suffix == ".txt":
                return txt_extract(data)
            if suffix == ".docx":
                return docx_extract(data)
            if suffix == ".pdf":
                return pdfplumber_extract(data)
        except AppError:
            raise
        except Exception:
            raise AppError("EXTRACTION_FAILED", 422, stage="extraction") from None
        raise AppError("UNSUPPORTED_FORMAT", 422, stage="extraction")
