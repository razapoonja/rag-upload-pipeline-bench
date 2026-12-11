import hashlib
import io
import re
import zipfile

import pikepdf
import yara_x
from oletools.olevba import VBA_Parser

RULES = r'''
rule eicar_test_file {
  strings: $a = "EICAR-STANDARD-ANTIVIRUS-TEST-FILE"
  condition: $a
}
rule pe_executable {
  condition: uint16(0) == 0x5A4D and uint32(uint32(0x3C)) == 0x00004550
}
rule powershell_download_cradle {
  strings:
    $a = "DownloadString" nocase
    $b = "IEX" nocase
    $c = "FromBase64String" nocase
  condition: 2 of them and filesize < 2MB
}
rule office_dde_field {
  strings: $a = /DDEAUTO|\\bDDE\\b/
  condition: $a
}
'''

MAX_ENTRIES = 20_000
MAX_CENTRAL_DIR = 2 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 256 * 1024 * 1024
MAX_RATIO = 200
MAX_DEPTH = 3
SCRIPT_RE = re.compile(rb"<script\b|\bon[a-z]+\s*=|javascript:", re.I)

_compiled = yara_x.compile(RULES)


class Blocked(Exception):
    pass


def sniff(data):
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        return "zip"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "ole"
    head = data[:512].lstrip().lower()
    if head.startswith(b"<svg") or b"<svg" in head[:200]:
        return "svg"
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return "html"
    return "text"


def yara(data, findings, where=""):
    for r in yara_x.Scanner(_compiled).scan(data).matching_rules:
        findings.append(f"yara:{r.identifier}{where}")


def check_zip(data, findings, depth, budget):
    if depth > MAX_DEPTH:
        raise Blocked("archive nested too deep")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise Blocked(f"bad zip: {e}")
    infos = z.infolist()
    if len(infos) > MAX_ENTRIES:
        raise Blocked("too many entries")
    names = set()
    for info in infos:
        n = info.filename
        if n in names:
            raise Blocked("duplicate entry name")
        names.add(n)
        if n.startswith("/") or ".." in n.split("/"):
            raise Blocked("path traversal")
        if n.endswith("/"):
            continue
        produced = 0
        chunks = []
        try:
            with z.open(info) as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    produced += len(chunk)
                    budget[0] += len(chunk)
                    if budget[0] > MAX_TOTAL_UNCOMPRESSED:
                        raise Blocked("expands past total limit")
                    if info.compress_size and produced / max(info.compress_size, 1) > MAX_RATIO and produced > 16 << 20:
                        raise Blocked("compression ratio too high")
                    if produced <= 32 << 20:
                        chunks.append(chunk)
        except zipfile.BadZipFile as e:
            raise Blocked(f"bad zip: {e}")
        except (zlib_error(), EOFError) as e:
            raise Blocked(f"corrupt member: {e}")
        member = b"".join(chunks)
        low = n.lower()
        if low.endswith("vbaproject.bin"):
            findings.append("office:vba_project")
        if low.endswith(".rels") and b'TargetMode="External"' in member and (b"attachedTemplate" in member or b"oleObject" in member):
            findings.append("office:remote_template_or_object")
        if low.endswith((".xml",)) and (b"DDEAUTO" in member or b" DDE " in member):
            findings.append("office:dde")
        yara(member, findings, f"@{n}")
        if sniff(member) == "zip":
            check_zip(member, findings, depth + 1, budget)


def zlib_error():
    import zlib
    return zlib.error


PDF_ACTION_KEYS = ("/JS", "/JavaScript", "/Launch", "/EmbeddedFile", "/XFA", "/OpenAction", "/AA")


def check_pdf(data, findings):
    revisions = data.count(b"%%EOF")
    if revisions > 1:
        findings.append(f"pdf:incremental_revisions={revisions}")
    try:
        pdf = pikepdf.open(io.BytesIO(data))
    except pikepdf.PasswordError:
        raise Blocked("encrypted with a real password")
    except Exception as e:
        raise Blocked(f"unparseable pdf: {type(e).__name__}")
    root = pdf.Root
    oa = root.get("/OpenAction")
    if oa is not None and isinstance(oa, pikepdf.Dictionary) and oa.get("/S") in (pikepdf.Name.JavaScript, pikepdf.Name.Launch):
        findings.append("pdf:open_action_script")
    if "/AA" in root:
        findings.append("pdf:document_aa")
    names = root.get("/Names")
    if names is not None:
        if "/JavaScript" in names:
            findings.append("pdf:javascript_name_tree")
        if "/EmbeddedFiles" in names:
            findings.append("pdf:embedded_files")
    acro = root.get("/AcroForm")
    if acro is not None and "/XFA" in acro:
        findings.append("pdf:xfa")
    uris = 0
    for page in pdf.pages:
        if "/AA" in page.obj:
            findings.append("pdf:page_aa")
            break
    for page in pdf.pages:
        for annot in page.obj.get("/Annots", []) or []:
            a = annot.get("/A")
            if a is not None and a.get("/S") == pikepdf.Name.URI:
                uris += 1
            if a is not None and a.get("/S") in (pikepdf.Name.JavaScript, pikepdf.Name.Launch):
                findings.append("pdf:annotation_action")
    return pdf


def hidden_text_pdf(pdf):
    hits = 0
    for page in pdf.pages:
        fill_white = False
        tiny = False
        for operands, op in pikepdf.parse_content_stream(page):
            o = str(op)
            if o == "rg":
                fill_white = all(float(x) > 0.97 for x in operands)
            elif o == "g":
                fill_white = float(operands[0]) > 0.97
            elif o == "Tf":
                tiny = float(operands[1]) < 2
            elif o in ("Tj", "TJ", "'", '"') and (fill_white or tiny):
                hits += 1
    return hits


def scan(name, data):
    findings = []
    sha = hashlib.sha256(data).hexdigest()
    kind = sniff(data)
    ext = name.rsplit(".", 1)[-1].lower()
    try:
        if ext == "pdf" and kind != "pdf":
            raise Blocked("type mismatch: .pdf is not a PDF")
        if ext in ("docx", "xlsx", "pptx", "docm", "xlsm") and kind != "zip":
            raise Blocked("type mismatch: office file is not a zip")
        yara(data, findings)
        hidden = 0
        if kind == "zip":
            check_zip(data, findings, 0, [0])
        elif kind == "pdf":
            pdf = check_pdf(data, findings)
            hidden = hidden_text_pdf(pdf)
            if hidden:
                findings.append(f"trust:hidden_text_ops={hidden}")
        elif kind == "ole":
            vp = VBA_Parser(name, data=data)
            if vp.detect_vba_macros():
                findings.append("office:ole_vba")
            vp.close()
        elif kind in ("html", "svg"):
            if SCRIPT_RE.search(data):
                findings.append(f"{kind}:active_content")
    except Blocked as b:
        return {"verdict": "block", "reason": str(b), "sha256": sha, "findings": findings}
    block = [f for f in findings if not f.startswith(("trust:", "pdf:incremental"))]
    verdict = "block" if block else ("warn" if findings else "clean")
    return {"verdict": verdict, "sha256": sha, "findings": findings}
