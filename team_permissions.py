"""Default-deny policy for every legacy route. No permission is based on display names."""
from urllib.parse import urlsplit, parse_qs

import app as legacy
from team_store import MANAGERS

READ_PATHS = frozenset(('/', '/workspace', '/manage', '/workspace/folder-counts', '/case', '/oa',
    '/deadlines', '/trash', '/ledger-columns.js', '/workspace.css', '/team.css', '/preview', '/preview/page',
    '/workspace/folders', '/project-ui.js', '/reading.js', '/reading/figure'))
PRIVATE_GET = frozenset(('/personal-work', '/personal-work/report', '/personal-work/delete',
    '/personal-projects', '/personal-projects/file', '/personal-projects/delete', '/personal-work/history',
    '/personal-projects/timeline', '/personal-projects/reports', '/personal-projects/settings',
    '/personal-projects/reports/export', '/personal-projects/entry-file',
    '/patent-research', '/patent-research/file', '/patent-research/text', '/patent-research/delete'))
PRIVATE_POST = frozenset(('/personal-work/save', '/personal-work/delete',
    '/personal-projects/save', '/personal-projects/delete', '/personal-projects/upload',
    '/personal-projects/action', '/personal-projects/entry', '/personal-projects/reports/generate', '/personal-projects/reports/save',
    '/patent-research/save', '/patent-research/delete', '/patent-research/import', '/patent-research/export', '/patent-research/move'))
ADMIN_PATHS = frozenset(('/backup', '/team/users', '/team/users/create', '/team/users/update',
    '/team/users/password', '/team/audit'))
MANAGER_PATHS = frozenset(('/team/assign', '/ledger/import', '/ledger/import/preview',
    '/ledger/import/commit', '/ledger/attachment-import', '/ledger/attachment-import/preview',
    '/ledger/attachment-import/commit', '/ledger/groups', '/ledger/groups/save', '/ledger/groups/delete',
    '/ledger/columns', '/ledger/columns/create',
    '/folders/create', '/folders/rename', '/folders/delete', '/folders/organize', '/folders/create-child',
    '/folders/reorder', '/demo', '/reading/initialize'))
CASE_POST = frozenset(('/save', '/ledger/save', '/stage', '/disclosure/save', '/memo/save',
    '/comparison', '/upload', '/attachment/final', '/attachment/delete', '/deadline',
    '/case/delete', '/case/restore', '/folders/attachment/remove', '/folders/attachment/restore'))
BATCH_POST = frozenset(('/cases/delete/confirm', '/cases/delete', '/cases/batch-edit', '/cases/batch-edit/apply',
    '/folders/choose', '/folders/transfer', '/folders/remove/confirm', '/folders/remove',
    '/export/selected', '/export/selected-with-files'))


class Denied(Exception):
    pass


def positive(value):
    result = int(value or 0)
    if result <= 0:
        raise ValueError('请选择有效案件')
    return result


def targets_for(service, path, fields):
    targets = []
    with legacy.connect(service.shared) as db:
        if path == '/ledger/attachment-import/commit':
            import json
            batch = db.execute('SELECT entries FROM attachment_imports WHERE token=?', (fields.get('import_token',''),)).fetchone()
            if batch:
                targets += [('ledger', positive(entry[1])) for entry in json.loads(batch['entries'])]
        if path == '/reading/save':
            import re
            targets += [('ledger', positive(key[5:])) for key in fields if re.fullmatch(r'case_\d+', key)]
        if path == '/reading/initialize':
            rows = db.execute("""SELECT c.id FROM cases c JOIN attachments a ON a.id=coalesce(
                (SELECT attachment_id FROM final_application_files f WHERE f.case_id=c.id),
                (SELECT id FROM attachments b WHERE b.case_id=c.id AND b.category='申请文件' ORDER BY b.id DESC LIMIT 1))
                LEFT JOIN case_reading r ON r.case_id=c.id
                WHERE c.deleted_at='' AND (r.case_id IS NULL OR r.extracted_at='') ORDER BY c.id LIMIT 20""").fetchall()
            targets += [('ledger', row[0]) for row in rows]
        if path in CASE_POST or path in ('/case/delete', '/folders/remove/confirm'):
            if fields.get('id'):
                targets.append(('ledger', positive(fields['id'])))
        if path == '/toggle':
            row = db.execute('SELECT case_id FROM deadlines WHERE id=?', (positive(fields.get('deadline_id')),)).fetchone()
            if not row:
                raise LookupError('期限不存在')
            targets.append(('ledger', row[0]))
            if fields.get('id'):
                targets.append(('ledger', positive(fields['id'])))
        if path in ('/attachment', '/reading/full', '/attachment/delete', '/folders/attachment/remove'):
            if path in ('/attachment', '/reading/full'):
                row = db.execute('SELECT case_id FROM attachments WHERE id=?', (positive(fields.get('id')),)).fetchone()
            else:
                row = db.execute('SELECT case_id FROM attachments WHERE stored=?', (fields.get('file', ''),)).fetchone()
            if not row:
                raise LookupError('附件不存在')
            targets.append(('ledger', row[0]))
        if path in BATCH_POST:
            ids = fields.get('case_ids', [])
            if isinstance(ids, str):
                ids = [ids]
            targets += [('ledger', positive(cid)) for cid in ids]
        if path == '/oa/case/save':
            if fields.get('oa_case_id'):
                targets.append(('oa', positive(fields['oa_case_id'])))
        if path == '/oa/case/edit':
            targets.append(('oa', positive(fields.get('id'))))
        if path == '/oa/save':
            target = fields.get('target') or 'ledger:'+str(fields.get('case_id', ''))
            source, cid = legacy.oa_target(target)
            targets.append((source, cid))
            if fields.get('oa_id'):
                row = db.execute('SELECT case_id,oa_case_id FROM office_actions WHERE id=?', (positive(fields['oa_id']),)).fetchone()
                if not row:
                    raise LookupError('OA 记录不存在')
                targets.append(('ledger', row['case_id']) if row['case_id'] else ('oa', row['oa_case_id']))
        if path == '/team/assign':
            targets.append((fields.get('source'), positive(fields.get('case_id'))))
    return list(dict.fromkeys(targets))


def authorize(service, user, path, method, fields):
    role = user['role']
    if method == 'GET' and path.startswith('/patent-notes/'):
        return []
    if method == 'POST' and path in ('/reading/preference', '/reading/comment', '/reading/star'):
        if path != '/reading/preference':
            row = service.case('ledger', positive(fields.get('case_id')))
            if not row or row['deleted_at']:
                raise LookupError('案件不存在')
        return []  # Personal annotations and preferences never edit the shared case.
    if method == 'GET' and path in ('/literature', '/literature/template', '/literature/pdf'):
        return []
    if method == 'POST' and path == '/literature/reading':
        return []
    if method == 'POST' and path in ('/literature/save', '/literature/batch', '/literature/unlink',
            '/literature/import/preview', '/literature/import/commit', '/literature/pdf/preview', '/literature/pdf/commit'):
        if role == 'reader':
            raise Denied('只读账号不能修改共用文献。')
        return []
    if method == 'POST' and path in ('/ledger/sort', '/ledger/page-size'):
        return []  # These routes only redirect to a per-browser view; no shared preference writes.
    if path in ADMIN_PATHS:
        if role != 'admin':
            raise Denied('仅系统管理员可执行此操作。')
        return []
    if path in MANAGER_PATHS:
        if role not in MANAGERS:
            raise Denied('仅主管或管理员可执行此操作。')
        return targets_for(service, path, fields)
    if method == 'GET' and path in READ_PATHS | PRIVATE_GET:
        return []
    if method == 'POST' and path in PRIVATE_POST:
        return []
    if path == '/export' and method == 'GET':
        if role == 'reader':
            raise Denied('只读账号不能导出案件。')
        return []
    allowed = ((method == 'POST' and path in CASE_POST | BATCH_POST | {'/toggle', '/oa/save', '/oa/case/save', '/reading/save'})
        or (method == 'GET' and path in {'/attachment', '/reading/full', '/case/delete', '/attachment/delete',
            '/folders/attachment/remove', '/folders/remove/confirm', '/oa/case/edit', '/new', '/oa/new'}))
    if not allowed:
        raise Denied('此操作未开放。')
    if role == 'reader':
        raise Denied('只读账号不能编辑、下载或导出案件。')
    targets = targets_for(service, path, fields)
    creating = path in ('/new', '/oa/new') or (method == 'POST' and
        ((path == '/save' and not fields.get('id')) or (path == '/oa/case/save' and not fields.get('oa_case_id'))))
    if not targets and not creating:
        raise Denied('请选择有权操作的案件。')
    if any(not service.can_edit(user, source, cid) for source, cid in targets):
        raise Denied('你只能编辑、下载和导出自己负责的案件；其他案件仅可在线查看。')
    if fields.get('batch_field') == 'assignee':
        raise Denied('请通过分配负责人功能调整负责人。')
    return targets
