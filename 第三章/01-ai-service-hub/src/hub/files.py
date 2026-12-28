"""导入小型文本手册。控制压缩包和解压后文本大小。"""

from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from docx import Document
from fastapi import HTTPException
from pypdf import PdfReader


def parse(name: str, data: bytes) -> str:
    ext = Path(name).suffix.lower()
    try:
        if ext == ".pdf":
            pdf = PdfReader(BytesIO(data))
            if len(pdf.pages) > 80 or pdf.is_encrypted:
                raise ValueError
            body = "\n".join(page.extract_text() for page in pdf.pages)
        elif ext == ".docx":
            with ZipFile(BytesIO(data)) as z:
                if sum(f.file_size for f in z.infolist()) > 12_000_000:
                    raise ValueError
            doc = Document(BytesIO(data))
            body = "\n".join(p.text for p in doc.paragraphs)
            for table in doc.tables:
                body += "\n" + "\n".join(
                    " ".join(c.text for c in row.cells) for row in table.rows
                )
        elif ext in (".txt", ".md"):
            body = data.decode("utf-8-sig")
        else:
            raise HTTPException(415, "请选择 PDF、DOCX 或 UTF-8 文本")
    except HTTPException:
        raise
    except (ValueError, BadZipFile, KeyError, UnicodeError) as exc:
        raise HTTPException(422, "无法解析文档，请检查格式和大小") from exc
    except Exception as exc:
        raise HTTPException(422, "文档无效或已加密") from exc
    if not body.strip() or len(body) > 40000 or "\0" in body:
        raise HTTPException(422, "请提供 1 到 40000 字的可提取文本，不支持扫描件")
    return body.strip()


# 预览与入库共用同一切片逻辑。
def split(body: str) -> list[str]:
    parts = [line.strip() for line in body.splitlines() if line.strip()]
    return [part[i : i + 800] for part in parts for i in range(0, len(part), 800)]
