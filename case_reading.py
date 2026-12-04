"""Conservative, local extraction for the case image-and-text view."""
from datetime import datetime
from html import escape
from pathlib import Path
import posixpath
import re
import sys
from xml.etree import ElementTree as ET
import zipfile


SCHEMA = """
CREATE TABLE IF NOT EXISTS case_reading (
 case_id INTEGER PRIMARY KEY REFERENCES cases(id), source_id INTEGER,
 first_claim TEXT NOT NULL DEFAULT '', figure BLOB, image_type TEXT NOT NULL DEFAULT '',
 extracted_at TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '',
 manual_claim INTEGER NOT NULL DEFAULT 0, manual_figure INTEGER NOT NULL DEFAULT 0
)
"""
CLAIMS = re.compile(r'^\s*(?:权\s*利\s*要\s*求\s*书|claims?)\s*[:：]?\s*$', re.I)
END = re.compile(r'^\s*(?:说明书(?:摘要|附图)?|摘要(?:附图)?|附图说明|abstract|description|drawings?)\s*[:：]?\s*$', re.I)
FIGURE = re.compile(r'^\s*(?:摘\s*要\s*附\s*图|说明书摘要附图|abstract drawing)\s*[:：]?\s*$', re.I)
NUMBER = re.compile(r'^\s*(?:[（(]\s*(\d{1,3})\s*[）)]|(\d{1,3})\s*[.．、:：)）](?!\d)|(\d{1,3})(?=\s+一\s*种))\s*(\S.*)$')
FOOTER = re.compile(r'^\s*(?:\d{1,3}[/／]\d{1,3}\s*页?|\d{1,3}|第\s*\d+\s*页)\s*$')
WORD_NS = {'w':'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
           'a':'http://schemas.openxmlformats.org/drawingml/2006/main'}


def image_type(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith((b'GIF87a',b'GIF89a')):
        return 'image/gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    return ''


def first_claim(lines):
    active = False
    claim = []
    for line in lines:
        if END.fullmatch(line):
            if claim:
                break
            active = False
        if CLAIMS.fullmatch(line):
            active = True
            continue
        if not active or FOOTER.fullmatch(line):
            continue
        number = NUMBER.match(line)
        index = next((int(value) for value in number.groups()[:3] if value is not None), 0) if number else 0
        if not claim:
            if index == 1:
                claim.append(line.strip())
            elif index > 1:
                return ''
        elif index > 1:
            break
        else:
            claim.append(line.strip())
    return '\n'.join(claim).strip()


def docx(path):
    lines = []
    pictures = []
    in_figure = False
    with zipfile.ZipFile(path) as archive:
        def xml(name):
            if archive.getinfo(name).file_size > 12*1024*1024:
                raise ValueError('Word XML 太大')
            return ET.fromstring(archive.read(name))
        document = xml('word/document.xml')
        links = {}
        if 'word/_rels/document.xml.rels' in archive.namelist():
            links = {rel.get('Id'):rel.get('Target','') for rel in xml('word/_rels/document.xml.rels')
                     if rel.get('Type','').endswith('/image') and rel.get('TargetMode')!='External'}
        counters = {}
        for paragraph in document.findall('.//w:p',WORD_NS):
            text = ''.join(node.text or '' for node in paragraph.findall('.//w:t',WORD_NS))
            numbering = paragraph.find('./w:pPr/w:numPr/w:numId',WORD_NS)
            if CLAIMS.fullmatch(text):
                counters.clear()
            if numbering is not None and text.strip() and not NUMBER.match(text):
                uid = numbering.get('{'+WORD_NS['w']+'}val')
                counters[uid] = counters.get(uid,0)+1
                text = f'{counters[uid]}. {text}'
            lines.append(text)
            if FIGURE.fullmatch(text):
                in_figure = True
            elif CLAIMS.fullmatch(text) or END.fullmatch(text):
                in_figure = False
            if not in_figure:
                continue
            for blip in paragraph.findall('.//a:blip',WORD_NS):
                key = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                target = posixpath.normpath(posixpath.join('word',links.get(key,'')))
                if target.startswith('word/media/') and archive.getinfo(target).file_size <= 12*1024*1024:
                    payload = archive.read(target)
                    if image_type(payload):
                        pictures.append(payload)
    return first_claim(lines), pictures[0] if len(pictures)==1 else None


def pdf(path, display_name):
    with path.open('rb') as source:
        if not source.read(5)==b'%PDF-':
            return '',None
    vendor = str(Path(__file__).resolve().parent/'vendor')
    if vendor not in sys.path:
        sys.path.insert(0,vendor)
    from pypdf import PdfReader
    reader = PdfReader(path,strict=False)
    lines = []
    pictures = []
    for page in reader.pages[:150]:
        text = (page.extract_text() or '').splitlines()
        lines.extend(text)
        explicit = any(FIGURE.fullmatch(line) for line in text) or (len(reader.pages)==1 and '摘要附图' in display_name)
        if explicit:
            images = list(page.images)
            if len(images)==1 and image_type(images[0].data):
                pictures.append(images[0].data)
    return first_claim(lines), pictures[0] if len(pictures)==1 else None


def extract(path, name):
    suffix = Path(name).suffix.lower()
    try:
        if suffix == '.docx':
            claim, figure = docx(path)
        elif suffix == '.pdf':
            claim, figure = pdf(path,name)
        elif '摘要附图' in name and suffix in {'.png','.jpg','.jpeg','.webp','.gif'} and path.stat().st_size <= 12*1024*1024:
            payload = path.read_bytes()
            claim, figure = '', payload if image_type(payload) else None
        else:
            return '',None,'当前文件格式不支持自动提取'
        if figure and len(figure)>12*1024*1024:
            figure = None
        claim = claim if len(claim)<=100000 else ''
        return claim,figure,'已处理' if claim or figure else '未识别到摘要附图或第一权利要求'
    except Exception:
        return '',None,'提取失败，可人工填写'


def refresh(db, directory, attachment, preserve_manual=False, extracted=None):
    cid, name = attachment['case_id'], attachment['name']
    claim, figure, status = extracted if extracted is not None else extract(directory/'uploads'/attachment['stored'],name)
    stamp = datetime.now().isoformat(timespec='seconds')
    db.execute("""INSERT INTO case_reading(case_id,source_id,first_claim,figure,image_type,extracted_at,status)
      VALUES(?,?,?,?,?,?,?) ON CONFLICT(case_id) DO UPDATE SET
      source_id=excluded.source_id,extracted_at=excluded.extracted_at,status=excluded.status,
      first_claim=CASE WHEN ? AND manual_claim THEN first_claim ELSE excluded.first_claim END,
      figure=CASE WHEN ? AND manual_figure THEN figure ELSE excluded.figure END,
      image_type=CASE WHEN ? AND manual_figure THEN image_type ELSE excluded.image_type END,
      manual_claim=CASE WHEN ? THEN manual_claim ELSE 0 END,
      manual_figure=CASE WHEN ? THEN manual_figure ELSE 0 END""",
       (cid,attachment['id'],claim,figure,image_type(figure) if figure else '',stamp,status,*([int(preserve_manual)]*5)))


def initialize(db, directory, limit=100):
    rows = db.execute("""SELECT a.* FROM cases c
      JOIN attachments a ON a.id=coalesce(
        (SELECT attachment_id FROM final_application_files f WHERE f.case_id=c.id),
        (SELECT id FROM attachments b WHERE b.case_id=c.id AND b.category='申请文件' ORDER BY b.id DESC LIMIT 1))
      LEFT JOIN case_reading r ON r.case_id=c.id
      WHERE c.deleted_at='' AND (r.case_id IS NULL OR r.extracted_at='') ORDER BY c.id LIMIT ?""",(limit,)).fetchall()
    for row in rows:
        refresh(db,directory,row,True)
    return len(rows)


def read_rows(db, ids):
    if not ids:
        return {}
    return {r['case_id']:r for r in db.execute(
        'SELECT case_id,source_id,first_claim,figure IS NOT NULL AS has_figure,extracted_at,status,manual_claim,manual_figure'
        +' FROM case_reading WHERE case_id IN ('+','.join('?' for _ in ids)+')',ids)}


def card(index, case, data, detail, attachment, keyword='', edit=False, files=(), comment='', star=''):
    cid = case['id']
    name = escape(case['name'])
    number = escape(case['number'] or '待补录')
    sequence = f'<span class="reading-sequence" aria-label="序号 {index}">{index}</span>'
    if not edit:
        sequence = (f'<label class="reading-selection-mark">{sequence}'
                    f'<input type="checkbox" form="reading-selection" name="case_ids" value="{cid}" '
                    f'aria-label="勾选第 {index} 件 {name}"></label>')
    image = f'<a href="/reading/figure?id={cid}" target="_blank" rel="noopener" title="查看原图"><img src="/reading/figure?id={cid}" alt="{name} 摘要附图" loading="lazy"></a>' if data.get('has_figure') else '<span class="muted">暂无摘要附图</span>'
    original = f'<a href="{escape(attachment)}" target="_blank" rel="noopener">查看申请文件全文</a>' if attachment else ''
    claim = data.get('first_claim','')
    if edit:
        fields = ''.join(f'<label>{label}<input name="{key}_{cid}" value="{escape(case[key] or "")}" {extra}></label>' for key,label,extra in
                         (('number','案号',''),('name','案件名称',''),('application_date','申请日','type="date"'),
                          ('department','部门',''),('inventors','发明人','')))
        options = '<option value="">未指定</option>'+''.join(
            f'<option value="{f["id"]}" {"selected" if data.get("display_source")==f["id"] else ""}>{escape(f["name"])}</option>' for f in files)
        return f'''<article class="reading-card">{sequence}<div class="reading-figure">{image}<label>更换摘要附图<input type="file" name="figure_{cid}" accept="image/png,image/jpeg,image/gif,image/webp"></label>
          <label><input type="checkbox" name="clear_{cid}" value="1">清空摘要附图</label></div>
          <div class="reading-text"><input type="hidden" name="case_{cid}" value="{cid}"><div class="reading-fields">{fields}</div>
          <label>主申请文件<select name="source_{cid}">{options}</select></label>
          <label>第一权利要求<textarea name="claim_{cid}" rows="5">{escape(claim)}</textarea></label></div></article>'''
    parts = re.split('('+re.escape(keyword)+')',claim,flags=re.I) if keyword else [claim]
    body = ''.join(f'<mark>{escape(value)}</mark>' if i%2 else escape(value) for i,value in enumerate(parts))
    metadata = ''.join(f'<div data-reading-field="{key}"><dt>{label}</dt><dd>{escape(case[key] or "") or "—"}</dd></div>' for key,label in
                       (('application_date','申请日'),('department','部门'),('inventors','发明人')))
    return f'''<article class="reading-card" id="reading-case-{cid}">{sequence}<div class="reading-figure">{image}</div><div class="reading-text">
      <div class="reading-card-top"><a data-reading-field="number" href="{escape(detail)}" target="_blank" rel="noopener">{number}</a>{star}</div>
      <h3 data-reading-field="name">{name}</h3><dl>{metadata}</dl>
      <div data-reading-field="claim"><strong>第一权利要求</strong><p class="reading-claim">{body or "—"}</p>
      {"<button type='button' class='button-secondary' data-reading-expand>展开</button> <button type='button' class='button-secondary' data-reading-copy>复制全文</button>" if claim else ""}
      </div><div data-reading-field="file">{original}</div>{comment}</div></article>'''
