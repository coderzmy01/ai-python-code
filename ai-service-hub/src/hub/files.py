"""导入小型文本手册。控制压缩包和解压后文本大小。"""

from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from docx import Document
from fastapi import HTTPException
from pypdf import PdfReader


# 按扩展名解析上传文件，把正文抽成纯文本；类型、大小不合规都转成 HTTP 错误。
def parse(name: str, data: bytes) -> str:
    ext = Path(name).suffix.lower()
    try:
        if ext == ".pdf":
            # 加密或超过 80 页的 PDF 直接拒绝，避免解出乱码或占用过多内存。
            pdf = PdfReader(BytesIO(data))
            if len(pdf.pages) > 80 or pdf.is_encrypted:
                raise ValueError
            body = "\n".join(page.extract_text() for page in pdf.pages)
        elif ext == ".docx":
            # 先看压缩包内文件的解压后总大小，防 ZIP 炸弹再交给 python-docx。
            with ZipFile(BytesIO(data)) as z:
                if sum(f.file_size for f in z.infolist()) > 12_000_000:
                    raise ValueError
            doc = Document(BytesIO(data))
            # 正文段落之外也拼上表格，手册常把条款放在表格里。
            body = "\n".join(p.text for p in doc.paragraphs)
            for table in doc.tables:
                body += "\n" + "\n".join(
                    " ".join(c.text for c in row.cells) for row in table.rows
                )
        elif ext in (".txt", ".md"):
            # 用 utf-8-sig 兼容带 BOM 的文本文件。
            body = data.decode("utf-8-sig")
        else:
            raise HTTPException(415, "请选择 PDF、DOCX 或 UTF-8 文本")
    except HTTPException:
        # 自己抛出的 415 原样保留；其他解析异常统一转成 422，不暴露库细节。
        raise
    except (ValueError, BadZipFile, KeyError, UnicodeError) as exc:
        raise HTTPException(422, "无法解析文档，请检查格式和大小") from exc
    except Exception as exc:
        raise HTTPException(422, "文档无效或已加密") from exc
    # 统一限制提取后 1 到 40000 字；含 NUL 多半是二进制文件误改了扩展名。
    if not body.strip() or len(body) > 40000 or "\0" in body:
        raise HTTPException(422, "请提供 1 到 40000 字的可提取文本，不支持扫描件")
    return body.strip()


# 预览与入库共用同一切片逻辑。
def split(body: str) -> list[str]:
    # 先按非空行切成条目，超过 800 字的行再硬切成多片。
    parts = [line.strip() for line in body.splitlines() if line.strip()]
    return [part[i : i + 800] for part in parts for i in range(0, len(part), 800)]
