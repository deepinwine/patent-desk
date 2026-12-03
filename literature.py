"""Patent reference library shared by case and library entry points."""
import csv
import datetime as dt
import io
import hashlib
import json
import re
import secrets
import time
import unicodedata
from html import escape as esc
from urllib.parse import urlencode, urlsplit

from xlsx_import import read_cases

STATUSES = ('待读', '阅读中', '已读')
LABELS = {'publication': '公开号', 'name': '专利名称', 'url': '链接', 'tags': '标签'}
ALIASES = {'公开（公告）号': 'publication', '公开(公告)号': 'publication', '公开公告号': 'publication',
           'publication number': 'publication', 'publication': 'publication', '标题': 'name',
           'title': 'name', '名称': 'name', '专利标题': 'name', 'url': 'url', '原文链接': 'url'}


def init(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS literature(
        id INTEGER PRIMARY KEY, publication TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
        url TEXT NOT NULL DEFAULT '', created TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS literature_cases(
        document_id INTEGER REFERENCES literature(id) ON DELETE CASCADE,
        case_id INTEGER REFERENCES cases(id) ON DELETE CASCADE, PRIMARY KEY(document_id,case_id));
    CREATE TABLE IF NOT EXISTS literature_topics(
        document_id INTEGER REFERENCES literature(id) ON DELETE CASCADE,
        topic TEXT NOT NULL, PRIMARY KEY(document_id,topic));
    CREATE TABLE IF NOT EXISTS literature_tags(
        document_id INTEGER REFERENCES literature(id) ON DELETE CASCADE,
        tag TEXT NOT NULL, PRIMARY KEY(document_id,tag));
    CREATE INDEX IF NOT EXISTS literature_by_case ON literature_cases(case_id, document_id);
    CREATE INDEX IF NOT EXISTS literature_by_topic ON literature_topics(topic, document_id);
    CREATE INDEX IF NOT EXISTS literature_by_tag ON literature_tags(tag, document_id);
    CREATE TABLE IF NOT EXISTS literature_reading(
        document_id INTEGER REFERENCES literature(id) ON DELETE CASCADE,
        user_key TEXT NOT NULL, status TEXT NOT NULL, read_date TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '', PRIMARY KEY(document_id,user_key));
    CREATE TABLE IF NOT EXISTS literature_pdf_files(
        id TEXT PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES literature(id) ON DELETE CASCADE,
        name TEXT NOT NULL, digest TEXT NOT NULL, content BLOB NOT NULL, created TEXT NOT NULL,
        UNIQUE(document_id,digest));
    CREATE INDEX IF NOT EXISTS literature_pdf_by_document ON literature_pdf_files(document_id);
    CREATE TABLE IF NOT EXISTS literature_imports(
        token TEXT PRIMARY KEY, user_key TEXT NOT NULL, payload TEXT NOT NULL, expires INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS literature_pdf_pending(
        token TEXT NOT NULL REFERENCES literature_imports(token) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL, name TEXT NOT NULL, content BLOB NOT NULL,
        PRIMARY KEY(token,ordinal));
    ''')


def user_key(handler):
    account = getattr(handler, 'account', None)
    return account['storage_key'] if account else 'local'


def publication(value):
    value = re.sub(r'[\s./\-]', '', unicodedata.normalize('NFKC', value)).upper()
    if not re.fullmatch(r'[A-Z]{2}[A-Z0-9]{4,30}', value):
        raise ValueError('公开号需包含国家代码，例如 CN123456789A')
    return value


def tags(value):
    return list(dict.fromkeys(t.strip() for t in re.split(r'[,，;；、\n]', value) if t.strip()))


def checked_url(value):
    value = value.strip()
    if value and (urlsplit(value).scheme not in ('http', 'https') or not urlsplit(value).netloc):
        raise ValueError('链接必须是完整的 http 或 https 地址')
    return value


def case_context(db, fields):
    cid = fields.get('case_id', '')
    if not cid:
        return ''
    row = db.execute("SELECT id FROM cases WHERE id=? AND deleted_at=''", (cid,)).fetchone()
    if not row:
        raise ValueError('关联案件不存在或已删除')
    return str(row['id'])


def location(cid=''):
    return '/literature' + ('?' + urlencode({'case_id': cid}) if cid else '')


def hidden(cid):
    return f'<input type="hidden" name="case_id" value="{esc(str(cid))}">'


def context_controls(db, cid='', topic=''):
    options = '<option value="">不关联案件</option>'
    for c in db.execute("SELECT id,number,name FROM cases WHERE deleted_at='' ORDER BY number,id"):
        selected = ' selected' if str(c['id']) == str(cid) else ''
        options += f'<option value="{c["id"]}"{selected}>{esc(c["number"] or "待补录")} · {esc(c["name"])}</option>'
    return (f'<label>关联案件（选填）<select name="case_id">{options}</select></label>'
            f'<label>检索专题（选填）<input name="topic" value="{esc(topic)}" list="literature-topics"></label>')


def attach(db, doc, cid, topic, tag_text=''):
    if cid:
        db.execute('INSERT OR IGNORE INTO literature_cases VALUES(?,?)', (doc, cid))
    if topic.strip():
        db.execute('INSERT OR IGNORE INTO literature_topics VALUES(?,?)', (doc, topic.strip()))
    db.executemany('INSERT OR IGNORE INTO literature_tags VALUES(?,?)', [(doc, t) for t in tags(tag_text)])


def reading(db, doc, key, fields):
    status = fields.get('status', '待读')
    if status not in STATUSES:
        raise ValueError('请选择有效阅读状态')
    day = fields.get('read_date', '')
    if day:
        day = dt.date.fromisoformat(day).isoformat()
    if status == '已读' and not day:
        day = dt.date.today().isoformat()
    db.execute('''INSERT INTO literature_reading VALUES(?,?,?,?,?)
        ON CONFLICT(document_id,user_key) DO UPDATE SET status=excluded.status,
        read_date=excluded.read_date,notes=excluded.notes''',
               (doc, key, status, day, fields.get('notes', '')))


def parse_file(name, content):
    if len(content) > 10 * 1024 * 1024:
        raise ValueError('导入文件不得超过 10 MB')
    if name.lower().endswith('.xlsx'):
        aliases = {key: tuple(a for a, k in ALIASES.items() if k == key) + (key,) for key in LABELS}
        columns, _, entries = read_cases(content, LABELS, aliases)
        if not {'publication', 'name'} <= columns:
            raise ValueError('表格必须包含「公开号」和「专利名称」列')
        rows = [values for _, values, _ in entries]
    elif name.lower().endswith('.csv'):
        try:
            text = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            try:
                text = content.decode('gb18030')
            except UnicodeDecodeError:
                raise ValueError('无法识别 CSV 编码，请另存为 UTF-8 CSV') from None
        reader = csv.DictReader(io.StringIO(text))
        headers = {**{v: k for k, v in LABELS.items()}, **{k: k for k in LABELS}, **ALIASES}
        mapped = [headers.get((s or '').strip().lower()) for s in reader.fieldnames or []]
        if 'publication' not in mapped or 'name' not in mapped:
            raise ValueError('表格必须包含「公开号」和「专利名称」列')
        if len([k for k in mapped if k]) != len(set(k for k in mapped if k)):
            raise ValueError('表格有重复栏目')
        rows = []
        for row in reader:
            rows.append({k: (row.get(h) or '').strip() for h, k in zip(reader.fieldnames, mapped) if k})
            if len(rows) > 5000:
                raise ValueError('一次最多导入 5000 条')
    else:
        raise ValueError('请选择 CSV 或 XLSX 文件')
    if not rows:
        raise ValueError('表格没有可导入的文献')
    result = []
    for index, row in enumerate(rows, 2):
        try:
            row['publication'] = publication(row.get('publication', ''))
            if not row.get('name', '').strip():
                raise ValueError('请填写专利名称')
            row['url'] = checked_url(row.get('url', ''))
        except ValueError as error:
            raise ValueError(f'第 {index} 行：{error}') from None
        result.append(row)
    return result


def preview(db, rows, token, cid, topic):
    seen = {r[0] for r in db.execute('SELECT publication FROM literature')}
    items = []
    for row in rows:
        action = '已有文献，补充关联和标签' if row['publication'] in seen else '新增文献'
        seen.add(row['publication'])
        items.append(f'<tr><td>{esc(row["publication"])}</td><td>{esc(row["name"])}</td><td>{action}</td></tr>')
    return (f'<section><h2>导入预览 · {len(rows)} 条</h2><p>专题：{esc(topic) or "无"}；'
            '重复公开号保留原文献信息和阅读记录，仅增加关联及标签。</p>'
            '<div class="scroll"><table><tr><th>公开号</th><th>专利名称</th><th>处理方式</th></tr>'
            + ''.join(items) + '</table></div><form method="post" action="/literature/import/commit">'
            f'<input type="hidden" name="token" value="{token}"><button>确认导入</button></form>'
            f'<a href="{location(cid)}">取消并返回</a></section>')


def page(db, q, key):
    cid = case_context(db, q)
    title = '全部文献'
    if cid:
        c = db.execute('SELECT number,name FROM cases WHERE id=?', (cid,)).fetchone()
        title = f'{c["number"] or "待补录"} · 关联文献'
    body = f'<p><a href="/literature">全部文献</a>'
    if cid:
        body += f' · <a href="/case?id={cid}">返回案件</a>'
    body += f'</p><section><h2>{esc(title)}</h2>'
    body += ('<p>文献、专题和标签共用；阅读状态与笔记仅本人可见。按完整公开号去重，同一文献可关联多个案件和专题。</p>'
             '<form method="get" action="/literature">' + context_controls(db, cid, q.get('topic', ''))
             + f'<label>搜索<input name="q" value="{esc(q.get("q", ""))}" placeholder="公开号 / 标题"></label>'
             + f'<label>标签<input name="tag" value="{esc(q.get("tag", ""))}" list="literature-tags"></label>'
             + '<label>阅读状态<select name="status"><option value="">全部</option>'
             + ''.join(f'<option{" selected" if q.get("status") == s else ""}>{s}</option>' for s in STATUSES)
             + '</select></label><button>筛选</button></form></section>')
    body += '<details><summary>批量导入 CSV / Excel</summary><section>'
    body += ('<p><a href="/literature/template">下载 CSV 模板</a></p><p>表头：公开号、专利名称、链接、标签。前两项必填；标签用逗号或分号分隔。支持 UTF-8 / GB18030 CSV、XLSX 首个工作表，每次最多 5000 条。先预览，再确认入库。</p>'
             '<form method="post" action="/literature/import/preview" enctype="multipart/form-data">'
             + context_controls(db, cid, q.get('topic', ''))
             + '<label>统一添加标签<input name="tags"></label><label>文件<input type="file" name="file" accept=".csv,.xlsx" required></label><button>上传并预览</button></form></section></details>')
    body += ('<details><summary>批量导入 PDF 文献</summary><section>'
             '<p>可多选 PDF，每批最多 20 份、合计 45 MB，单份最多 20 MB。优先从文件名识别公开号，'
             '其次尝试前两页文字；扫描件不做 OCR。确认前可修改公开号和标题，标题默认使用文件名。</p>'
             '<form method="post" action="/literature/pdf/preview" enctype="multipart/form-data">'
             + context_controls(db, cid, q.get('topic', ''))
             + '<label>统一添加标签<input name="tags"></label><label>PDF 文件<input type="file" name="file" accept=".pdf,application/pdf" multiple required></label>'
             '<button>上传并预览 PDF</button></form></section></details>')
    doc = None
    if q.get('edit'):
        doc = db.execute('SELECT * FROM literature WHERE id=?', (q['edit'],)).fetchone()
        if not doc:
            raise ValueError('文献不存在')
    body += f'<details{" open" if doc else ""}><summary>{"编辑文献" if doc else "添加单篇文献"}</summary><section><form method="post" action="/literature/save">'
    if doc:
        body += f'<input type="hidden" name="document_id" value="{doc["id"]}">'
    for field, label in [('publication', '公开号'), ('name', '专利名称'), ('url', '原文链接（选填）')]:
        body += f'<label>{label}<input name="{field}" value="{esc(doc[field] if doc else "")}"{" required" if field != "url" else ""}></label>'
    body += context_controls(db, cid) + '<label>添加标签<input name="tags"></label><button>保存文献</button></form></section></details>'
    where, values = [], [key]
    if cid:
        where.append('EXISTS(SELECT 1 FROM literature_cases c WHERE c.document_id=d.id AND c.case_id=?)')
        values.append(cid)
    for field, table, column in [('tag', 'literature_tags', 'tag'), ('topic', 'literature_topics', 'topic')]:
        if q.get(field):
            where.append(f'EXISTS(SELECT 1 FROM {table} t WHERE t.document_id=d.id AND t.{column}=?)')
            values.append(q[field])
    if q.get('q'):
        where.append('(instr(d.publication,?)>0 OR instr(d.name,?)>0)')
        values.extend([q['q'].upper(), q['q']])
    if q.get('status'):
        where.append("coalesce(r.status,'待读')=?")
        values.append(q['status'])
    sql = ' FROM literature d LEFT JOIN literature_reading r ON r.document_id=d.id AND r.user_key=?'
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    total = db.execute('SELECT count(*)' + sql, values).fetchone()[0]
    current = max(1, int(q.get('page', '1')))
    rows = db.execute('SELECT d.*,r.status,r.notes,r.read_date' + sql + ' ORDER BY d.id DESC LIMIT 50 OFFSET ?', (*values, (current-1)*50)).fetchall()
    body += f'<section><h2>文献列表 · {total} 篇</h2><form id="literature-batch" method="post" action="/literature/batch">' + context_controls(db, cid)
    body += '<label>批量添加标签<input name="tags"></label><button>为所选文献添加关联 / 标签</button></form>'
    for row in rows:
        docid = row['id']
        body += f'<article class="literature-card"><h3><input type="checkbox" name="document_ids" value="{docid}" form="literature-batch" aria-label="选择 {esc(row["publication"])}"> {esc(row["name"])}</h3>'
        body += f'<p>{esc(row["publication"])} · <a href="{esc(location(cid) + ("&" if cid else "?") + urlencode({"edit": docid}))}">编辑文献</a>'
        if row['url']:
            body += f' · <a href="{esc(row["url"])}" target="_blank" rel="noopener noreferrer">打开原文</a>'
        body += '</p><div class="literature-pdfs">'
        for pdf in db.execute('SELECT id,name FROM literature_pdf_files WHERE document_id=? ORDER BY created,id', (docid,)):
            body += (f'<p>PDF：{esc(pdf["name"])} · <a href="/literature/pdf?id={pdf["id"]}&amp;view=1" target="_blank" rel="noopener">阅读 PDF</a>'
                     f' · <a href="/literature/pdf?id={pdf["id"]}">下载</a></p>')
        body += ('<details><summary>给此文献上传 PDF</summary><form method="post" action="/literature/pdf/preview" enctype="multipart/form-data">'
                 + hidden(cid) + f'<input type="hidden" name="document_id" value="{docid}">'
                 '<label>PDF 文件<input type="file" name="file" accept=".pdf,application/pdf" multiple required></label>'
                 '<button>上传并预览</button></form></details></div>')
        for kind, label, query in [
            ('tag', '标签', 'SELECT tag,tag FROM literature_tags WHERE document_id=? ORDER BY tag'),
            ('topic', '专题', 'SELECT topic,topic FROM literature_topics WHERE document_id=? ORDER BY topic'),
            ('case', '关联案件', "SELECT c.id,c.number FROM cases c JOIN literature_cases l ON l.case_id=c.id WHERE l.document_id=? AND c.deleted_at='' ORDER BY c.number")]:
            body += f'<div class="literature-associations"><span>{label}：</span>'
            for value, caption in db.execute(query, (docid,)):
                href = '/literature?' + urlencode({'case_id' if kind == 'case' else kind: value})
                body += (f'<span class="literature-chip"><a href="{esc(href)}">{esc(str(caption or "待补录"))}</a>'
                         f'<form method="post" action="/literature/unlink">{hidden(cid)}'
                         f'<input type="hidden" name="document_id" value="{docid}">'
                         f'<input type="hidden" name="kind" value="{kind}">'
                         f'<input type="hidden" name="value" value="{esc(str(value))}">'
                         f'<button aria-label="移除{label} {esc(str(caption))}" title="仅移除此关联">×</button></form></span>')
            body += '</div>'
        body += f'<details><summary>我的阅读记录 · {esc(row["status"] or "待读")}</summary><form method="post" action="/literature/reading">{hidden(cid)}<input type="hidden" name="document_id" value="{docid}"><label>状态<select name="status">'
        body += ''.join(f'<option{" selected" if row["status"] == s else ""}>{s}</option>' for s in STATUSES)
        body += f'</select></label><label>阅读日期<input type="date" name="read_date" value="{esc(row["read_date"] or "")}"></label><label>阅读笔记<textarea name="notes" rows="3">{esc(row["notes"] or "")}</textarea></label><button>保存阅读记录</button></form></details></article>'
    if not rows:
        body += '<p>暂无文献，可添加单篇或批量导入。</p>'
    for p, label in [(current-1, '上一页'), (current+1, '下一页')]:
        if p > 0 and (p < current or current*50 < total):
            body += f'<a href="/literature?{esc(urlencode({**q, "page": p}))}">{label}</a> '
    body += '</section>'
    for table, column in [('literature_topics', 'topic'), ('literature_tags', 'tag')]:
        body += f'<datalist id="literature-{ "topics" if column == "topic" else "tags"}">' + ''.join(f'<option value="{esc(r[0])}"></option>' for r in db.execute(f'SELECT DISTINCT {column} FROM {table} ORDER BY {column}')) + '</datalist>'
    return body


def post(handler, path, f, files, db):
    key = user_key(handler)
    cid = case_context(db, f)
    if path in ('/literature/pdf/preview', '/literature/pdf/commit'):
        pdf_post(handler, path, f, files, db, key, cid)
        return
    if path == '/literature/import/preview':
        uploads = files.get('file', [])
        if not uploads:
            raise ValueError('请选择导入文件')
        rows = parse_file(*uploads[0])
        payload = {'rows': rows, 'case_id': cid, 'topic': f.get('topic', '').strip(), 'tags': f.get('tags', '')}
        token = secrets.token_urlsafe(24)
        db.execute('DELETE FROM literature_imports WHERE expires<?', (int(time.time()),))
        db.execute('INSERT INTO literature_imports VALUES(?,?,?,?)', (token, key, json.dumps(payload), int(time.time())+3600))
        handler.send(handler.render_page('文献导入预览', preview(db, rows, token, cid, payload['topic']), active_nav='literature'))
        return
    if path == '/literature/import/commit':
        saved = db.execute('SELECT payload FROM literature_imports WHERE token=? AND user_key=? AND expires>?', (f.get('token', ''), key, int(time.time()))).fetchone()
        if not saved:
            raise ValueError('导入预览已过期或已提交，请重新上传')
        payload = json.loads(saved[0])
        if payload.get('type') == 'pdf':
            raise ValueError('请使用 PDF 导入确认表单')
        cid = case_context(db, payload)
        for row in payload['rows']:
            db.execute('INSERT OR IGNORE INTO literature(publication,name,url,created) VALUES(?,?,?,?)', (row['publication'], row['name'], row['url'], dt.date.today().isoformat()))
            doc = db.execute('SELECT id FROM literature WHERE publication=?', (row['publication'],)).fetchone()[0]
            attach(db, doc, cid, payload['topic'], payload['tags'] + ',' + row.get('tags', ''))
        db.execute('DELETE FROM literature_imports WHERE token=?', (f['token'],))
    elif path == '/literature/save':
        pub, name, url = publication(f.get('publication', '')), f.get('name', '').strip(), checked_url(f.get('url', ''))
        if not name:
            raise ValueError('请填写专利名称')
        doc = f.get('document_id')
        if doc:
            exists = db.execute('SELECT id FROM literature WHERE id=?', (doc,)).fetchone()
            if not exists:
                raise ValueError('文献不存在')
            conflict = db.execute('SELECT id FROM literature WHERE publication=? AND id!=?', (pub, doc)).fetchone()
            if conflict:
                raise ValueError('该公开号已有文献，请编辑已有文献')
            db.execute('UPDATE literature SET publication=?,name=?,url=? WHERE id=?', (pub, name, url, doc))
        else:
            db.execute('INSERT OR IGNORE INTO literature(publication,name,url,created) VALUES(?,?,?,?)', (pub, name, url, dt.date.today().isoformat()))
            doc = db.execute('SELECT id FROM literature WHERE publication=?', (pub,)).fetchone()[0]
        attach(db, doc, cid, f.get('topic', ''), f.get('tags', ''))
    elif path == '/literature/unlink':
        mapping = {'case': ('literature_cases', 'case_id'), 'topic': ('literature_topics', 'topic'),
                   'tag': ('literature_tags', 'tag')}
        if f.get('kind') not in mapping:
            raise ValueError('请选择有效关联')
        table, column = mapping[f['kind']]
        db.execute(f'DELETE FROM {table} WHERE document_id=? AND {column}=?', (f.get('document_id'), f.get('value')))
    elif path in ('/literature/reading', '/literature/batch'):
        ids = f.get('document_ids', []) if path.endswith('/batch') else [f.get('document_id')]
        if isinstance(ids, str):
            ids = [ids]
        if not ids:
            raise ValueError('请先选择文献')
        for doc in ids:
            if not db.execute('SELECT id FROM literature WHERE id=?', (doc,)).fetchone():
                raise ValueError('文献不存在')
            if path.endswith('/reading'):
                reading(db, doc, key, f)
            else:
                attach(db, doc, cid, f.get('topic', ''), f.get('tags', ''))
    else:
        raise ValueError('不支持的文献操作')
    handler.redirect(location(cid))


def pdf_post(handler, path, f, files, db, key, cid):
    from literature_pdf import inspect_pdf, MAX_FILES, MAX_BATCH_BYTES
    if path.endswith('/preview'):
        uploads = files.get('file', [])
        if not uploads or len(uploads) > MAX_FILES:
            raise ValueError('每次请选择 1 至 20 份 PDF')
        if sum(len(content) for _, content in uploads) > MAX_BATCH_BYTES:
            raise ValueError('每批 PDF 合计不得超过 45 MB')
        existing = None
        if f.get('document_id'):
            existing = db.execute('SELECT id,publication,name FROM literature WHERE id=?', (f['document_id'],)).fetchone()
            if not existing:
                raise ValueError('文献不存在')
        rows = []
        for name, content in uploads:
            try:
                info = inspect_pdf(name, content)
            except ValueError as error:
                raise ValueError(f'{name}：{error}') from None
            rows.append({'publication': existing['publication'] if existing else info['publication'],
                         'name': existing['name'] if existing else info['name'], 'pages': info['pages']})
        token = secrets.token_urlsafe(24)
        payload = {'type': 'pdf', 'rows': rows, 'case_id': cid, 'topic': f.get('topic', '').strip(),
                   'tags': f.get('tags', ''), 'document_id': existing['id'] if existing else None}
        db.execute('DELETE FROM literature_imports WHERE expires<?', (int(time.time()),))
        db.execute('INSERT INTO literature_imports VALUES(?,?,?,?)', (token, key, json.dumps(payload), int(time.time())+3600))
        db.executemany('INSERT INTO literature_pdf_pending VALUES(?,?,?,?)',
                       [(token, index, name, content) for index, (name, content) in enumerate(uploads)])
        body = ('<section><h2>PDF 导入预览</h2><p>请核对公开号和标题，无法识别的公开号需手动填写。'
                '同一公开号合并到已有文献，保留阅读记录；相同文件不重复保存，不同版本分别保留。</p>'
                '<form method="post" action="/literature/pdf/commit">'
                f'<input type="hidden" name="token" value="{token}">')
        if cid:
            case = db.execute('SELECT number FROM cases WHERE id=?', (cid,)).fetchone()
            body += f'<p>关联案件：{esc(case[0] or "待补录")}</p>'
        body += f'<p>专题：{esc(payload["topic"]) or "无"}；标签：{esc(payload["tags"]) or "无"}</p>'
        for index, row in enumerate(rows):
            body += (f'<fieldset><legend>{esc(uploads[index][0])} · {row["pages"]} 页</legend>'
                     f'<label>公开号<input name="publication_{index}" value="{esc(row["publication"])}" required></label>'
                     f'<label>专利名称<input name="name_{index}" value="{esc(row["name"])}" required></label></fieldset>')
        body += f'<button>确认导入 PDF</button></form><a href="{location(cid)}">取消并返回</a></section>'
        handler.send(handler.render_page('PDF 导入预览', body, active_nav='literature'))
        return
    saved = db.execute('SELECT payload FROM literature_imports WHERE token=? AND user_key=? AND expires>?',
                       (f.get('token', ''), key, int(time.time()))).fetchone()
    if not saved:
        raise ValueError('导入预览已过期或已提交，请重新上传')
    payload = json.loads(saved[0])
    if payload.get('type') != 'pdf':
        raise ValueError('请使用表格导入确认表单')
    cid = case_context(db, payload)
    existing = None
    if payload['document_id']:
        existing = db.execute('SELECT id,publication FROM literature WHERE id=?', (payload['document_id'],)).fetchone()
        if not existing:
            raise ValueError('文献不存在，请重新上传')
    # Validate every row before any writes, so a correction can retry the same preview.
    rows = []
    for index in range(len(payload['rows'])):
        pub = publication(f.get(f'publication_{index}', ''))
        name = f.get(f'name_{index}', '').strip()
        if not name:
            raise ValueError(f'第 {index+1} 份 PDF 请填写专利名称')
        if existing and pub != existing['publication']:
            raise ValueError('为已有文献上传时，公开号必须与该文献一致')
        pending = db.execute('SELECT name,content FROM literature_pdf_pending WHERE token=? AND ordinal=?',
                             (f['token'], index)).fetchone()
        if not pending:
            raise ValueError('暂存 PDF 不存在，请重新上传')
        rows.append((pub, name, pending))
    for pub, name, pending in rows:
        db.execute('INSERT OR IGNORE INTO literature(publication,name,url,created) VALUES(?,?,?,?)',
                   (pub, name, '', dt.date.today().isoformat()))
        doc = db.execute('SELECT id FROM literature WHERE publication=?', (pub,)).fetchone()[0]
        content = pending['content']
        db.execute('INSERT OR IGNORE INTO literature_pdf_files VALUES(?,?,?,?,?,?)',
                   (secrets.token_hex(16), doc, pending['name'], hashlib.sha256(content).hexdigest(), content,
                    dt.datetime.now(dt.timezone.utc).isoformat()))
        attach(db, doc, cid, payload['topic'], payload['tags'])
    db.execute('DELETE FROM literature_imports WHERE token=?', (f['token'],))
    handler.redirect(location(cid))
