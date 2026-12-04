"""Personal project data, activity timeline and report snapshots."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from html import escape
import io
import json
import zipfile

from weekly_excel import weekly_workbook
from xlsx_export import spreadsheet_text


URL = '/personal-projects'
STATUSES = ('待处理', '待开始', '进行中', '等待反馈', '待确认', '暂缓处理', '已完成', '已取消', '已归档')
TYPES = ('专利申请', '技术交底', '技术方案讨论', '专利检索', '专利分析', '权利要求撰写', '说明书撰写', '专利附图绘制',
         '审查意见答复', '复审', '无效分析', '专利稳定性分析', '竞争对手专利分析', '专利布局', '专利挖掘', '软件开发', '日常工作', '其他')
PRIORITIES = ('P0 紧急重要', 'P1 高优先级', 'P2 正常优先级', 'P3 低优先级', 'P4 暂缓处理')
FIELDS = {
    'number': "TEXT NOT NULL DEFAULT ''", 'patent_number': "TEXT NOT NULL DEFAULT ''",
    'project_type': "TEXT NOT NULL DEFAULT ''", 'priority': "TEXT NOT NULL DEFAULT ''",
    'position': 'INTEGER NOT NULL DEFAULT 0', 'created': "TEXT NOT NULL DEFAULT ''", 'updated': "TEXT NOT NULL DEFAULT ''",
    'start': "TEXT NOT NULL DEFAULT ''", 'completed': "TEXT NOT NULL DEFAULT ''", 'focus': "TEXT NOT NULL DEFAULT ''",
    'next_step': "TEXT NOT NULL DEFAULT ''", 'tags': "TEXT NOT NULL DEFAULT ''",
    'starred': 'INTEGER NOT NULL DEFAULT 0', 'pinned': 'INTEGER NOT NULL DEFAULT 0',
    'today_focus': 'INTEGER NOT NULL DEFAULT 0', 'deleted': "TEXT NOT NULL DEFAULT ''",
}
SORTS = {'manual':'手动顺序', 'priority':'优先级', 'due':'计划完成时间', 'created':'创建时间',
         'updated':'最近修改', 'logged':'最近工作日志', 'title':'项目名称', 'combined':'优先级和截止时间'}
ORDER = {'manual':'position,id DESC', 'due':"due='',due,position", 'created':'created DESC,id DESC',
         'updated':'updated DESC,id DESC', 'logged':"last_log DESC,position", 'title':'title COLLATE NOCASE,position'}


def stamp():
    return datetime.now().isoformat(timespec='seconds', sep=' ')


def init(db):
    fields = {row['name'] for row in db.execute('PRAGMA table_info(personal_projects)')}
    for key, spec in FIELDS.items():
        if key not in fields:
            db.execute(f'ALTER TABLE personal_projects ADD COLUMN {key} {spec}')
    if 'position' not in fields:
        db.execute("UPDATE personal_projects SET position=-id,number='PRJ-'||printf('%04d',id)")
    statements = (
        """CREATE TABLE IF NOT EXISTS project_entries(
           id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES personal_projects(id), kind TEXT NOT NULL,
           body TEXT NOT NULL, occurred TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
           tags TEXT NOT NULL DEFAULT '', important INTEGER NOT NULL DEFAULT 0, include_report INTEGER NOT NULL DEFAULT 1,
           deleted TEXT NOT NULL DEFAULT '')""",
        """CREATE TABLE IF NOT EXISTS project_entry_versions(
           id INTEGER PRIMARY KEY, entry_id INTEGER NOT NULL REFERENCES project_entries(id), created TEXT NOT NULL, snapshot TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS project_tasks(
           id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES personal_projects(id), title TEXT NOT NULL,
           due TEXT NOT NULL DEFAULT '', done INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS project_entry_files(
           id INTEGER PRIMARY KEY, entry_id INTEGER NOT NULL REFERENCES project_entries(id), name TEXT NOT NULL, content BLOB NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS project_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS project_report_versions(
           id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
           created TEXT NOT NULL, parent INTEGER REFERENCES project_report_versions(id))""",
        "CREATE INDEX IF NOT EXISTS project_entries_by_date ON project_entries(occurred,project_id)",
        "CREATE INDEX IF NOT EXISTS project_entries_by_project ON project_entries(project_id,kind,deleted,occurred)",
    )
    for statement in statements:
        db.execute(statement)


def settings(db, kind):
    defaults = {'status':STATUSES, 'project_type':TYPES, 'priority':PRIORITIES}
    row = db.execute('SELECT value FROM project_settings WHERE key=?', (kind,)).fetchone()
    return tuple(json.loads(row['value'])) if row else defaults[kind]


def eligible(db, kind, current=''):
    values = settings(db, kind)
    return values if not current or current in values else values + (current,)


def update_options(db, fields):
    key = fields.get('kind')
    if key not in {'status', 'project_type', 'priority'}:
        raise ValueError('请先选择项目设置。')
    options = list(dict.fromkeys(item.strip()[:60] for item in fields.get('options', '').splitlines() if item.strip()))
    if key == 'status':
        options.extend(value for value in ('待处理','进行中','暂缓处理','已完成','已归档') if value not in options)
    if not options or len(options) > 60:
        raise ValueError('请填写 1 至 60 个选项，每行一项。')
    db.execute('INSERT INTO project_settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, json.dumps(options, ensure_ascii=False)))


def sort_projects(db, query):
    view, sort = query.get('view', ''), query.get('sort', 'manual')
    where = ["p.deleted<>''" if view == 'trash' else "p.deleted=''"]
    params = []
    if view == 'archive':
        where.append("p.status='已归档'")
    elif view not in {'all','trash'}:
        where.append("p.status<>'已归档'")
    flag = {'star':'starred', 'today':'today_focus'}.get(view)
    if flag:
        where.append('p.'+flag+'=1')
    for key in ('status','project_type','priority'):
        if query.get(key):
            where.append('p.'+key+'=?')
            params.append(query[key])
    if query.get('q'):
        search = query['q'].strip()
        where.append("""(instr(p.title,?) OR instr(p.number,?) OR instr(p.patent_number,?) OR instr(p.notes,?)
          OR instr(p.focus,?) OR instr(p.tags,?) OR EXISTS(SELECT 1 FROM project_entries e
          WHERE e.project_id=p.id AND e.deleted='' AND instr(e.body,?)))""")
        params.extend([search]*7)
    rows = db.execute("""SELECT p.*,
        (SELECT max(e.occurred) FROM project_entries e WHERE e.project_id=p.id AND e.kind='log' AND e.deleted='') last_log,
        (SELECT e.body FROM project_entries e WHERE e.project_id=p.id AND e.kind='log' AND e.deleted='' ORDER BY occurred DESC,id DESC LIMIT 1) last_body,
        (SELECT count(*) FROM project_entries e WHERE e.project_id=p.id AND e.kind='log' AND e.deleted='') log_count,
        (SELECT count(*) FROM project_tasks t WHERE t.project_id=p.id AND t.done=1) tasks_done,
        (SELECT count(*) FROM project_tasks t WHERE t.project_id=p.id) tasks_total
        FROM personal_projects p WHERE """+' AND '.join(where)+' ORDER BY pinned DESC,'+ORDER.get(sort, ORDER['manual']), params).fetchall()
    if sort in ('priority','combined'):
        rank = {name:i for i,name in enumerate(settings(db, 'priority'))}
        rows = sorted(rows,key=lambda row:(-row['pinned'],rank.get(row['priority'],999),row['due'] or '9999' if sort=='combined' else '',row['position']))
    return rows


def reorder(db, project_id, where, value):
    rows = [r[0] for r in db.execute("SELECT id FROM personal_projects WHERE deleted='' ORDER BY position,id DESC")]
    if project_id not in rows:
        raise ValueError('项目不存在。')
    current = rows.index(project_id)
    rows.remove(project_id)
    if where == 'before':
        target = int(value)
        if target not in rows:
            raise ValueError('目标项目不存在。')
        index = rows.index(target)
    else:
        index = {'up':current-1,'down':current+1,'top':0,'bottom':len(rows)}.get(where)
        if index is None:
            index = int(value)-1
    rows.insert(max(0,min(index,len(rows))),project_id)
    db.executemany('UPDATE personal_projects SET position=? WHERE id=?', enumerate_ids(rows))


def enumerate_ids(rows):
    return enumerate(rows,1)


def action(db, fields):
    pid = int(fields.get('project_id') or 0)
    operation = fields.get('operation')
    if operation == 'settings':
        update_options(db, fields)
        return None
    if operation == 'batch':
        ids = fields.get('project_ids') or []
        change, value = fields.get('field'), fields.get('value','')
        options = {'priority':lambda:eligible(db,'priority'), 'status':lambda:eligible(db,'status')}
        if not ids or change not in options or value not in options[change]():
            raise ValueError('请勾选项目并选择有效的批量设置。')
        for item in set(map(int, ids)):
            if change == 'status':
                action(db, {'project_id':item,'operation':'state','value':value})
            else:
                db.execute("UPDATE personal_projects SET priority=?,updated=? WHERE id=? AND deleted=''", (value,stamp(),item))
        return None
    row = db.execute('SELECT * FROM personal_projects WHERE id=?', (pid,)).fetchone()
    if not row or (row['deleted'] and operation != 'restore'):
        raise ValueError('项目不存在或已删除。')
    if operation == 'order':
        reorder(db, pid, fields.get('where'), fields.get('value'))
    elif operation == 'restore':
        db.execute("UPDATE personal_projects SET deleted='',updated=? WHERE id=?", (stamp(),pid))
    elif operation in {'starred','pinned','today_focus'}:
        db.execute(f'UPDATE personal_projects SET {operation}=?,updated=? WHERE id=?', (1-row[operation],stamp(),pid))
    elif operation == 'state':
        state = fields.get('value')
        if state not in eligible(db,'status'):
            raise ValueError('无效的项目状态。')
        completed = (row['completed'] or date.today().isoformat()) if state == '已完成' else row['completed'] if state == '已归档' else ''
        db.execute('UPDATE personal_projects SET status=?,completed=?,updated=? WHERE id=?', (state,completed,stamp(),pid))
    elif operation.startswith('task-'):
        if operation == 'task-create':
            title = fields.get('title','').strip()
            if not title:
                raise ValueError('请填写子任务名称。')
            due = fields.get('due','')
            if due:
                date.fromisoformat(due)
            db.execute('INSERT INTO project_tasks(project_id,title,due,created) VALUES(?,?,?,?)',(pid,title,due,stamp()))
        elif operation == 'task-toggle':
            db.execute('UPDATE project_tasks SET done=1-done WHERE id=? AND project_id=?',(fields.get('target'),pid))
        elif operation == 'task-delete':
            db.execute('DELETE FROM project_tasks WHERE id=? AND project_id=?',(fields.get('target'),pid))
        db.execute('UPDATE personal_projects SET updated=? WHERE id=?',(stamp(),pid))
    else:
        raise ValueError('未知项目操作。')
    return pid


def entry_action(db, fields, uploads):
    pid = int(fields['project_id'])
    if not db.execute("SELECT id FROM personal_projects WHERE id=? AND deleted=''", (pid,)).fetchone():
        raise ValueError('项目不存在或已删除。')
    operation, moment = fields.get('operation','save'), stamp()
    entry = None
    if fields.get('entry'):
        entry = db.execute('SELECT * FROM project_entries WHERE id=? AND project_id=?',(fields['entry'],pid)).fetchone()
        if not entry or (entry['deleted'] and operation!='restore'):
            raise ValueError('找不到该工作记录。')
        db.execute('INSERT INTO project_entry_versions(entry_id,created,snapshot) VALUES(?,?,?)',
                   (entry['id'],moment,json.dumps(dict(entry),ensure_ascii=False)))
    if operation in {'delete','restore'}:
        if entry is None:
            raise ValueError('找不到该工作记录。')
        db.execute('UPDATE project_entries SET deleted=?,updated=? WHERE id=?',(moment if operation=='delete' else '',moment,entry['id']))
    else:
        body = fields.get('body','').strip()
        if not body:
            raise ValueError('请输入工作内容或批注。')
        source_time = fields.get('occurred')
        occurred = datetime.fromisoformat(source_time).isoformat(sep=' ',timespec='seconds') if source_time else moment
        kind = entry['kind'] if entry else fields.get('kind','log')
        if kind not in {'log','comment'}:
            raise ValueError('无效的工作记录类型。')
        values = (body,occurred,moment,fields.get('category','')[:100],fields.get('tags','')[:300],
                  int(fields.get('important') == '1'),int(fields.get('include_report') == '1'))
        if entry:
            eid = entry['id']
            db.execute('UPDATE project_entries SET body=?,occurred=?,updated=?,category=?,tags=?,important=?,include_report=? WHERE id=?', (*values,eid))
        else:
            eid = db.execute("""INSERT INTO project_entries(project_id,kind,created,body,occurred,updated,category,tags,important,include_report)
                     VALUES(?,?,?,?,?,?,?,?,?,?)""", (pid,kind,moment,*values)).lastrowid
        for name, content in uploads:
            if name and content is not None:
                db.execute('INSERT INTO project_entry_files(entry_id,name,content) VALUES(?,?,?)',(eid,name,content))
    db.execute('UPDATE personal_projects SET updated=? WHERE id=?',(moment,pid))
    return pid


def form(url, label, **fields):
    return (f'<form class="project-inline" method="post" action="{url}">'
            +''.join(f'<input type="hidden" name="{name}" value="{escape(str(value),quote=True)}">' for name,value in fields.items())
            +f'<button class="button-secondary">{escape(label)}</button></form>')


def options(choices, current='', blank=''):
    return (f'<option value="">{escape(blank)}</option>' if blank else '')+''.join(
        f'<option{" selected" if choice==current else ""}>{escape(choice)}</option>' for choice in choices)


def activity_form(pid, kind='log', entry=None):
    data = dict(entry) if entry else {}
    text = '工作日志' if kind=='log' else '手动批注'
    value = escape(data.get('occurred','').replace(' ','T'), quote=True)
    return f'''<form class="project-activity-form" method="post" enctype="multipart/form-data" action="{URL}/entry" data-project="{pid}" data-kind="{kind}">
    <textarea name="body" aria-label="{text}" placeholder="输入{text}" rows="3" required>{escape(data.get('body',''))}</textarea>
    <div class="project-control-row">
    <label>发生时间<input type="datetime-local" name="occurred" value="{value}"></label>
    <label>分类<input name="category" value="{escape(data.get('category',''))}"></label>
    <label>标签<input name="tags" value="{escape(data.get('tags',''))}"></label>
    <label><input name="important" type="checkbox" value="1" {'checked' if data.get('important') else ''}> 重要</label>
    <label><input name="include_report" type="checkbox" value="1" {'checked' if data.get('include_report',kind=='log') else ''}> 纳入汇报</label>
    <label>附件<input type="file" name="file" multiple></label>
    <input type="hidden" name="project_id" value="{pid}"><input type="hidden" name="kind" value="{kind}">
    <input type="hidden" name="entry" value="{data.get('id','')}"><button>{'保存修改' if entry else '追加'+text}</button></div></form>'''


def detail(db, row):
    pid = row['id']
    entries = db.execute('SELECT * FROM project_entries WHERE project_id=? ORDER BY occurred DESC,id DESC LIMIT 100',(pid,)).fetchall()
    tasks = db.execute('SELECT * FROM project_tasks WHERE project_id=? ORDER BY done,id',(pid,)).fetchall()
    task_rows = []
    for item in tasks:
        controls = form(URL+'/action','恢复待办' if item['done'] else '完成',project_id=pid,operation='task-toggle',target=item['id'])
        controls += form(URL+'/action','删除',project_id=pid,operation='task-delete',target=item['id'])
        task_rows.append(f'<li>{"✓ " if item["done"] else ""}{escape(item["title"])} {escape(item["due"])} {controls}</li>')
    task_form = f'''<form method="post" action="{URL}/action" class="project-control-row"><input type="hidden" name="project_id" value="{pid}">
       <input type="hidden" name="operation" value="task-create"><input name="title" required placeholder="子任务名称">
       <input name="due" type="date" aria-label="子任务截止日"><button>添加子任务</button></form>'''
    panels = []
    for kind,label in (('log','工作日志'),('comment','手动批注')):
        cards = [activity_form(pid,kind)]
        for entry in (entry for entry in entries if entry['kind']==kind):
            eid = entry['id']
            if entry['deleted']:
                cards.append('<div class="project-event"><span>已删除的'+label+'</span> '+form(URL+'/entry','恢复',project_id=pid,entry=eid,operation='restore')+'</div>')
                continue
            files = db.execute('SELECT id,name FROM project_entry_files WHERE entry_id=?',(eid,)).fetchall()
            links = ' '.join(f'<a href="{URL}/entry-file?id={file["id"]}">{escape(file["name"])}</a>' for file in files)
            versions = db.execute('SELECT created,snapshot FROM project_entry_versions WHERE entry_id=? ORDER BY id DESC',(eid,)).fetchall()
            revisions = ''.join(f'<li>{escape(version["created"])} <span class="project-notes">{escape(json.loads(version["snapshot"])["body"])}</span></li>' for version in versions)
            lines = f'<div class="project-event"><strong>{entry["occurred"]}</strong> <span>{escape(entry["category"])} {escape(entry["tags"])}</span>'
            lines += f'<p class="project-notes">{escape(entry["body"])}</p><p>{links}</p><small>创建 {entry["created"]} · 修改 {entry["updated"]}</small>'
            lines += '<details><summary>编辑</summary>'+activity_form(pid,kind,entry)+'</details>'
            if revisions:
                lines += '<details><summary>修改记录</summary><ol>'+revisions+'</ol></details>'
            lines += form(URL+'/entry','删除',project_id=pid,entry=eid,operation='delete')+'</div>'
            cards.append(lines)
        panels.append(f'<section><h3>{label}</h3>{"".join(cards)}</section>')
    return f'<div class="project-detail-grid">{"".join(panels)}</div><section><h3>子任务</h3><ul>{"".join(task_rows)}</ul>{task_form}</section>'


def date_range(query):
    today = date.today()
    period = query.get('period','week')
    if period=='day':
        start=end=today
    elif period in {'month','quarter','half','year'}:
        span = {'month':1,'quarter':3,'half':6,'year':12}[period]
        month = 1+((today.month-1)//span)*span
        start = today.replace(month=month,day=1)
        end = date(today.year+(month+span>12),(month+span-1)%12+1,1)-timedelta(days=1)
    else:
        start = today-timedelta(days=today.weekday())
        end = start+timedelta(days=6)
    start = date.fromisoformat(query.get('start') or start.isoformat())
    end = date.fromisoformat(query.get('end') or end.isoformat())
    if start>end:
        raise ValueError('开始日期不能晚于结束日期。')
    return start.isoformat(),end.isoformat()


def entries_in_range(db, query, report=False):
    start,end = date_range(query)
    rows = db.execute("""SELECT e.*,p.title,p.project_type,p.status FROM project_entries e
       JOIN personal_projects p ON p.id=e.project_id WHERE e.deleted='' AND p.deleted=''
       AND e.occurred>=? AND e.occurred<? AND (?=0 OR e.include_report=1)
       AND (?='' OR p.id=?) AND (?='' OR instr(e.body,?) OR instr(p.title,?) OR instr(e.category,?))
       AND (?=0 OR e.important=1) ORDER BY e.occurred DESC,e.id DESC""",
       (start,(date.fromisoformat(end)+timedelta(days=1)).isoformat(),int(report),
        *([query.get('project','')]*2),*([query.get('q','')]*4),int(query.get('important')=='1'))).fetchall()
    return start,end,rows


def reports_page(db, query, report):
    start,end,rows = entries_in_range(db,query,report)
    target = URL+('/reports' if report else '/timeline')
    periods = {'day':'日','week':'周','month':'月','quarter':'季度','half':'半年','year':'年','custom':'自定义'}
    period_links = ' '.join(f'<a class="chip" href="{target}?period={key}">{label}</a>' for key,label in periods.items())
    projects = db.execute("SELECT id,title FROM personal_projects WHERE deleted='' ORDER BY title").fetchall()
    project_options = ''.join(f'<option value="{p["id"]}" {"selected" if str(p["id"])==query.get("project") else ""}>{escape(p["title"])}</option>' for p in projects)
    header = f'''<section><nav class="project-control-row">{period_links} <a href="{URL}">返回项目</a></nav>
       <form method="get" action="{target}" class="project-control-row"><label>开始<input type="date" name="start" value="{start}"></label>
       <label>结束<input type="date" name="end" value="{end}"></label><label>项目<select name="project"><option value="">全部项目</option>{project_options}</select></label>
       <label>搜索<input name="q" value="{escape(query.get("q",""))}"></label><label><input type="checkbox" name="important" value="1" {'checked' if query.get('important')=='1' else ''}>仅重要</label><button>筛选</button></form></section>'''
    content = ''.join(f'<article class="project-event"><label>{f"""<input form="project-generate" type="checkbox" name="entry_ids" value="{row["id"]}" checked>""" if report else ""}'
        f'<strong>{row["occurred"]} · <a href="{URL}?detail={row["project_id"]}#project-{row["project_id"]}">{escape(row["title"])}</a></strong></label> '
        f'{escape(row["category"])}<p class="project-notes">{escape(row["body"])}</p></article>' for row in rows)
    if not report:
        return header+'<section><h2>工作时间轴</h2>'+(content or '<p>此日期范围内暂无记录。</p>')+'</section>'
    saved = db.execute('SELECT * FROM project_report_versions WHERE id=?',(query['snapshot'],)).fetchone() if query.get('snapshot') else None
    snapshots = ''.join(f'<li><a href="{target}?snapshot={row["id"]}">{escape(row["title"])} · {row["created"]}</a></li>'
                        for row in db.execute('SELECT * FROM project_report_versions ORDER BY id DESC LIMIT 100'))
    before = ''
    if saved:
        before = report_editor(saved['title'],saved['body'],saved['start'],saved['end'],saved['id'])
    return header+before+f'''<section><h2>选择汇报记录 · {len(rows)} 条</h2>
      <form method="post" id="project-generate" action="{URL}/reports/generate"><input type="hidden" name="start" value="{start}"><input type="hidden" name="end" value="{end}">
      <label>归类<select name="group"><option value="project">按项目</option><option value="date">按日期</option><option value="category">按工作分类</option><option value="raw">原始时间顺序</option></select></label>
      <button>生成可编辑汇报</button></form>{content or '<p>暂无纳入汇报的工作记录。</p>'}</section>
      <section><h2>已保存汇报</h2><ul>{snapshots or '<li>暂无汇报</li>'}</ul></section>'''


def generate_report(db, fields):
    start,end,rows = entries_in_range(db,fields,True)
    selected = set(map(int,fields.get('entry_ids',[])))
    group = fields.get('group','project')
    grouped = defaultdict(list)
    for row in reversed(rows):
        if row['id'] not in selected:
            continue
        label = {'project':row['title'],'date':row['occurred'][:10],'category':row['category'] or '未分类','raw':'工作记录'}[group]
        grouped[label].append(f'- {row["occurred"][:16]} {row["body"]}')
    if not grouped:
        raise ValueError('请至少勾选一条工作记录。')
    body = '\n\n'.join('## '+label+'\n'+'\n'.join(items) for label,items in grouped.items())
    return report_editor(f'工作汇报 {start} 至 {end}',body,start,end)


def report_editor(title, body, start, end, parent=None):
    exports = (f'''<a href="{URL}/reports/export?id={parent}&amp;format=txt">TXT</a>
                 <a href="{URL}/reports/export?id={parent}&amp;format=md">Markdown</a>
                 <a href="{URL}/reports/export?id={parent}&amp;format=docx">Word</a>
                 <a href="{URL}/reports/export?id={parent}&amp;format=xlsx">Excel</a>
                 <a href="{URL}/reports/export?id={parent}&amp;format=print" target="_blank" rel="noopener">打印 / PDF</a>''') if parent else ''
    return f'''<section><h2>汇报编辑</h2><form method="post" action="{URL}/reports/save">
      <label>标题<input name="title" value="{escape(title)}" required></label>
      <input type="hidden" name="start" value="{escape(start)}"><input type="hidden" name="end" value="{escape(end)}">
      <input type="hidden" name="parent" value="{parent or ''}"><textarea name="body" aria-label="报告内容" rows="14" required>{escape(body)}</textarea>
      <div class="project-control-row"><button>保存汇报版本</button>{exports}<a href="{URL}/reports">返回汇报中心</a></div></form></section>'''


def save_report(db, fields):
    start,end = date_range(fields)
    if not fields.get('title','').strip() or not fields.get('body','').strip():
        raise ValueError('请输入报告标题及正文。')
    parent = int(fields['parent']) if fields.get('parent') else None
    if parent and not db.execute('SELECT id FROM project_report_versions WHERE id=?',(parent,)).fetchone():
        raise ValueError('找不到原报告版本。')
    return db.execute('INSERT INTO project_report_versions(title,body,start,end,created,parent) VALUES(?,?,?,?,?,?)',
                      (fields['title'],fields['body'],start,end,stamp(),parent)).lastrowid


def report_word(title, body):
    parts = {
        '[Content_Types].xml': '''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
          <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
          <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
        </Types>''',
        '_rels/.rels': '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
        </Relationships>''',
    }
    paragraphs = []
    for index, text in enumerate([title,*body.splitlines()]):
        bold = index==0 or text.startswith('## ')
        properties = '<w:rPr><w:b/><w:sz w:val="32"/></w:rPr>' if bold else ''
        content = escape(spreadsheet_text(text.removeprefix('## ')))
        paragraphs.append(f'<w:p><w:r>{properties}<w:t xml:space="preserve">{content}</w:t></w:r></w:p>')
    parts['word/document.xml'] = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        +''.join(paragraphs)+'</w:body></w:document>')
    output = io.BytesIO()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
        for name, part in parts.items():
            archive.writestr(name,'<?xml version="1.0" encoding="UTF-8"?>'+part)
    return output.getvalue()


def report_excel(report):
    return weekly_workbook([{'work_category':'项目汇报','period':'week','reference_number':'',
                             'title':report['title'],'collaborators':'','work_date':report['start'],
                             'content':chunk} for chunk in split_report_text(report['body'])])


def split_report_text(body):
    group, lines = '', []
    for line in body.splitlines():
        if line.startswith('## '):
            if lines:
                yield (group+'\n' if group else '')+'\n'.join(lines)
                lines = []
            group = line[3:]
        elif line.strip():
            lines.append(line)
    if lines or group:
        yield (group+'\n' if group else '')+'\n'.join(lines)


def settings_page(db):
    sections = []
    for key,label in (('status','状态'),('project_type','项目类型'),('priority','优先级')):
        values = escape('\n'.join(settings(db,key)))
        sections.append(f'''<section><h2>{label}</h2><form method="post" action="{URL}/action">
          <input type="hidden" name="operation" value="settings"><input type="hidden" name="kind" value="{key}">
          <label>每行一个，按显示次序排列<textarea name="options" rows="8">{values}</textarea></label><button>保存{label}</button></form></section>''')
    return f'<p><a href="{URL}">返回项目</a></p>'+'<div class="project-detail-grid">'+''.join(sections)+'</div>'
