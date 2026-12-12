"""把台電電子帳單 PDF (密碼 = 會員帳號, 取自 .env 的 TAIPOWER_ID) 轉成文字。

用法: python3 bill_text.py 帳單.pdf [...]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent


def _password() -> str:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    pw = os.environ.get("TAIPOWER_ID", "")
    if not pw:
        sys.exit(".env 沒有 TAIPOWER_ID")
    return pw


def pdf_text(path: str | Path, password: str | None = None) -> str:
    r = PdfReader(str(path))
    if r.is_encrypted:
        if not r.decrypt(password or _password()):
            raise ValueError(f"{path}: 密碼錯誤")
    return "\n".join((p.extract_text() or "") for p in r.pages)


if __name__ == "__main__":
    pw = _password()
    for p in sys.argv[1:]:
        print(f"===== {p} =====")
        print(pdf_text(p, pw))
