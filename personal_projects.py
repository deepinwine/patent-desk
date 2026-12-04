import uuid
from collections import defaultdict
from datetime import date
from html import escape
from urllib.parse import urlencode

import project_features as features

STATUSES = features.STATUSES


def save_project(db, fields):
    title = fields.get('title', '').strip()
    original = find_project(db, fields['project_id']) if fields.get('project_id') else None
    status = fields.get('status') or (original['status'] if original else '待处理')
    if not title:
        raise ValueError('请填写项目名称')
    if status not in features.eligible(db,'status',original['status'] if original else ''):
        raise ValueError('请选择项目状态')
    due = fields.get('due', '')
    if due:
        try:
            due = date.fromisoformat(due).isoformat()
        except ValueError:
            raise ValueError('请选择有效的目标日期') from None
    optional = ('number','patent_number','project_type','priority','start','focus','next_step','tags')
    extras = {key:fields.get(key,original[key] if original else '') for key in optional}
    if extras['start']:
        extras['start'] = date.fromisoformat(extras['start']).isoformat()
    for key in ('project_type','priority'):
        if extras[key] and extras[key] not in features.eligible(db,key,original[key] if original else ''):
            raise ValueError('请选择有效的项目类型或优先级。')
    completed = (original['completed'] if original else '')
    if status == '已完成':
        completed = completed or date.today().isoformat()
    elif status != '已归档':
        completed = ''
    values = {'title':title,'status':status,'due':due,'notes':fields.get('notes',''),'completed':completed,
              'updated':features.stamp(),**extras}
    if original:
        db.execute('UPDATE personal_projects SET '+','.join(key+'=?' for key in values)+' WHERE id=?',
                   (*values.values(), original['id']))
    else:
        position = db.execute("SELECT coalesce(min(position),0)-1 FROM personal_projects WHERE deleted=''").fetchone()[0]
        values.update({'position':position,'created':features.stamp()})
        cursor = db.execute('INSERT INTO personal_projects('+','.join(values)+') VALUES('+','.join('?' for _ in values)+')',tuple(values.values()))
        if not extras['number']:
            db.execute('UPDATE personal_projects SET number=? WHERE id=?',(f'PRJ-{cursor.lastrowid:04d}',cursor.lastrowid))


def find_project(db, project_id):
    project = db.execute("SELECT * FROM personal_projects WHERE id=? AND deleted=''", (project_id,)).fetchone()
    if not project:
        raise LookupError('项目不存在')
    return project


def delete_project(db, project_id):
    deleted = db.execute("UPDATE personal_projects SET deleted=?,updated=? WHERE id=? AND deleted=''",
                         (features.stamp(),features.stamp(),project_id))
    if not deleted.rowcount:
        raise ValueError('项目不存在或已删除')


def delete_page(project):
    return (f'<section class="project-editor"><h2>删除「{escape(project["title"])}」？</h2>'
            '<p>项目将移入回收站，可连同日志、子任务和附件一起恢复。</p>'
            '<form class="personal-form-actions" action="/personal-projects/delete" method="post">'
            f'<input type="hidden" name="project_id" value="{project["id"]}">'
            '<button class="button-danger">确认删除</button><a href="/personal-projects">取消</a></form></section>')


def project_editor(db, project):
    title, status, due, notes = ((project[key] for key in ('title', 'status', 'due', 'notes'))
                                 if project else ('', STATUSES[0], '', ''))
    values = dict(project) if project else {}
    options = features.options(features.eligible(db,'status',status),status)
    extras = ''.join(f'<label>{label}<input name="{key}" type="{kind}" value="{escape(values.get(key,""))}"></label>'
                     for key,label,kind in (('number','项目编号','text'),('patent_number','关联专利案号','text'),
                                            ('start','计划开始时间','date'),('tags','标签','text'),
                                            ('focus','当前工作重点','text'),('next_step','下一步工作计划','text')))
    for key,label in (('priority','优先级'),('project_type','项目类型')):
        current = values.get(key,'')
        extras += f'<label>{label}<select name="{key}">{features.options(features.eligible(db,key,current),current,"未设置")}</select></label>'
    controls = f'<input type="hidden" name="project_id" value="{project["id"]}">' if project else ''
    heading = '编辑项目' if project else '添加项目'
    return f'''<section class="project-editor" id="project-editor"><h2>{heading}</h2>
      <form class="personal-entry-form" action="/personal-projects/save" method="post">
        <label>项目名称<input name="title" value="{escape(title)}" required></label>
        <div class="personal-form-fields">
          <label>状态<select name="status">{options}</select></label>
          <label>目标日期（选填）<input name="due" type="date" value="{escape(due)}"></label>
          {extras}
        </div>
        <label>备注（选填）<textarea name="notes" rows="5">\n{escape(notes)}</textarea></label>
        <div class="personal-form-actions"><button>保存项目</button>{controls}<a href="/personal-projects">取消</a></div>
      </form></section>'''


def add_attachment(db, project_id, file):
    if not file or not file[0] or file[1] is None:
        raise ValueError('请先选择要上传的文件')
    name, content = file
    inserted = db.execute('''INSERT INTO personal_project_files(id, project_id, name, content)
                            SELECT ?, id, ?, ? FROM personal_projects WHERE id=? AND deleted='' ''',
                          (uuid.uuid4().hex, name, content, project_id))
    if not inserted.rowcount:
        raise ValueError('项目不存在或已删除')


def find_attachment(db, file_id):
    attachment = db.execute("""SELECT f.name,f.content FROM personal_project_files f JOIN personal_projects p
                               ON p.id=f.project_id WHERE f.id=? AND p.deleted=''""", (file_id,)).fetchone()
    if not attachment:
        raise LookupError('项目附件不存在')
    return attachment


def attachment_panel(project_id, attachments, expanded):
    links = ''.join(f'<li><a href="/personal-projects/file?id={row["id"]}">{escape(row["name"])}</a></li>'
                    for row in attachments)
    items = f'<ul>{links}</ul>' if links else ''
    return (f'<details class="project-files"{" open" if expanded else ""}>'
            f'<summary>附件（{len(attachments)}）</summary>{items}'
            '<form action="/personal-projects/upload" method="post" enctype="multipart/form-data">'
            f'<input type="hidden" name="project_id" value="{project_id}">'
            '<label>选择文件（可多选）<input type="file" name="file" multiple required></label>'
            '<button class="button-secondary">上传文件</button></form></details>')


def projects_page(db, edit_id, creating=False, expanded_files=None, query=None):
    query = query or {}
    projects = features.sort_projects(db,query)
    attachments = defaultdict(list)
    for attachment in db.execute('SELECT id, project_id, name FROM personal_project_files ORDER BY rowid DESC'):
        attachments[attachment['project_id']].append(attachment)
    project = find_project(db, edit_id) if edit_id else None
    editor = project_editor(db,project) if project or creating else ''
    board_mode = query.get('layout')=='board'
    lanes = {}
    today = date.today().isoformat()
    if board_mode:
        ordering = features.eligible(db,'status')
        projects = sorted(projects, key=lambda row:ordering.index(row['status']) if row['status'] in ordering else len(ordering))
    cards = []
    for index, row in enumerate(projects, 1):
        title = escape(row['title'])
        project_id = row['id']
        due_text = ''
        if row['deleted']:
            restore = features.form('/personal-projects/action','恢复项目',project_id=project_id,operation='restore')
            cards.append(f'<article class="project-card"><h3>{title}</h3><p>删除于 {row["deleted"]}</p>{restore}</article>')
            continue
        if row['due']:
            overdue = row['status'] not in ('已完成','已归档','已取消') and row['due'] < today
            style = 'overdue' if overdue else 'muted'
            due_text = f'<p class="{style}">目标日期 {escape(row["due"])}{" · 已逾期" if overdue else ""}</p>'
        notes = f'<p class="project-notes">{escape(row["notes"])}</p>' if row['notes'] else ''
        files = attachment_panel(project_id, attachments[project_id], str(project_id) == expanded_files)
        action = features.URL+'/action'
        complete = '重新启动' if row['status'] in ('已完成','已归档','暂缓处理') else '完结'
        controls = ''.join(features.form(action,label,project_id=project_id,**fields) for label,fields in (
            ('取消星标' if row['starred'] else '星标',{'operation':'starred'}),
            ('取消置顶' if row['pinned'] else '置顶',{'operation':'pinned'}),
            ('取消今日重点' if row['today_focus'] else '今日重点',{'operation':'today_focus'}),
            (complete,{'operation':'state','value':'进行中' if complete=='重新启动' else '已完成'}),
            ('暂停',{'operation':'state','value':'暂缓处理'}),
            ('归档',{'operation':'state','value':'已归档'}),
        ))
        order_controls = ''
        if query.get('sort','manual')=='manual':
            order_controls = ''.join(features.form(action,label,project_id=project_id,operation='order',where=where)
                                     for label,where in (('上移','up'),('下移','down'),('移到顶部','top'),('移到底部','bottom')))
            order_controls += f'''<form class="project-inline" method="post" action="{action}">
               <input type="hidden" name="project_id" value="{project_id}"><input type="hidden" name="operation" value="order">
               <label>移至位置 <input name="value" type="number" min="1" required></label><button class="button-secondary">移动</button></form>'''
        timeline = features.detail(db,row) if query.get('detail')==str(project_id) else ''
        quick = '<details><summary>追加工作日志</summary>'+features.activity_form(project_id)+'</details>' if not timeline else ''
        last = f'<p class="project-notes muted">最近工作 · {escape(row["last_body"][:110])}</p>' if row['last_body'] else ''
        drag = f'<button type="button" draggable="true" data-project-drag="{project_id}" aria-label="拖动调整项目顺序" class="button-secondary">⠿</button>' if order_controls else ''
        badges = ''.join(f'<span class="chip">{escape(value)}</span>' for value in (row['number'],row['patent_number'],
                         None if board_mode else row['status'],row['priority'],row['focus'],f'{row["log_count"]} 条日志',
                         f'子任务 {row["tasks_done"]}/{row["tasks_total"]}') if value)
        select = '' if board_mode else f'<input form="project-batch" name="project_ids" value="{project_id}" type="checkbox" aria-label="勾选{title}">'
        project_card = (
            f'<article class="project-card" id="project-{project_id}" data-project-card="{project_id}"><h3>{select}{drag}'
            f'<span class="project-order" aria-label="序号 {index}">{index:02d}</span><span>'
            f'<a href="/personal-projects?{urlencode({**query,"detail":project_id})}#project-{project_id}">{title}</a></span></h3>'
            f'<div class="project-control-row">{badges}</div>{due_text}{notes}{last}<div class="project-actions">'
            f'<a href="/personal-projects?edit={project_id}#project-editor" aria-label="编辑 {title}">编辑</a>'
            f'<a class="overdue" href="/personal-projects/delete?id={project_id}" aria-label="删除 {title}">删除</a>'
            f'</div><details><summary>项目操作</summary><div class="project-control-row">{controls}{order_controls}</div></details>'
            f'{quick}{files}{timeline}</article>')
        cards.append(project_card)
        lanes.setdefault(row['status'],[]).append(project_card)
    board = ''.join(
        f'<section class="project-lane project-lane-{style}"><h2>{status} '
        f'<span class="project-count">{len(cards)}</span></h2>'
        + (''.join(cards) or '<p class="muted project-empty">暂无项目</p>') + '</section>'
        for status in tuple(dict.fromkeys((*features.eligible(db,'status'),*lanes.keys())))
        for cards in (lanes.get(status,[]),)
        for style in ({'进行中':'active','已完成':'done'}.get(status,'pending'),)) if board_mode else ''
    view_links = ' '.join(f'<a class="chip" href="?{urlencode({**query,"view":key,"detail":""})}">{label}</a>' for key,label in
                          (('','进行中的项目'),('all','全部'),('star','星标'),('today','今日重点'),('archive','归档'),('trash','回收站')))
    layout_link = f'<a href="?{urlencode({**query,"layout":"" if board_mode else "board"})}">{"列表" if board_mode else "看板"}</a>'
    filter_options = ''.join(f'<label>{label}<select name="{key}">{features.options(features.eligible(db,key,query.get(key,"")),query.get(key,""),"全部")}</select></label>'
                             for key,label in (('status','状态'),('project_type','类型'),('priority','优先级')))
    sort_options = ''.join(f'<option value="{value}" {"selected" if query.get("sort")==value else ""}>{label}</option>' for value,label in features.SORTS.items())
    quick_add = '''<form method="post" action="/personal-projects/save" class="project-control-row"><label>项目名称
               <input name="title" required placeholder="输入名称即可建立项目"></label><button>＋ 添加项目</button></form>'''
    toolbar = f'''<section class="project-toolbar-new"><div class="project-control-row">{quick_add}
      <a href="/personal-projects?new=1#project-editor">更多新增选项</a><a href="/personal-projects/timeline">全局工作时间轴</a>
      <a href="/personal-projects/reports">工作汇报</a><a href="/personal-projects/settings">项目设置</a></div>
      <nav class="project-control-row">{view_links} {layout_link} <span class="muted">{len(projects)} 个项目</span></nav>
      <form method="get" action="/personal-projects" class="project-control-row">
       <input type="hidden" name="view" value="{escape(query.get("view",""))}"><input type="hidden" name="layout" value="{escape(query.get("layout",""))}">
       <label>搜索<input name="q" value="{escape(query.get("q",""))}"></label>{filter_options}<label>排序<select name="sort">{sort_options}</select></label><button>筛选</button></form></section>'''
    batch = ''
    if not board_mode and query.get('view')!='trash':
        batch = f'''<form id="project-batch" method="post" action="/personal-projects/action" class="project-control-row" data-status-count="{len(features.eligible(db,'status'))}">
          <input type="hidden" name="operation" value="batch"><label>批量修改<select name="field"><option value="status">状态</option><option value="priority">优先级</option></select></label>
          <select name="value" aria-label="目标状态或优先级">{features.options(features.eligible(db,"status")+features.eligible(db,"priority"),blank="请选择值")}</select>
          <button class="button-secondary">应用到勾选项目</button></form>'''
    rows = '<div class="project-board">'+board+'</div>' if board_mode else '<div class="project-list">'+''.join(cards)+'</div>'
    return editor+toolbar+batch+(rows if projects else '<section>当前视图下暂无项目。</section>')+'<script src="/project-ui.js" defer></script>'
