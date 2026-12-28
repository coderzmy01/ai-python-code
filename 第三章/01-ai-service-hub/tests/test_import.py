"""本地生成最小手册，覆盖支持的格式与不可读文件。"""

from io import BytesIO

import pytest
from docx import Document
from fastapi import HTTPException
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from hub.files import parse, split


def test_word_and_text() -> None:
    word = Document()
    word.add_paragraph("E17 请拍照")
    word.add_table(1, 1).cell(0, 0).text = "E26 核对订单"
    raw = BytesIO()
    word.save(raw)
    result = parse("资料.DOCX", raw.getvalue())
    assert split(result) == ["E17 请拍照", "E26 核对订单"]
    assert parse("手册.txt", result.encode("utf-8-sig")) == result
    assert len(split(parse("手册.md", b"E17 " + b"X" * 900))) == 2


def test_pdf() -> None:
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
    assert parse("manual.pdf", raw.getvalue()) == "E17 support"


@pytest.mark.parametrize(
    "filename", ["broken.docx", "empty.pdf", "empty.md", "file.txt", "legacy.doc"]
)
def test_invalid(filename: str) -> None:
    with pytest.raises(HTTPException) as error:
        parse(filename, b"\x00")
    assert error.value.status_code in {415, 422}
