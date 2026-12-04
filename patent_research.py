import uuid
import csv
from datetime import date
from html import escape
from hashlib import sha256
from io import StringIO
from pathlib import Path
from re import split, sub
from zipfile import ZipFile, ZIP_DEFLATED

from patent_pdf import MAX_TEXT, extract_metadata, extract_pdf


BASE = '/patent-research'
IMPORTANCE = ('', '5', '4', '3', '2', '1')
FIELDS = (
    ('title', '专利标题', 300),
    ('company', '公司／申请人', 160),
    ('technology', '技术类别', 120),
    ('publication', '公开号', 80),
    ('tags', '标签', 250),
    ('filing_date', '申请日', 10),
)


def find_record(db, record_id):
    record = db.execute('SELECT * FROM patent_research WHERE id=?', (record_id,)).fetchone()
    if not record:
        raise LookupError('调研记录不存在')
    return record


def save_record(db, fields, uploads):
    values = {name: fields.get(name, '').strip() for name, _, _ in FIELDS}
    files = [(name, content) for name, content in uploads if name and content is not None]
    if not values['title'] and files:
        values['title'] = Path(files[0][0]).stem.strip()
    if not values['title']:
        raise ValueError('请填写专利标题，或选择要上传的文件')
    for name, label, limit in FIELDS:
        if len(values[name]) > limit:
            raise ValueError(f'{label}最多可填写 {limit} 个字符')
    if values['filing_date']:
        values['filing_date'] = date.fromisoformat(values['filing_date']).isoformat()
    notes = fields.get('notes', '').replace('\r\n', '\n').replace('\r', '\n')
    comment = fields.get('comment', '').replace('\r\n', '\n').replace('\r', '\n')
    importance = fields.get('importance', '')
    if importance not in IMPORTANCE:
        raise ValueError('重要等级请选择 1 到 5')
    entries = (*values.values(), notes, importance, comment)
    if fields.get('research_id'):
        record_id = int(fields['research_id'])
        result = db.execute('''UPDATE patent_research SET title=?,company=?,technology=?,publication=?,
                               tags=?,filing_date=?,notes=?,importance=?,comment=? WHERE id=?''', (*entries, record_id))
        if not result.rowcount:
            raise ValueError('调研记录不存在')
    else:
        record_id = db.execute('''INSERT INTO patent_research(title,company,technology,publication,tags,filing_date,notes,importance,comment)
                                  VALUES(?,?,?,?,?,?,?,?,?)''', entries).lastrowid
    db.executemany('INSERT INTO patent_research_files(id,research_id,name,content) VALUES(?,?,?,?)',
                   ((uuid.uuid4().hex, record_id, name, content) for name, content in files))
    return record_id


def find_file(db, file_id):
    file = db.execute('SELECT name,content FROM patent_research_files WHERE id=?', (file_id,)).fetchone()
    if not file:
        raise LookupError('调研附件不存在')
    return file


def import_pdfs(db, uploads):
    if not uploads or len(uploads) > 100:
        raise ValueError('每次请选择 1 至 100 份 PDF')
    results = []
    for name, content in uploads:
        if not name.lower().endswith('.pdf') or not content or b'%PDF-' not in content[:1024]:
            results.append((name, None, None, '已跳过：文件不是有效的 PDF'))
            continue
        fingerprint = sha256(content).hexdigest()
        existing = db.execute('''SELECT f.research_id,f.id FROM patent_research_pdf_text t
                                 JOIN patent_research_files f ON f.id=t.file_id WHERE t.sha256=?''',
                              (fingerprint,)).fetchone()
        if existing:
            results.append((name, find_record(db, existing['research_id']), existing['id'], '此 PDF 已导入'))
            continue
        text, front_page, status = extract_pdf(content)
        record_id = save_record(db, extract_metadata(name, front_page), ((name, content),))
        file_id = db.execute('SELECT id FROM patent_research_files WHERE research_id=?', (record_id,)).fetchone()[0]
        db.execute('INSERT INTO patent_research_pdf_text(file_id,sha256,body,status) VALUES(?,?,?,?)',
                   (file_id, fingerprint, text, status))
        results.append((name, find_record(db, record_id), file_id, status))
    return results


def import_results(results):
    items = []
    for name, record, file_id, status in results:
        if record:
            title = f'<a href="{BASE}?edit={record["id"]}">{escape(record["title"])}</a>'
            details = ''.join(f'<td>{escape(record[key]) or "—"}</td>' for key in ('publication', 'company', 'filing_date'))
            action = f'<a href="{BASE}/text?id={file_id}">查看正文</a>'
        else:
            title, details, action = '—', '<td>—</td><td>—</td><td>—</td>', '—'
        items.append(f'<tr><td>{escape(name)}</td><td>{title}</td>{details}<td>{escape(status)}</td><td>{action}</td></tr>')
    columns = ''.join(f'<th scope="col">{label}</th>' for label in
                      ('文件名', '专利标题', '公开号', '公司／申请人', '申请日', '提取结果', '操作'))
    return (f'<section><a href="{BASE}">返回调研清单</a><div class="scroll"><table class="research-table">'
            f'<thead><tr>{columns}</tr></thead><tbody>'+''.join(items)+'</tbody></table></div></section>')


def can_view_text(filename):
    return Path(filename).suffix.lower() in ('.pdf', '.txt', '.md')


def text_page(db, file_id):
    entry = db.execute('''SELECT f.name,f.research_id,t.body,t.status FROM patent_research_files f
                          LEFT JOIN patent_research_pdf_text t ON t.file_id=f.id WHERE f.id=?''',
                       (file_id,)).fetchone()
    if not entry or not can_view_text(entry['name']):
        raise LookupError('此资料没有可查看的正文')
    text, status = entry['body'], entry['status']
    if text is None:
        payload = find_file(db, file_id)['content']
        if entry['name'].lower().endswith('.pdf'):
            text, _, status = extract_pdf(payload)
        else:
            encoding = 'utf-16' if payload.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
            try:
                text = payload.decode(encoding)
            except UnicodeDecodeError:
                text = payload.decode('gb18030', errors='replace')
            status = '仅显示前 30 万字' if len(text) > MAX_TEXT else ''
            text = text[:MAX_TEXT]
    note = f'<p class="muted">{escape(status)}</p>' if status else ''
    body = f'<pre class="research-text">{escape(text)}</pre>' if text else '<p>这份资料没有可显示的文本。</p>'
    return (f'<section class="research-reading"><div class="research-heading"><h2>{escape(entry["name"])}</h2>'
            f'<a href="{BASE}/file?id={escape(file_id)}">下载原件</a>'
            f'<a href="{BASE}?edit={entry["research_id"]}">返回记录</a></div>{note}{body}</section>')


def delete_record(db, record_id):
    if not db.execute('DELETE FROM patent_research WHERE id=?', (record_id,)).rowcount:
        raise ValueError('调研记录不存在或已删除')


def delete_page(record):
    return (f'<section><h2>删除「{escape(record["title"])}」？</h2>'
            '<p>这条调研记录及其附件将一并删除。</p>'
            f'<form action="{BASE}/delete" method="post"><input type="hidden" name="research_id" value="{record["id"]}">'
            f'<button class="button-danger">确认删除</button><a href="{BASE}?edit={record["id"]}">取消</a></form></section>')


def tag_names(text):
    return {part.strip() for part in split(r'[、,，;；\n]+', text) if part.strip()}


def selected_records(db, selected):
    try:
        ids = tuple(dict.fromkeys(int(value) for value in selected))
    except ValueError:
        raise ValueError('调研记录编号无效') from None
    if not ids:
        raise ValueError('请先勾选调研记录')
    placeholders = ','.join('?' for _ in ids)
    records = db.execute(f'SELECT * FROM patent_research WHERE id IN ({placeholders}) ORDER BY id', ids).fetchall()
    if len(records) != len(ids):
        raise ValueError('有调研记录已不存在，请刷新后重试')
    return records


def move_records(db, records, folder):
    folder = folder.strip()
    if not folder or len(folder) > 80:
        raise ValueError('请填写调研文件夹名称（最多 80 字）')
    db.executemany('UPDATE patent_research SET folder=? WHERE id=?', ((folder, row['id']) for row in records))
    return folder


def archive_records(db, records, destination):
    def csv_text(value):
        return "'"+value if value.lstrip().startswith(('=', '+', '-', '@')) else value

    index = StringIO()
    writer = csv.writer(index)
    writer.writerow(('专利标题', '公开号', '公司／申请人', '技术类别', '申请日', '标签', '重要等级',
                     '调研文件夹', '关注点／研读笔记', '评注', '原始文件名', 'ZIP 内位置'))
    with ZipFile(destination, 'w', ZIP_DEFLATED) as archive:
        for row in records:
            original_names, positions = [], []
            files = db.execute('SELECT name,content FROM patent_research_files WHERE research_id=? ORDER BY rowid', (row['id'],))
            for index_no, file in enumerate(files, 1):
                name = sub(r'[<>:"/\\|?*\x00-\x1f]', '_', file['name']).strip(' .') or '资料'
                location = f'资料/{row["id"]}/{index_no}-{name}'
                archive.writestr(location, file['content'])
                original_names.append(file['name'])
                positions.append(location)
            fields = [row[key] for key in ('title', 'publication', 'company', 'technology', 'filing_date',
                                           'tags', 'importance', 'folder', 'notes', 'comment')]
            writer.writerow(map(csv_text, (*fields, '\n'.join(original_names), '\n'.join(positions))))
        archive.writestr('调研索引.csv', index.getvalue().encode('utf-8-sig'))


def record_editor(db, record=None):
    current = record or {name: '' for name, _, _ in FIELDS}
    controls = []
    for name, label, limit in FIELDS:
        kind = 'date' if name == 'filing_date' else 'text'
        hint = ' placeholder="留空时使用第一份附件的文件名"' if name == 'title' and record is None else ''
        if name == 'tags':
            hint = ' placeholder="多个标签可用顿号分隔"'
        choices = ''
        if name in ('company', 'technology'):
            available = sorted(row[0] for row in db.execute(f"SELECT DISTINCT {name} FROM patent_research WHERE {name}<>''"))
            choices = f'<datalist id="research-{name}">'+''.join(f'<option value="{escape(value)}"></option>' for value in available)+'</datalist>'
            hint += f' list="research-{name}"'
        controls.append(f'<label>{label}<input type="{kind}" name="{name}" value="{escape(current[name])}" '
                        f'maxlength="{limit}"{hint}>{choices}</label>')
    metadata = ''.join(controls[1:])
    importance = record['importance'] if record else ''
    options = ''.join(f'<option value="{value}"{" selected" if value == importance else ""}>{value or "未评级"}</option>'
                      for value in IMPORTANCE)
    metadata += f'<label>重要等级（5 最高）<select name="importance">{options}</select></label>'
    editor = (f'<section class="project-editor research-editor"><form class="personal-entry-form" action="{BASE}/save" '
              'method="post" enctype="multipart/form-data">'+controls[0]+f'<div class="personal-form-fields">{metadata}</div>'
              f'<label>关注点／研读笔记<textarea name="notes" rows="7">\n{escape(record["notes"] if record else "")}</textarea></label>'
              f'<label>评注（Comment）<textarea name="comment" rows="4">\n{escape(record["comment"] if record else "")}</textarea></label>'
              '<label>上传资料（可多选）<input type="file" name="file" multiple></label>'
              + (f'<input type="hidden" name="research_id" value="{record["id"]}">' if record else '')
              + f'<div class="personal-form-actions"><button>保存调研记录</button><a href="{BASE}">返回调研清单</a></div>'
              '</form></section>')
    if not record:
        return editor
    files = db.execute('SELECT id,name FROM patent_research_files WHERE research_id=? ORDER BY rowid', (record['id'],))
    links = []
    for file in files:
        action = f' <a href="{BASE}/text?id={file["id"]}">查看正文</a>' if can_view_text(file['name']) else ''
        links.append(f'<li><a href="{BASE}/file?id={file["id"]}">{escape(file["name"])}</a>{action}</li>')
    return (editor+f'<section class="research-editor"><h2>已上传资料</h2>'
            +('<ul class="research-files">'+''.join(links)+'</ul>' if links else '<p class="muted">尚未上传资料</p>')
            +f'<a class="overdue" href="{BASE}/delete?id={record["id"]}">删除调研记录</a></section>')


def research_page(db, filters):
    records = db.execute('''SELECT r.*,
                            (SELECT group_concat(f.name, char(10)) FROM patent_research_files f WHERE f.research_id=r.id) AS filenames,
                            (SELECT f.id FROM patent_research_files f WHERE f.research_id=r.id
                             AND lower(f.name) GLOB '*.pdf' ORDER BY f.rowid LIMIT 1) AS pdf_id
                            FROM patent_research r ORDER BY id DESC''').fetchall()
    options = [('company', '公司／申请人', {r['company'] for r in records}),
               ('technology', '技术类别', {r['technology'] for r in records}),
               ('tag', '标签', {tag for row in records for tag in tag_names(row['tags'])}),
               ('importance', '重要等级', set(IMPORTANCE[1:])), ('folder', '调研文件夹', {r['folder'] for r in records})]
    controls = []
    for key, label, values in options:
        current = filters.get(key, '')
        choices = ['<option value="">全部</option>']
        for value in sorted((values | {current}) - {''}, key=str.casefold, reverse=key == 'importance'):
            selected = ' selected' if value == current else ''
            choices.append(f'<option value="{escape(value)}"{selected}>{escape(value)}</option>')
        controls.append(f'<label>{label}<select name="{key}">'+''.join(choices)+'</select></label>')
    rows = []
    keyword = filters.get('q', '').strip().casefold()
    for row in records:
        if any(filters.get(key) and filters[key] != row[key] for key in ('company', 'technology', 'importance', 'folder')):
            continue
        if filters.get('tag') and filters['tag'] not in tag_names(row['tags']):
            continue
        if keyword and not any(keyword in (row[key] or '').casefold() for key in
                               ('title', 'company', 'technology', 'publication', 'tags', 'notes', 'comment', 'filenames')):
            continue
        text_link = f'<a href="{BASE}/text?id={row["pdf_id"]}">查看正文</a>' if row['pdf_id'] else '—'
        rows.append(f'<tr><td><input type="checkbox" name="research_ids" value="{row["id"]}" aria-label="选择 {escape(row["title"])}"></td>'
                    f'<th scope="row"><a href="{BASE}?edit={row["id"]}">{escape(row["title"])}</a></th>'
                    +''.join(f'<td>{escape(row[key])}</td>' for key in
                             ('publication', 'company', 'technology', 'filing_date', 'tags', 'importance', 'folder'))
                    +f'<td class="research-filenames">{escape(row["filenames"] or "")}</td><td>{text_link}</td></tr>')
    summary = f'<h2>调研清单 <span class="result-count">{len(rows)} 条</span></h2>'
    if rows:
        headings = ''.join(f'<th scope="col">{label}</th>' for label in
                           ('选择', '专利标题', '公开号', '公司／申请人', '技术类别', '申请日', '标签', '重要等级', '调研文件夹', '原始文件名', '正文'))
        destinations = ''.join(f'<option value="{escape(folder)}"></option>' for folder in
                               sorted({row['folder'] for row in records} - {''}, key=str.casefold))
        table = (f'<form method="post" action="{BASE}/export" class="research-selection">'
                 '<div class="research-selection-actions"><button>导出所选资料 ZIP</button>'
                 '<label>目标调研文件夹<input name="destination" list="research-folders" maxlength="80" placeholder="选择已有或输入新名称"></label>'
                 f'<datalist id="research-folders">{destinations}</datalist>'
                 f'<button class="button-secondary" formaction="{BASE}/move">转移所选</button></div>'
                 f'<div class="scroll"><table class="research-table"><thead><tr>{headings}</tr></thead><tbody>'
                 +''.join(rows)+'</tbody></table></div></form>')
    else:
        table = '<p class="muted">没有符合条件的记录。</p>' if records else '<p class="muted">还没有调研记录。</p>'
    upload = (f'<section class="research-inbox"><h2>批量导入 PDF</h2>'
              f'<form action="{BASE}/import" method="post" enctype="multipart/form-data">'
              '<label>选择 PDF 文件（可多选）<input type="file" name="file" accept=".pdf,application/pdf" required multiple></label>'
              '<button>导入并识别</button></form></section>')
    return (upload+f'<section><div class="research-heading">{summary}<a class="button button-secondary" href="{BASE}?new=1">手动添加</a></div>'
            f'<form class="research-filters" action="{BASE}" method="get">'
            f'<label>关键词<input type="search" name="q" value="{escape(filters.get("q", ""))}"></label>'
            +''.join(controls)+f'<button>筛选</button><a href="{BASE}">清除</a></form>'+table+'</section>')
