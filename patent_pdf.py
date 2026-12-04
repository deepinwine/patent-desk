from datetime import date
from io import BytesIO
from pathlib import Path
import re
import sys
import unicodedata


MAX_PAGES = 250
MAX_TEXT = 300_000
PUBLICATION = re.compile(r'\b(?:CN|US|EP|WO|JP|KR)\s*[- ]?\s*(?:\d[\d/,. -]{4,24}\d)\s*[A-Z]\d?\b', re.I | re.ASCII)
FIELD_MARKER = re.compile(r'\([0-9]{2}\)|(?:地址|发明人|代理机构|摘要|申请日|申请号)\s*[:：]?')


def extract_pdf(content):
    import tempfile
    from extraction_worker import extract
    with tempfile.TemporaryDirectory(prefix='patent-research-pdf-') as directory:
        path = Path(directory)/'source.pdf'
        path.write_bytes(content)
        result = extract(path, 'source.pdf', 'pdf')
        return result['text'], result['front'], result['status']


def _extract_pdf_in_process(content):
    vendor = str(Path(__file__).resolve().parent / 'vendor')
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    from pypdf import PdfReader

    pages = []
    size = 0
    truncated = False
    incomplete = False
    try:
        reader = PdfReader(BytesIO(content), strict=False)
        if reader.is_encrypted and not reader.decrypt(''):
            return '', '', 'PDF 已加密，未提取正文'
        page_count = len(reader.pages)
        for index in range(min(page_count, MAX_PAGES)):
            try:
                page_text = (reader.pages[index].extract_text() or '').replace('\x00', '').strip()
            except Exception:
                page_text = ''
                incomplete = True
            pages.append(page_text[:MAX_TEXT-size])
            size += len(page_text)
            if size >= MAX_TEXT:
                truncated = size > MAX_TEXT or index + 1 < page_count
                break
        truncated |= page_count > MAX_PAGES
    except Exception:
        incomplete = True
    text = '\n\n'.join(part for part in pages if part)
    if truncated:
        status = '已提取部分正文，达到页数或长度上限'
    elif text and incomplete:
        status = '已提取部分正文，个别页面无法读取'
    elif text:
        status = '已提取正文'
    elif incomplete:
        status = '无法读取正文，已保留 PDF 原件'
    else:
        status = '未找到文本层，可能是扫描件'
    return text, pages[0] if pages else '', status


def extract_metadata(filename, front_page):
    front = unicodedata.normalize('NFKC', front_page[:16_000])
    stem = Path(filename).stem.strip()

    def labeled(pattern):
        match = re.search(pattern + r'[ \t]*[:：]?[ \t]*(?:\n[ \t]*)?([^\n]+)', front, re.I)
        return FIELD_MARKER.split(match[1], 1)[0].strip() if match else ''

    title = labeled(r'发明名称|实用新型名称|外观设计名称|\(54\)[ \t]*(?:TITLE[ \t]*)?')
    company = labeled(r'申请人|专利权人|APPLICANT')
    publication = None
    number_field = re.search(r'(?:申请公布号|授权公告号|公开\(公告\)号|公开号|公告号|\(10\))[^\n]*\n?[^\n]*', front)
    for source in (stem, number_field[0] if number_field else '', '\n'.join(front.splitlines()[:6])):
        publication = PUBLICATION.search(source)
        if publication:
            break
    filing_date = ''
    match = re.search(r'申请日(?:期)?[\s:：]*(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})', front)
    if match:
        try:
            filing_date = date(*map(int, match.groups())).isoformat()
        except ValueError:
            pass
    return {
        'title': (title or stem or 'PDF 专利资料')[:300],
        'company': company[:160],
        'publication': re.sub(r'[^A-Z0-9]', '', publication[0].upper()) if publication else '',
        'filing_date': filing_date,
    }
