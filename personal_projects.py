import uuid
from collections import defaultdict
from datetime import date
from html import escape


STATUSES = ('待开始', '进行中', '已完成')


def save_project(db, fields):
    title = fields.get('title', '').strip()
    status = fields.get('status')
    if not title:
        raise ValueError('请填写项目名称')
    if status not in STATUSES:
        raise ValueError('请选择项目状态')
    due = fields.get('due', '')
    if due:
        try:
            due = date.fromisoformat(due).isoformat()
        except ValueError:
            raise ValueError('请选择有效的目标日期') from None
    values = (title, status, due, fields.get('notes', ''))
    if fields.get('project_id'):
        updated = db.execute('UPDATE personal_projects SET title=?, status=?, due=?, notes=? WHERE id=?',
                             (*values, int(fields['project_id'])))
        if not updated.rowcount:
            raise ValueError('项目不存在')
    else:
        db.execute('INSERT INTO personal_projects(title,status,due,notes) VALUES(?,?,?,?)', values)


def find_project(db, project_id):
    project = db.execute('SELECT * FROM personal_projects WHERE id=?', (project_id,)).fetchone()
    if not project:
        raise LookupError('项目不存在')
    return project


def delete_project(db, project_id):
    deleted = db.execute('DELETE FROM personal_projects WHERE id=?', (project_id,))
    if not deleted.rowcount:
        raise ValueError('项目不存在或已删除')


def delete_page(project):
    return (f'<section class="project-editor"><h2>删除「{escape(project["title"])}」？</h2>'
            '<p>项目及其附件将一并删除。此操作无法撤销。</p>'
            '<form class="personal-form-actions" action="/personal-projects/delete" method="post">'
            f'<input type="hidden" name="project_id" value="{project["id"]}">'
            '<button class="button-danger">确认删除</button><a href="/personal-projects">取消</a></form></section>')


def project_editor(project):
    title, status, due, notes = ((project[key] for key in ('title', 'status', 'due', 'notes'))
                                 if project else ('', STATUSES[0], '', ''))
    options = ''.join(f'<option{" selected" if label == status else ""}>{label}</option>' for label in STATUSES)
    controls = f'<input type="hidden" name="project_id" value="{project["id"]}">' if project else ''
    heading = '编辑项目' if project else '添加项目'
    return f'''<section class="project-editor" id="project-editor"><h2>{heading}</h2>
      <form class="personal-entry-form" action="/personal-projects/save" method="post">
        <label>项目名称<input name="title" value="{escape(title)}" required></label>
        <div class="personal-form-fields">
          <label>状态<select name="status">{options}</select></label>
          <label>目标日期（选填）<input name="due" type="date" value="{escape(due)}"></label>
        </div>
        <label>备注（选填）<textarea name="notes" rows="5">\n{escape(notes)}</textarea></label>
        <div class="personal-form-actions"><button>保存项目</button>{controls}<a href="/personal-projects">取消</a></div>
      </form></section>'''


def add_attachment(db, project_id, file):
    if not file or not file[0] or file[1] is None:
        raise ValueError('请先选择要上传的文件')
    name, content = file
    inserted = db.execute('''INSERT INTO personal_project_files(id, project_id, name, content)
                            SELECT ?, id, ?, ? FROM personal_projects WHERE id=?''',
                          (uuid.uuid4().hex, name, content, project_id))
    if not inserted.rowcount:
        raise ValueError('项目不存在或已删除')


def find_attachment(db, file_id):
    attachment = db.execute('SELECT name, content FROM personal_project_files WHERE id=?', (file_id,)).fetchone()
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


def projects_page(db, edit_id, creating=False, expanded_files=None):
    projects = db.execute("SELECT * FROM personal_projects ORDER BY due='', due, id DESC").fetchall()
    attachments = defaultdict(list)
    for attachment in db.execute('SELECT id, project_id, name FROM personal_project_files ORDER BY rowid DESC'):
        attachments[attachment['project_id']].append(attachment)
    project = find_project(db, edit_id) if edit_id else None
    editor = project_editor(project) if project or creating else ''
    lanes = {status: [] for status in STATUSES}
    today = date.today().isoformat()
    projects = sorted(projects, key=lambda row: STATUSES.index(row['status']))
    for index, row in enumerate(projects, 1):
        title = escape(row['title'])
        project_id = row['id']
        due_text = ''
        if row['due']:
            overdue = row['status'] != '已完成' and row['due'] < today
            style = 'overdue' if overdue else 'muted'
            due_text = f'<p class="{style}">目标日期 {escape(row["due"])}{" · 已逾期" if overdue else ""}</p>'
        notes = f'<p class="project-notes">{escape(row["notes"])}</p>' if row['notes'] else ''
        files = attachment_panel(project_id, attachments[project_id], str(project_id) == expanded_files)
        lanes[row['status']].append(
            f'<article class="project-card" id="project-{project_id}"><h3>'
            f'<span class="project-order" aria-label="序号 {index}">{index:02d}</span><span>{title}</span></h3>'
            f'{due_text}{notes}<div class="project-actions">'
            f'<a href="/personal-projects?edit={project_id}#project-editor" aria-label="编辑 {title}">编辑</a>'
            f'<a class="overdue" href="/personal-projects/delete?id={project_id}" aria-label="删除 {title}">删除</a>'
            f'</div>{files}</article>')
    board = ''.join(
        f'<section class="project-lane project-lane-{style}"><h2>{status} '
        f'<span class="project-count">{len(cards)}</span></h2>'
        + (''.join(cards) or '<p class="muted project-empty">暂无项目</p>') + '</section>'
        for (status, cards), style in zip(lanes.items(), ('pending', 'active', 'done')))
    add = '<div class="project-toolbar"><a class="button" href="/personal-projects?new=1#project-editor">＋ 添加项目</a></div>'
    return f'{editor or add}<div class="project-board">{board}</div>'
