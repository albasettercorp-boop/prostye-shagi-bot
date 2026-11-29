"""Создаёт PDF-заглушки для всех файлов из products.yaml, которых ещё нет.

Запуск:  python tools/make_placeholders.py
Готовые PDF от других агентов просто кладутся поверх по тем же путям.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_catalog  # noqa: E402


def tiny_pdf(text: str) -> bytes:
    """Минимальный валидный PDF с одной строкой латиницы (без внешних библиотек)."""
    safe = text.encode("ascii", "replace").decode().replace("\\", "/").replace("(", "[").replace(")", "]")
    stream = f"BT /F1 18 Tf 50 780 Td ({safe}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def main() -> None:
    catalog = load_catalog(ROOT / "products.yaml", ROOT)
    for p in catalog.products.values():
        for label, spec in (("LEAD MAGNET", p.lead_magnet), ("PAID", p.paid)):
            if not spec or spec.exists:
                continue
            spec.path.parent.mkdir(parents=True, exist_ok=True)
            spec.path.write_bytes(tiny_pdf(f"PLACEHOLDER {label}: {p.key} - replace with the real PDF"))
            print(f"создана заглушка: {spec.path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
