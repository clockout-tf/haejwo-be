"""문서 형식별 추출 기능을 연결한다."""

from io import BytesIO
from pathlib import Path
from zipfile import is_zipfile

from app.core.exceptions import AppError
from app.modules.document.extraction import (
    ExtractedDocument,
    docx_extract,
    pdfplumber_extract,
    txt_extract,
)


class PdfPlumberAdapter:
    def extract(
        self, data: bytes, name: str, media: str, *, page_only: bool = False
    ) -> ExtractedDocument:
        suffix = Path(name).suffix.lower()
        expected_media = {
            ".txt": "text/plain",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".pdf": "application/pdf",
        }.get(suffix)
        if expected_media is None:
            raise AppError("UNSUPPORTED_FORMAT", 422, stage="extraction")
        declared_media = media.split(";", 1)[0].strip().casefold()
        if declared_media not in {expected_media, "application/octet-stream"}:
            raise AppError("EXTRACTION_FAILED", 422, stage="extraction")
        try:
            if suffix == ".txt":
                return txt_extract(data)
            if suffix == ".docx":
                if not is_zipfile(BytesIO(data)):
                    raise AppError("EXTRACTION_FAILED", 422, stage="extraction")
                return docx_extract(data)
            if suffix == ".pdf":
                if not data.startswith(b"%PDF-"):
                    raise AppError("EXTRACTION_FAILED", 422, stage="extraction")
                if page_only:
                    from app.modules.document.extraction import pdf_page_extract

                    return pdf_page_extract(data)
                return pdfplumber_extract(data)
        except AppError:
            raise
        except Exception:
            raise AppError("EXTRACTION_FAILED", 422, stage="extraction") from None
        raise AppError("UNSUPPORTED_FORMAT", 422, stage="extraction")
