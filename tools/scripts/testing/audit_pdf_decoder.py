"""Real Docling/RapidOCR smoke checks (not mocked, needs local model weights)."""
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from foundation.documents.parser import parse_pdf
from foundation.documents.progress import document_progress


def write_native_pdf(path):
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 20 Tf 50 740 Td (Android API Level 33) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(path)


def write_scanned_pdf(path):
    image = Image.new("RGB", (1240, 1754), "white")
    font = ImageFont.truetype("DejaVuSans.ttf", 46)
    ImageDraw.Draw(image).text((100, 180), "Android API Level 33", fill="black", font=font)
    image.save(path, "PDF", resolution=150)


def main():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        native = root / "native.pdf"
        write_native_pdf(native)
        events = []
        with document_progress(events.append):
            result = parse_pdf(native)
        assert events[-1] == {"phase": "serializing"}
        assert "Android API Level 33" in result.markdown
        assert result.structure["page_count"] == 1
        assert result.structure["native"]["pages"]
        print("PDF_NATIVE=passed", flush=True)

        scanned = root / "scanned.pdf"
        write_scanned_pdf(scanned)
        events = []
        with document_progress(events.append):
            result = parse_pdf(scanned)
        assert events[-1] == {"phase": "serializing"}
        assert "Android API Level 33" in result.markdown
        assert result.structure["page_count"] == 1
        print("PDF_RAPIDOCR=passed", flush=True)


if __name__ == "__main__":
    main()
