"""Production WSGI entry for shared accounts and owner-restricted patent cases."""
import datetime as dt
import hmac
import io
import json
import os
import secrets
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup
from flask import (Flask, Response, abort, g, redirect, render_template, request,
                   send_file, session)
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

import app as legacy
from accounts import REMEMBER_SECONDS
from team_store import TeamService, ROLES, MANAGERS
from team_permissions import (authorize, Denied, targets_for, ADMIN_PATHS, MANAGER_PATHS,
                              PRIVATE_GET, PRIVATE_POST, READ_PATHS)

NON_MUTATING_POST = frozenset(('/export/selected', '/export/selected-with-files',
    '/cases/delete/confirm', '/cases/batch-edit', '/folders/choose', '/folders/remove/confirm',
    '/ledger/import/preview', '/ledger/attachment-import/preview', '/ledger/sort', '/ledger/page-size'))


def create_app(config=None):
    web = Flask(__name__, static_folder=None)
    production = os.environ.get('PATENT_DESK_PRODUCTION') == '1'
    web.config.update(
        DATA_ROOT=Path(os.environ.get('PATENT_DESK_DATA', str(legacy.ROOT / 'server-data'))),
        SECRET_KEY=os.environ.get('PATENT_DESK_SECRET'),
        SESSION_COOKIE_NAME='patent_team_session', SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=production, SESSION_COOKIE_SAMESITE='Strict',
        PERMANENT_SESSION_LIFETIME=dt.timedelta(seconds=REMEMBER_SECONDS),
        MAX_CONTENT_LENGTH=50 * 1024 * 1024, MAX_FORM_MEMORY_SIZE=2 * 1024 * 1024,
        MAX_FORM_PARTS=10000,
        TRUSTED_HOSTS=[host.strip() for host in os.environ.get(
            'PATENT_DESK_HOSTS', 'localhost,127.0.0.1,[::1]').split(',') if host.strip()],
    )
    if config:
        web.config.update(config)
    root = Path(web.config['DATA_ROOT']).resolve()
    if production and (not web.config['SECRET_KEY'] or len(web.config['SECRET_KEY']) < 32
                       or web.config['SECRET_KEY'].startswith('replace-with-')):
        raise RuntimeError('生产环境必须设置至少 32 字符的 PATENT_DESK_SECRET。')
    service = TeamService(root)
    web.extensions['patent_team'] = service
    if not web.config['SECRET_KEY']:
        keyfile = root / '.session-secret'
        try:
            descriptor = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, 'w') as handle:
                handle.write(secrets.token_hex(32))
        web.config['SECRET_KEY'] = keyfile.read_text().strip()
    if os.environ.get('PATENT_DESK_TRUST_PROXY') == '1':
        # Enabled only behind the bundled private Caddy network; never trust a forwarded Host.
        web.wsgi_app = ProxyFix(web.wsgi_app, x_for=1, x_proto=1, x_host=0)

    @web.before_request
    def authenticate_request():
        # Flask still runs before_request on routing errors; do not replace an
        # untrusted-Host error with a login redirect.
        if request.routing_exception is not None:
            raise request.routing_exception
        _ = request.host
        if request.path == '/healthz':
            return None
        if request.path in ('/register', '/forgot'):
            abort(403, '公开注册和问题找回已关闭，请联系管理员。')
        session.setdefault('csrf', secrets.token_urlsafe(32))
        g.user = service.accounts.user_for(session.get('token', ''))
        if request.method == 'POST':
            if request.path in ('/login', '/setup'):
                request.max_content_length = 16_384
            origin = request.headers.get('Origin')
            if origin and origin != request.host_url.rstrip('/'):
                abort(400, '拒绝跨来源请求。')
            supplied = (request.headers.get('X-Notes-Key', '') if request.path.startswith('/patent-notes/')
                        else request.form.get('_csrf', ''))
            if not supplied.isascii() or not hmac.compare_digest(supplied, session['csrf']):
                abort(400, '页面已失效，请刷新后重试。')
        public = request.path in ('/login', '/setup', '/workspace.css', '/team.css')
        if not g.user and not public:
            session.pop('token', None)
            return redirect('/setup' if service.accounts.needs_setup() else '/login', code=303)

    @web.after_request
    def security_headers(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'same-origin'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'")
        if request.path.startswith('/patent-notes/'):
            response.headers['X-Frame-Options'] = 'SAMEORIGIN'
            response.headers['Content-Security-Policy'] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
                "frame-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'self'; base-uri 'none'")
        if request.is_secure:
            response.headers['Strict-Transport-Security'] = 'max-age=31536000'
        return response

    @web.context_processor
    def context():
        return {'user': getattr(g, 'user', None), 'csrf': session.get('csrf', ''), 'roles': ROLES}

    @web.errorhandler(HTTPException)
    def http_error(error):
        return render_template('team_message.html', title='无法完成操作', message=error.description), error.code

    @web.errorhandler(Denied)
    def denied(error):
        return render_template('team_message.html', title='权限不足', message=str(error)), 403

    @web.errorhandler(ValueError)
    @web.errorhandler(LookupError)
    def invalid(error):
        return render_template('team_message.html', title='无法完成操作', message=str(error)), 400

    @web.errorhandler(sqlite3.IntegrityError)
    def conflict(error):
        return render_template('team_message.html', title='保存失败', message='数据重复或关联已变化，请刷新后核对。'), 400

    @web.get('/healthz')
    def health():
        return {'status': 'ok'}

    @web.route('/setup', methods=['GET', 'POST'])
    @web.route('/login', methods=['GET', 'POST'])
    def login():
        setup = service.accounts.needs_setup()
        expected = '/setup' if setup else '/login'
        if request.path != expected:
            return redirect(expected, code=303)
        error = ''
        status = 200
        if request.method == 'POST':
            name = request.form.get('username', '')
            address = request.remote_addr or ''
            with service.lock():
                if service.accounts.throttled(name, address):
                    abort(429, '尝试次数过多，请 15 分钟后重试。')
                try:
                    password = request.form.get('password', '')
                    if setup:
                        if password != request.form.get('confirm_password'):
                            raise ValueError('两次密码不一致。')
                        service.accounts.create(name, password, request.form.get('setup_code', ''))
                    token = service.accounts.authenticate(name, password, request.form.get('remember') == '1')
                    if not service.accounts.user_for(token):
                        service.accounts.sign_out(token)
                        raise ValueError('账号不可用，请联系管理员。')
                    session.clear()
                    session.update(token=token, csrf=secrets.token_urlsafe(32))
                    session.permanent = request.form.get('remember') == '1'
                    return redirect('/', code=303)
                except ValueError as exc:
                    service.accounts.login_failed(name, address)
                    error, status = str(exc), 400
        return render_template('team_login.html', setup=setup, error=error), status

    @web.post('/logout')
    def logout():
        service.accounts.sign_out(session.get('token', ''))
        session.clear()
        return redirect('/login', code=303)

    @web.route('/team/users', methods=['GET'])
    @web.route('/team/users/<action>', methods=['POST'])
    def users(action=None):
        with service.lock():
            user = current_user(service)
            authorize(service, user, request.path, request.method, request.form)
            if action == 'create':
                key = service.accounts.create_member(request.form.get('username', ''),
                    request.form.get('password', ''), request.form.get('role', ''))
                service.audit(user['storage_key'], '创建账户', [key, request.form['role']])
            elif action == 'update':
                key = request.form.get('user_key', '')
                service.accounts.update_member(key, request.form.get('role', ''), request.form.get('active') == '1')
                service.audit(user['storage_key'], '修改角色或状态', [key, request.form.get('role'), request.form.get('active') == '1'])
            elif action == 'password':
                member = service.accounts.member(request.form.get('user_key', ''))
                if not member:
                    raise ValueError('账号不存在')
                service.accounts.reset_local_password(member['username'], request.form.get('password', ''))
                service.audit(user['storage_key'], '重设密码', [member['storage_key']])
            elif action is not None:
                abort(404)
            if action:
                return redirect('/team/users', code=303)
            return render_template('team_users.html', members=service.accounts.members())

    @web.get('/team/audit')
    def audit():
        authorize(service, g.user, request.path, 'GET', {})
        with legacy.connect(service.shared) as db:
            rows = db.execute('SELECT * FROM team_audit ORDER BY id DESC LIMIT 500').fetchall()
        return render_template('team_audit.html', rows=rows)

    @web.post('/team/assign')
    def assign():
        with service.lock():
            user = current_user(service)
            targets = authorize(service, user, request.path, 'POST', request.form)
            require_versions(service, targets, request.form)
            source, cid = targets[0]
            service.assign(source, cid, request.form.get('owner_key', ''), user['storage_key'])
        return redirect(f'/case?id={cid}' if source == 'ledger' else f'/oa?oa_case={cid}', code=303)

    @web.get('/preview')
    @web.get('/preview/page')
    def preview():
        from attachment_preview import preview_response
        # File lookup/render is protected from concurrent delete/replace.
        with service.lock():
            return preview_response(service, current_user(service))

    @web.get('/workspace.css')
    @web.get('/team.css')
    def stylesheet():
        return send_file(legacy.ROOT / request.path.lstrip('/'), mimetype='text/css')

    @web.route('/patent-notes', defaults={'route':''}, methods=['GET'])
    @web.route('/patent-notes/', defaults={'route':'/'}, methods=['GET'])
    @web.route('/patent-notes/<path:route>', methods=['GET','POST'])
    def notes(route):
        from server_notes import response
        return response(service, current_user(service), route if route in ('','/') else '/'+route)

    @web.route('/', defaults={'path': ''}, methods=['GET', 'POST'])
    @web.route('/<path:path>', methods=['GET', 'POST'])
    def business(path):
        route = '/'+path
        # A single lock prevents reassignment racing with a write, and preserves backup consistency.
        with service.lock():
            user = current_user(service)
            fields = request_fields()
            targets = authorize(service, user, route, request.method, fields)
            mutating = request.method == 'POST' and route not in NON_MUTATING_POST
            if mutating:
                require_versions(service, targets, fields)
            bridge = TeamHandler(service, user)
            if request.method == 'POST' and route in ('/reading/preference', '/reading/comment', '/reading/star'):
                if route == '/reading/preference':
                    display = fields.get('display')
                    if display not in ('list','reading'):
                        raise ValueError('无效阅览模式')
                    session['reading_display'] = display
                    return {'ok':True}
                cid = int(fields['case_id'])
                with legacy.connect(service.shared) as db:
                    if route == '/reading/comment':
                        body = fields.get('body','')
                        if len(body)>10000:
                            raise ValueError('批注最多 10000 字符')
                        db.execute('''INSERT INTO team_reading_comments VALUES(?,?,?)
                            ON CONFLICT(user_key,case_id) DO UPDATE SET body=excluded.body''', (user['storage_key'],cid,body))
                    elif fields.get('starred') == '1':
                        db.execute('INSERT OR IGNORE INTO team_reading_stars VALUES(?,?)', (user['storage_key'],cid))
                    else:
                        db.execute('DELETE FROM team_reading_stars WHERE user_key=? AND case_id=?', (user['storage_key'],cid))
                return redirect(legacy.ledger_url(legacy.submitted_view(fields),display='reading')+f'#reading-case-{cid}', code=303)
            if request.method == 'POST' and route == '/reading/initialize':
                import time
                from extraction_worker import extract
                processed = []
                deadline = time.monotonic()+30
                with legacy.connect(service.shared) as db:
                    for source, cid in targets:
                        if time.monotonic()>deadline:
                            break
                        row = db.execute("""SELECT a.* FROM attachments a WHERE a.id=coalesce(
                            (SELECT attachment_id FROM final_application_files WHERE case_id=?),
                            (SELECT id FROM attachments WHERE case_id=? AND category='申请文件' ORDER BY id DESC LIMIT 1))""", (cid,cid)).fetchone()
                        if row:
                            data = extract(service.shared/'uploads'/row['stored'], row['name'])
                            legacy.case_reading.refresh(db, service.shared, row, True, data)
                            processed.append((source,cid))
                service.bump(processed)
                service.audit(user['storage_key'], route, processed)
                return redirect('/?display=reading', code=303)
            if request.method == 'POST' and route in ('/ledger/sort', '/ledger/page-size'):
                view = legacy.submitted_view(fields)
                if route == '/ledger/sort':
                    column, _, order = fields.get('sort_choice', '').partition(':')
                    with legacy.connect(service.shared) as db:
                        columns = dict(legacy.ledger_columns(db))
                    if column not in columns or order not in ('asc', 'desc', 'none'):
                        raise ValueError('请选择有效排序方式')
                    view.update(sort=column if order != 'none' else '', order=order if order != 'none' else '')
                else:
                    size = fields.get('page_size')
                    if size not in legacy.LEDGER_PAGE_SIZES:
                        raise ValueError('请选择有效的每页显示数量')
                    view['page_size'] = size
                return redirect(legacy.ledger_url(view), code=303)
            if route == '/backup':
                from backup import build_backup
                return send_file(io.BytesIO(build_backup(service.data_root)), mimetype='application/zip',
                    as_attachment=True, download_name='专利系统完整备份.zip')
            if route == '/export':
                with legacy.connect(service.shared) as db:
                    rows = db.execute("SELECT * FROM cases WHERE deleted_at='' ORDER BY id").fetchall()
                    rows = [row for row in rows if service.can_edit(user, 'ledger', row['id'])]
                    if request.args.get('with_files') == '1':
                        bridge.send_application_bundle(db, rows)
                    else:
                        bridge.send(legacy.ledger_workbook(rows), legacy.XLSX_MIME, filename='本人有权导出的案件.xlsx')
                service.audit(user['storage_key'], '导出案件', [('ledger', row['id']) for row in rows])
                return bridge.response
            if request.method == 'GET':
                if route == '/ledger-columns.js':
                    return send_file(legacy.ROOT / 'ledger-columns.js', mimetype='text/javascript')
                bridge.get()
                if route == '/attachment' and bridge.response.status_code < 400:
                    service.audit(user['storage_key'], '下载附件', targets)
            else:
                # Display text never grants permissions; only assignment can change the owner.
                if route in ('/save', '/ledger/save', '/oa/case/save'):
                    source = 'oa' if route == '/oa/case/save' else 'ledger'
                    cid = fields.get('oa_case_id' if source == 'oa' else 'id')
                    if cid:
                        row = service.case(source, cid)
                        fields['assignee'] = row['assignee']
                    else:
                        fields['assignee'] = user['username']
                before = {}
                with legacy.connect(service.shared) as db:
                    for source, table in [('ledger', 'cases'), ('oa', 'oa_cases')]:
                        before[source] = {row[0] for row in db.execute(f'SELECT id FROM {table}')}
                files = {}
                for key in request.files:
                    files[key] = [(item.filename.replace('\\', '/').split('/')[-1], item.read())
                                  for item in request.files.getlist(key)]
                for key in legacy.POST_DATE_FIELDS:
                    if fields.get(key):
                        dt.date.fromisoformat(fields[key])
                bridge.post(route, fields, files)
                success = bridge.response is not None and bridge.response.status_code < 400
                if success and mutating:
                    with legacy.connect(service.shared) as db:
                        for source, table in [('ledger', 'cases'), ('oa', 'oa_cases')]:
                            added = {row[0] for row in db.execute(f'SELECT id FROM {table}')} - before[source]
                            for cid in added:
                                db.execute(f'UPDATE {table} SET owner_key=?,assignee=? WHERE id=?',
                                           (user['storage_key'], user['username'], cid))
                                targets.append((source, cid))
                    service.bump(targets)
                    service.audit(user['storage_key'], route, targets)
                elif success and route.startswith('/export/'):
                    service.audit(user['storage_key'], route, targets)
            return bridge.response if bridge.response is not None else ('操作未完成', 500)
    return web


def current_user(service):
    user = service.accounts.user_for(session.get('token', ''))
    if not user:
        abort(403, '登录已失效，请重新登录。')
    g.user = user
    return user


def request_fields():
    data = request.args if request.method == 'GET' else request.form
    fields = data.to_dict()
    if 'case_ids' in data:
        fields['case_ids'] = data.getlist('case_ids')
    for key in ('view_department', 'view_rating', 'view_assignees', 'view_status', 'view_inventor', 'view_year'):
        if key in data:
            fields[key] = tuple(data.getlist(key))
    for key in ('document_ids','project_ids','entry_ids','research_ids'):
        if key in data:
            fields[key] = data.getlist(key)
    for key in data:
        if key == 'view_missing_attachment' or key.startswith('view_filter_custom_'):
            fields[key] = tuple(data.getlist(key))
    return fields


def require_versions(service, targets, fields):
    try:
        versions = json.loads(fields.get('_versions', '{}'))
    except (ValueError, TypeError):
        abort(409, '页面版本无效，请刷新后重试。')
    if not isinstance(versions, dict):
        abort(409, '页面版本无效，请刷新后重试。')
    for source, cid in targets:
        submitted = fields.get('_version') if len(targets) == 1 else None
        submitted = submitted or versions.get(f'{source}:{cid}')
        if str(submitted) != str(service.version(source, cid)):
            abort(409, '案件已被其他人更新或负责人已变化，请刷新后核对，再重新保存。')


class TeamHandler(legacy.Handler):
    """Reuse business handlers without instantiating the old HTTP server."""
    def __init__(self, service, user):
        self.server = service
        self.account = user
        self.command = request.method
        self.path = request.full_path.rstrip('?')
        if request.method=='GET' and request.path in ('/','/workspace','/workspace/folders') and 'display' not in request.args and session.get('reading_display'):
            self.path += ('&' if '?' in self.path else '?')+'display='+session['reading_display']
        self.headers = request.headers
        self.response = None
        self.private = request.path in PRIVATE_GET | PRIVATE_POST
        self.data_dir = service.private_data(user['storage_key']) if self.private else service.shared

    def configure_reading_context(self, db):
        if self.private:
            return
        db.execute('CREATE TEMP TABLE team_current_user(user_key TEXT)')
        db.execute('INSERT INTO team_current_user VALUES(?)', (self.account['storage_key'],))
        db.execute('''CREATE TEMP VIEW case_reading_comments AS SELECT case_id,body
            FROM team_reading_comments JOIN team_current_user USING(user_key)''')
        db.execute('''CREATE TEMP VIEW case_reading_stars AS SELECT case_id
            FROM team_reading_stars JOIN team_current_user USING(user_key)''')

    def reading_view(self, db, cases, *args):
        # The legacy bulk editor renders all visible cases in a single form.
        # Only editable cases may appear in that form; the normal reading view stays complete.
        editing = args[7]
        if editing:
            cases = [row for row in cases if self.server.can_edit(self.account, 'ledger', row['id'])]
        return super().reading_view(db, cases, *args)

    def start_reading_jobs(self):
        from extraction_worker import extract
        jobs = getattr(self,'reading_jobs',{})
        for cid, aid in jobs.items():
            with legacy.connect(self.data_dir) as db:
                row = db.execute('SELECT * FROM attachments WHERE id=? AND case_id=?', (aid,cid)).fetchone()
                if row:
                    data = extract(self.data_dir/'uploads'/row['stored'], row['name'])
                    legacy.case_reading.refresh(db,self.data_dir,row,True,data)
        self.reading_jobs = {}

    def session_token(self):
        return session.get('token', '')

    def send(self, data, mime='text/html; charset=utf-8', status=200, filename=None, *, length=None):
        if length is not None:
            data = data.read()
        self.response = Response(data, status=status, content_type=mime)
        if filename:
            from urllib.parse import quote
            self.response.headers['Content-Disposition'] = "attachment; filename*=UTF-8''"+quote(filename)

    def redirect(self, url, cookie=None):
        if not url.startswith('/') or url.startswith('//'):
            raise ValueError('无效跳转')
        self.response = redirect(url, code=303)

    def render_page(self, *args, **kwargs):
        document = super().render_page(*args, **kwargs)
        return adapt_page(self.server, self.account, document, self.private)


def adapt_page(service, user, document, private=False):
    soup = BeautifulSoup(document, 'html.parser')
    head = soup.head
    if head:
        head.append(soup.new_tag('link', rel='stylesheet', href='/team.css'))
    role = user['role']
    members = {row['storage_key']: row for row in service.accounts.members()}
    versions = {}
    with legacy.connect(service.shared) as db:
        for source, table in [('ledger', 'cases'), ('oa', 'oa_cases')]:
            versions.update({f'{source}:{row[0]}': row[1] for row in db.execute(f'SELECT id,row_version FROM {table}')})
    # Authorize every displayed form independently. Backend checks remain authoritative.
    for form in list(soup.find_all('form')):
        if form.get('method', 'get').lower() != 'post':
            continue
        action = form.get('action', request.path)
        # An unselected notice target is valid UI state. Offer only editable cases;
        # POST still resolves and authorizes the submitted target independently.
        target_select = form.find('select', attrs={'name': 'target'}) if action == '/oa/save' else None
        if target_select:
            for option in list(target_select.find_all('option')):
                value = option.get('value', '')
                if value:
                    try:
                        source, cid = legacy.oa_target(value)
                        editable = service.can_edit(user, source, cid)
                    except (ValueError, LookupError):
                        editable = False
                    if not editable:
                        option.decompose()
        fields = {}
        for control in form.find_all(['input', 'select', 'textarea']):
            if control.get('name'):
                if control.name == 'select':
                    selected = control.find('option', selected=True) or control.find('option')
                    fields[control['name']] = selected.get('value', selected.text) if selected else ''
                else:
                    fields[control['name']] = control.get('value', control.text)
        allowed = action == '/logout'
        if action != '/logout':
            try:
                authorize(service, user, action, 'POST', fields)
                allowed = True
            except (Denied, ValueError, LookupError, TypeError):
                # Selection forms choose cases client side; each selection is checked on submit.
                allowed = form.get('id') in ('case-selection','reading-selection') and role != 'reader'
                if action == '/oa/save' and target_select and role != 'reader':
                    allowed = any(option.get('value') for option in target_select.find_all('option'))
        if allowed:
            for name, value in [('_csrf', session['csrf']), ('_versions', json.dumps(versions))]:
                form.append(soup.new_tag('input', attrs={'type': 'hidden', 'name': name, 'value': value}))
            if action in ('/save', '/ledger/save', '/oa/case/save'):
                for control in form.find_all(['input', 'select'], attrs={'name': 'assignee'}):
                    control['readonly'] = ''
                    control['title'] = '负责人由主管或管理员分配'
        else:
            # Preserve readable field contents instead of displaying a disabled editing form.
            container = soup.new_tag('div', attrs={'class': 'team-readonly-fields'})
            if form.get('id'):
                for external in soup.find_all(['input', 'select', 'textarea', 'button'], attrs={'form': form['id']}):
                    value = external.get('value', external.text)
                    replacement = soup.new_tag('span')
                    replacement.string = value if external.name != 'button' else ''
                    external.replace_with(replacement)
            readable = action in ('/save', '/ledger/save', '/stage', '/memo/save', '/disclosure/save',
                                   '/comparison', '/oa/case/save', '/oa/save')
            for control in form.find_all(['input', 'textarea', 'select']) if readable else []:
                if control.get('type') in ('hidden', 'file', 'checkbox', 'radio', 'submit'):
                    continue
                name = control.get('aria-label') or control.get('name', '')
                label = control.find_parent('label')
                if label:
                    name = ''.join(label.find_all(string=True, recursive=False)).strip() or name
                if control.name == 'select':
                    option = control.find('option', selected=True) or control.find('option')
                    value = option.text if option else ''
                else:
                    value = control.get('value', control.text)
                if name and value.strip():
                    item = soup.new_tag('p')
                    item.string = f'{name}：{value}'
                    container.append(item)
            form.replace_with(container)
    for details in list(soup.find_all('details')):
        summary = details.find('summary', recursive=False)
        if summary and summary.get_text(strip=True) in ('上传文件', '新增对比文件') and not details.find('form'):
            details.decompose()
    for section in list(soup.find_all('section')):
        heading = section.find('h2', recursive=False)
        if heading and heading.get_text(strip=True) == '添加手动期限' and not section.find('form'):
            section.decompose()
    attachments = soup.find(id='attachments')
    if attachments and not attachments.find('form'):
        for paragraph in list(attachments.find_all('p', recursive=False)):
            if '每批可选多个文件' in paragraph.get_text():
                paragraph.decompose()
    # Suggestions come from this deployment's accounts and cases, never the source author's names.
    for control in soup.find_all('input', attrs={'name': 'assignee'}):
        owner_form = control.find_parent('form') or soup.find('form',id=control.get('form'))
        if not owner_form or owner_form.get('method','get').lower() != 'post':
            continue
        control['readonly'] = ''
        control['title'] = '负责人由主管或管理员分配'
    for field in ('assignee', 'department'):
        datalist = soup.find('datalist', id=field+'-suggestions')
        if datalist:
            datalist.clear()
            if field == 'assignee':
                values = [member['username'] for member in members.values() if member['active']]
            else:
                with legacy.connect(service.shared) as db:
                    values = [row[0] for row in db.execute("SELECT DISTINCT department FROM cases WHERE department!='' ORDER BY department")]
            for value in values:
                datalist.append(soup.new_tag('option', value=value))
    for button in list(soup.find_all(['button', 'input'])):
        if button.get('formaction'):
            action = button['formaction']
            if role == 'reader' or (action.startswith('/folders/') and role not in MANAGERS):
                button.decompose()
    # Other cases are never linked to raw downloads.
    for link in list(soup.find_all('a', href=True)):
        parsed = urlsplit(link['href'])
        path = parsed.path
        fields = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if path in ('/attachment','/reading/full'):
            try:
                authorize(service, user, path, 'GET', fields)
            except (Denied, ValueError, LookupError):
                link['href'] = '/preview?'+urlencode({'id': fields.get('id', '')})
                link['title'] = '在线预览（无原文件下载权限）'
            continue
        if path in ('', '#') or not path.startswith('/') or path in READ_PATHS | PRIVATE_GET:
            continue
        try:
            authorize(service, user, path, 'GET', fields)
        except (Denied, ValueError, LookupError):
            link.decompose()
    # Unowned ledger rows cannot be edited even when table editing is enabled.
    for row in soup.select('tr.ledger-editable'):
        checkbox = row.find('input', attrs={'name': 'case_ids'})
        if checkbox and not service.can_edit(user, 'ledger', checkbox.get('value', '0')):
            row['class'] = [value for value in row.get('class', []) if value != 'ledger-editable']
            for link in row.select('.ledger-edit-link'):
                link.decompose()
    if role == 'reader':
        for control in soup.select('input[name="case_ids"], #select-all-cases, .ledger-edit-toggle'):
            control.decompose()
    elif role == 'agent':
        for checkbox in soup.select('input[name="case_ids"]'):
            if not service.can_edit(user, 'ledger', checkbox.get('value', '0')):
                checkbox['disabled'] = ''
                checkbox['title'] = '其他人的案件仅可在线阅读'
    if role == 'agent':
        for link in soup.select('a[href="/export"], a[href="/export?with_files=1"]'):
            link.string = '导出本人案件 Excel 和申请文件' if 'with_files' in link['href'] else '导出本人案件 Excel'
    banner = soup.new_tag('aside', attrs={'class': 'team-banner'})
    banner.string = f'{ROLES[role]} · 全部案件可在线阅读；编辑、下载和导出按案件负责人授权。'
    current = None
    if request.path == '/case' and request.args.get('id'):
        current = ('ledger', int(request.args['id']))
    elif request.path == '/oa' and request.args.get('oa_case'):
        current = ('oa', int(request.args['oa_case']))
    if current:
        source, cid = current
        row = service.case(source, cid)
        if row:
            member = members.get(row['owner_key'])
            label = member['username'] if member else '尚未分配'
            status = '可编辑' if service.can_edit(user, source, cid) else '只读 · 仅在线查看'
            info = soup.new_tag('p')
            info.string = f'负责人：{label}　当前权限：{status}'
            banner.append(info)
            if role in MANAGERS:
                fragment = BeautifulSoup(render_template('team_assign.html', source=source, cid=cid,
                    owner=row['owner_key'], version=row['row_version'], members=members.values()), 'html.parser')
                banner.append(fragment)
    if soup.body:
        soup.body.insert(0, banner)
    nav = soup.select_one('.workspace-nav')
    if nav and role == 'admin':
        for url, text in [('/team/users', '账号管理'), ('/team/audit', '操作审计')]:
            link = soup.new_tag('a', href=url)
            link.string = text
            nav.append(link)
    return str(soup)
