"""本地生成最小手册，覆盖支持的格式与不可读文件。"""

from io import BytesIO

import pytest
from docx import Document
from fastapi import HTTPException
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from hub.files import parse, split


# DOCX 的段落和表格都会被提取；txt 带 BOM 能解码，900 字长行切成两片。
def test_word_and_text() -> None:
    # 用 python-docx 现造一个带段落和表格的文档，不依赖二进制样例文件。
    word = Document()
    word.add_paragraph("E17 请拍照")
    word.add_table(1, 1).cell(0, 0).text = "E26 核对订单"
    raw = BytesIO()
    word.save(raw)
    result = parse("资料.DOCX", raw.getvalue())
    # 段落和表格的文字都会被抽出，并按非空行各成一片。
    assert split(result) == ["E17 请拍照", "E26 核对订单"]
    # 带 BOM 的 UTF-8 文本能正确解码，900 字的长行切成 800 和 100 两片。
    assert parse("手册.txt", result.encode("utf-8-sig")) == result
    assert len(split(parse("手册.md", b"E17 " + b"X" * 900))) == 2


# 手工拼一个只有一句英文的最小 PDF，验证能抽出文字并去掉首尾空白。
def test_pdf() -> None:
    # 手工拼一页最小 PDF：加字体资源，再把一句英文作为内容流写入。
    pdf = PdfWriter()
    page = pdf.add_blank_page(width=360, height=240)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    body = DecodedStreamObject()
    body.set_data(b"BT /F1 16 Tf 20 120 Td (E17 support) Tj ET")
    page[NameObject("/Contents")] = body
    raw = BytesIO()
    pdf.write(raw)
    # 解析后去掉首尾空白，只剩这一句英文。
    assert parse("manual.pdf", raw.getvalue()) == "E17 support"


# 损坏、空内容和不支持的格式只返回 415 或 422，不能抛未处理异常。
@pytest.mark.parametrize(
    "filename", ["broken.docx", "empty.pdf", "empty.md", "file.txt", "legacy.doc"]
)
def test_invalid(filename: str) -> None:
    with pytest.raises(HTTPException) as error:
        parse(filename, b"\x00")
    assert error.value.status_code in {415, 422}
