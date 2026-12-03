"""Inspect untrusted PDFs in a bounded child process, without rewriting originals."""
import json
from contextlib import closing
import re
import subprocess
import sys
from pathlib import Path

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_BATCH_BYTES = 45 * 1024 * 1024
MAX_FILES = 20


def inspect_pdf(name, content):
    if not name.lower().endswith('.pdf') or not content.lstrip().startswith(b'%PDF-'):
        raise ValueError('请选择有效的 PDF 文件')
    if not content or len(content) > MAX_FILE_BYTES:
        raise ValueError('单份 PDF 不得超过 20 MB')
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--inspect'],
                                input=content, capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise ValueError('PDF 检查超时，请拆分或重新导出文件') from None
    if result.returncode:
        raise ValueError('PDF 无法读取，请检查文件是否损坏或加密')
    info = json.loads(result.stdout)
    # Filename first; only patent-like country + digits + kind codes are inferred.
    pattern = r'(?<![A-Z0-9])([A-Z]{2}\s*\d[\d\s./-]{3,24}[A-Z]\d?)(?![A-Z0-9])'
    match = re.search(pattern, name.upper()) or re.search(pattern, info['text'].upper())
    info['publication'] = re.sub(r'[\s./-]', '', match[1]) if match else ''
    info['name'] = Path(name).stem
    return info


def worker():
    if sys.platform.startswith('linux'):
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
        resource.setrlimit(resource.RLIMIT_AS, (1536 * 1024**2, 1536 * 1024**2))
    import pypdfium2 as pdfium
    content = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise ValueError('file limit')
    with pdfium.PdfDocument(content) as pdf:
        pages = len(pdf)
        if not 1 <= pages <= 2000:
            raise ValueError('page limit')
        text = []
        for index in range(min(pages, 2)):
            with closing(pdf[index]) as page, closing(page.get_textpage()) as textpage:
                count = min(textpage.count_chars(), 16000)
                if count:
                    text.append(textpage.get_text_range(count=count))
        print(json.dumps({'pages': pages, 'text': '\n'.join(text)}))


if __name__ == '__main__':
    worker()
