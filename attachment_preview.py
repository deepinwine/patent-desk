"""Render attachments in a bounded child process; never return source files."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from flask import Response, abort, render_template, request

import app as legacy


def preview_response(service, user):
    try:
        ident = int(request.args.get('id', ''))
        page = int(request.args.get('page', '0'))
    except ValueError:
        abort(400, '附件或页码无效。')
    if page < 0 or page >= 500:
        abort(404, '页码不存在。')
    with legacy.connect(service.shared) as db:
        row = db.execute("""SELECT a.* FROM attachments a JOIN cases c ON c.id=a.case_id
            WHERE a.id=? AND c.deleted_at=''""", (ident,)).fetchone()
    if not row:
        abort(404, '附件不存在。')
    uploads = (service.shared / 'uploads').resolve()
    source = (uploads / row['stored']).resolve()
    if source.parent != uploads or not source.is_file():
        abort(404, '附件不存在。')
    if source.stat().st_size > 50 * 1024 * 1024:
        abort(413, '附件过大，无法在线预览。')
    # Nothing in the conversion directory is exposed by a static web route.
    with tempfile.TemporaryDirectory(prefix='patent-preview-') as temporary:
        folder = Path(temporary)
        job = {'source': str(source), 'name': row['name'], 'page': page,
               'output': str(folder), 'watermark': user['username']+' · '+dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--worker'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)
        try:
            stdout, _ = process.communicate(json.dumps(job).encode(), timeout=40)
        except subprocess.TimeoutExpired:
            if os.name != 'nt':
                import signal
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.communicate()
            abort(422, '附件转换超时，请联系负责人提供 PDF 版本。')
        if process.returncode != 0:
            abort(422, '此文件暂不能预览。支持 PDF、图片、文本及 Office 文档；Office 预览需要服务器安装 LibreOffice。')
        result = json.loads(stdout)
        if page >= result['count']:
            abort(404, '页码不存在。')
        if request.path == '/preview/page':
            service.audit(user['storage_key'], '在线预览附件', [('ledger', row['case_id'], ident, page)])
            return Response((folder / 'page.png').read_bytes(), mimetype='image/png')
        return render_template('team_preview.html', name=row['name'], ident=ident,
            page=page, count=result['count'], case_id=row['case_id'])


def memory_limit_mb():
    """Address-space cap for one conversion; newer LibreOffice builds reserve far more than distro packages."""
    limit = int(os.environ.get('PATENT_DESK_PREVIEW_MEMORY_MB', '1536'))
    if not 256 <= limit <= 1048576:
        raise ValueError('PATENT_DESK_PREVIEW_MEMORY_MB out of range')
    return limit


def worker(job):
    if sys.platform.startswith('linux'):
        import resource
        memory = memory_limit_mb() * 1024**2
        resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_FSIZE, (100 * 1024**2, 100 * 1024**2))
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    Image.MAX_IMAGE_PIXELS = 25_000_000
    source = Path(job['source'])
    folder = Path(job['output'])
    suffix = Path(job['name']).suffix.lower()
    page = job['page']
    font_path = os.environ.get('PATENT_DESK_PREVIEW_FONT', '')
    candidates = [font_path, '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
                  '/System/Library/Fonts/PingFang.ttc', '/System/Library/Fonts/Supplemental/Arial Unicode.ttf']
    font = next((ImageFont.truetype(path, 20) for path in candidates if path and Path(path).is_file()), ImageFont.load_default())
    count = 1
    if suffix in ('.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.odt', '.ods', '.odp', '.rtf'):
        import shutil
        executable = shutil.which('libreoffice') or shutil.which('soffice')
        if not executable:
            raise ValueError('LibreOffice unavailable')
        staged = folder / ('document'+suffix)
        shutil.copyfile(source, staged)
        # Dedicated profile prevents another conversion process from consuming this job.
        subprocess.run([executable, '-env:UserInstallation='+(folder / 'profile').as_uri(),
            '--headless', '--nologo', '--nodefault', '--norestore', '--convert-to', 'pdf',
            '--outdir', str(folder), str(staged)], check=True, timeout=25, capture_output=True)
        source = folder / 'document.pdf'
        suffix = '.pdf'
    if suffix == '.pdf':
        import pypdfium2 as pdfium
        with pdfium.PdfDocument(str(source)) as pdf:
            count = len(pdf)
            if not 1 <= count <= 500 or page >= count:
                raise ValueError('page limit')
            with closing(pdf[page]) as pdf_page:
                width, height = pdf_page.get_size()
                if min(width, height) <= 0:
                    raise ValueError('invalid dimensions')
                scale = min(1.6, 1800 / max(width, height))
                bitmap = pdf_page.render(scale=scale)
                image = bitmap.to_pil().convert('RGB')
                bitmap.close()
    elif suffix in ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.tif', '.tiff', '.webp'):
        with Image.open(source) as original:
            count = min(getattr(original, 'n_frames', 1), 500)
            if page >= count:
                raise ValueError('page limit')
            original.seek(page)
            image = ImageOps.exif_transpose(original).convert('RGB')
            image.thumbnail((1800, 2400))
    elif suffix in ('.txt', '.csv', '.md', '.log'):
        raw = source.read_bytes()
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError('text limit')
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('gb18030')
        lines = []
        for line in text.splitlines():
            # Wrap by measured glyph widths so mixed Chinese/Latin remains readable.
            current = ''
            for character in line:
                if font.getlength(current+character) > 1060:
                    lines.append(current)
                    current = ''
                current += character
            lines.append(current)
        count = max(1, (len(lines)+43)//44)
        if count > 500 or page >= count:
            raise ValueError('page limit')
        image = Image.new('RGB', (1200, 1500), 'white')
        draw = ImageDraw.Draw(image)
        for index, line in enumerate(lines[page*44:(page+1)*44]):
            draw.text((60, 60+index*30), line, font=font, fill='#222222')
    else:
        raise ValueError('unsupported file')
    # Burn the viewer identity into the raster, instead of an easily removed HTML layer.
    image = ImageOps.expand(image, border=(0, 0, 0, 42), fill='white')
    draw = ImageDraw.Draw(image)
    label = job['watermark']
    for y in range(120, image.height, 420):
        draw.text((max(12, image.width//5), y), label, font=font, fill='#a0a0a0', stroke_width=0)
    draw.text((12, image.height-30), label, font=font, fill='#666666')
    image.save(folder / 'page.png', format='PNG')
    print(json.dumps({'count': count}))


if __name__ == '__main__':
    worker(json.load(sys.stdin))
