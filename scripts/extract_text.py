"""Pull the text out of a resume file, for /setup to transcribe into master.md.

    python scripts/extract_text.py ~/Downloads/resume.pdf
    python scripts/extract_text.py resume.docx --out data/resume.txt

--out writes only under Applications/ or data/: the command runs without asking
(.claude/settings.json), so it must not be able to write over anything else.

A .docx needs nothing extra: it is a zip of XML, read with the standard library,
and bulleted paragraphs keep a leading "- ". A PDF needs the pypdf package,
which uv installs with the rest (or `pip install pypdf`). Plain text and
Markdown pass through. An old binary .doc cannot be read; save it as .docx or PDF first.

Layout does not survive. Columns, tables, and text boxes come out in reading
order at best, so the transcription reads this alongside the original, not
instead of it.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import zipfile
import zlib
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fetch_posting import OUT_FOLDERS, out_allowed  # noqa: E402

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"


def paragraphs(node):
    """Every paragraph under `node`, a text box's included, once. Word writes a
    text box twice, as mc:Choice and as an older mc:Fallback copy; only the
    first is read."""
    for child in node:
        if child.tag == f"{MC}Fallback":
            continue
        if child.tag == f"{W}p":
            yield child
        yield from paragraphs(child)


def own_text(p):
    """The text of one paragraph, leaving out any paragraph nested in it (a text
    box anchored in its runs), which paragraphs() yields on its own."""
    for node in p:
        if node.tag in (f"{W}p", f"{MC}Fallback"):
            continue
        if node.tag == f"{W}t" and node.text:
            yield node.text
        elif node.tag == f"{W}tab":
            yield "\t"
        elif node.tag == f"{W}noBreakHyphen":
            yield "-"
        elif node.tag in (f"{W}br", f"{W}cr"):
            yield "\n"
        else:
            yield from own_text(node)


def is_bulleted(p) -> bool:
    """Whether a paragraph is a list line: numbered itself (numId 0 means no
    list), or by one of Word's list styles."""
    num = p.find(f"{W}pPr/{W}numPr")
    if num is not None:
        num_id = num.find(f"{W}numId")
        return num_id is None or num_id.get(f"{W}val") != "0"
    style = p.find(f"{W}pPr/{W}pStyle")
    return style is not None and style.get(f"{W}val", "").startswith(("ListBullet", "ListNumber"))


def docx_text(path: str) -> str:
    """Paragraphs from the body, plus headers and footers -- contact details
    often sit in a header."""
    with zipfile.ZipFile(path) as z:
        parts = [n for n in z.namelist()
                 if re.fullmatch(r"word/(header\d*|document|footer\d*)\.xml", n)]
        parts.sort(key=lambda n: (0 if "header" in n else 1 if "document" in n else 2, n))
        out = []
        for name in parts:
            root = ET.fromstring(z.read(name))
            for p in paragraphs(root):
                text = "".join(own_text(p)).strip()
                if not text:
                    continue
                out.append(("- " if is_bulleted(p) else "") + text)
    return "\n".join(out)


def pdf_text(path: str) -> str:
    try:
        from pypdf import PdfReader
        from pypdf.errors import DependencyError, PyPdfError
    except ImportError:
        raise SystemExit("Reading a PDF needs pypdf. `python scripts/doctor.py` prints the "
                         "command that installs it without removing anything else. Or "
                         "save the resume as .docx, or paste its text, and use that "
                         "instead.")
    try:
        reader = PdfReader(path)
        return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages)
    except (PyPdfError, DependencyError):    # the second: a password, and no cryptography
        raise SystemExit("This PDF cannot be read: it is damaged or has a password. Save it "
                         "again without one, or paste its text.")


def extract(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        try:
            return docx_text(path)
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, ET.ParseError):
            raise SystemExit("This .docx cannot be read: it is damaged, has a password, or is "
                             "an old .doc renamed. Save it again as .docx or PDF.")
    if ext == ".pdf":
        return pdf_text(path)
    if ext in (".txt", ".md", ".markdown", ".text"):
        return open(path, encoding="utf-8", errors="replace").read()
    if ext == ".doc":
        raise SystemExit("An old .doc file cannot be read. Open it and save it as .docx "
                         "or PDF, then run this again.")
    raise SystemExit(f"Don't know how to read {ext or 'that'} files; use .docx, .pdf, "
                     "or .txt.")


def main() -> int:
    # Piped on Windows, stdout is cp1252 and a bullet such as U+25CF would raise.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("path", help="the resume: .docx, .pdf, .txt, or .md")
    ap.add_argument("--out", help="write the text here instead of printing it")
    args = ap.parse_args()
    if args.out and not out_allowed(args.out):
        raise SystemExit(f"--out must be a file under {' or '.join(OUT_FOLDERS)}/, "
                         f"not {args.out}")
    if not os.path.exists(args.path):
        raise SystemExit(f"No such file: {args.path}")
    text = extract(args.path).strip() + "\n"
    if len(text.strip()) < 50:
        print("warning: almost no text came out -- a scanned resume is an image, and "
              "needs its text pasted instead", file=sys.stderr)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {len(text.split())} words to {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
