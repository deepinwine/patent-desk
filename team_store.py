"""Shared case ownership, account roles and audit storage for the server edition."""
import datetime as dt
import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import app as legacy
from accounts import AccountStore, username_key

ROLES = {'admin': '系统管理员', 'manager': '业务主管', 'agent': '经办人', 'reader': '只读人员'}
MANAGERS = frozenset(('admin', 'manager'))


class TeamAccounts(AccountStore):
    def __init__(self, directory):
        super().__init__(directory)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS team_profiles(
                    storage_key TEXT PRIMARY KEY REFERENCES users(storage_key),
                    role TEXT NOT NULL CHECK(role IN ('admin','manager','agent','reader')),
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)));
                CREATE TABLE IF NOT EXISTS login_attempts(
                    bucket TEXT PRIMARY KEY, failures INTEGER NOT NULL, started INTEGER NOT NULL);
            ''')
            if db.execute('SELECT 1 FROM users WHERE storage_key NOT IN (SELECT storage_key FROM team_profiles)').fetchone():
                raise RuntimeError('检测到旧版独立账户，请使用空数据目录启动协作版；旧账户需单独迁移。')

    def create(self, name, password, setup_code=None, question='', answer=''):
        if setup_code is None or not self.needs_setup():
            raise ValueError('公开注册已关闭，请由管理员创建账户。')
        key = super().create(name, password, setup_code)
        with self.connect() as db:
            db.execute('INSERT INTO team_profiles VALUES(?,?,1)', (key, 'admin'))
        return key

    def create_member(self, name, password, role):
        if role not in ROLES or self.needs_setup():
            raise ValueError('请选择有效角色，并先完成管理员设置。')
        key = super().create(name, password)
        with self.connect() as db:
            db.execute('INSERT INTO team_profiles VALUES(?,?,1)', (key, role))
        return key

    def user_for(self, token):
        account = super().user_for(token)
        if not account:
            return None
        return self.member(account['storage_key'], active_only=True)

    def member(self, key, active_only=False):
        with self.connect() as db:
            return db.execute('''SELECT u.storage_key,u.username,p.role,p.active FROM users u
                JOIN team_profiles p USING(storage_key) WHERE u.storage_key=?'''
                + (' AND p.active=1' if active_only else ''), (key,)).fetchone()

    def members(self):
        with self.connect() as db:
            return db.execute('''SELECT u.storage_key,u.username,p.role,p.active FROM users u
                JOIN team_profiles p USING(storage_key) ORDER BY u.username''').fetchall()

    def update_member(self, key, role, active):
        if role not in ROLES:
            raise ValueError('无效角色')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM team_profiles WHERE storage_key=?', (key,)).fetchone()
            if not old:
                raise ValueError('账户不存在')
            if old['role'] == 'admin' and old['active'] and (role != 'admin' or not active):
                count = db.execute("SELECT count(*) FROM team_profiles WHERE role='admin' AND active=1").fetchone()[0]
                if count <= 1:
                    raise ValueError('必须保留至少一个启用的系统管理员。')
            db.execute('UPDATE team_profiles SET role=?,active=? WHERE storage_key=?', (role, int(active), key))
            db.execute('DELETE FROM sessions WHERE storage_key=?', (key,))

    @staticmethod
    def login_buckets(name, address):
        return [hashlib.sha256(value.encode()).hexdigest()
                for value in ('ip:'+address, 'user:'+username_key(name))]

    def throttled(self, name, address):
        now = int(time.time())
        with self.connect() as db:
            db.execute('DELETE FROM login_attempts WHERE started<?', (now - 900,))
            for bucket in self.login_buckets(name, address):
                row = db.execute('SELECT failures FROM login_attempts WHERE bucket=?', (bucket,)).fetchone()
                if row and row[0] >= 10:
                    return True
        return False

    def login_failed(self, name, address):
        with self.connect() as db:
            for bucket in self.login_buckets(name, address):
                db.execute('''INSERT INTO login_attempts VALUES(?,1,?) ON CONFLICT(bucket)
                    DO UPDATE SET failures=failures+1''', (bucket, int(time.time())))


class TeamService:
    def __init__(self, root):
        self.data_root = Path(root).resolve()
        self.data_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.RLock()
        self.shared = self.data_root / 'shared'
        # Refuse silent conversion of isolated local databases.
        if (self.data_root / 'patents.sqlite3').exists():
            raise RuntimeError('数据目录包含旧版台账，请先迁移，或为协作版指定新的空目录。')
        with self.lock():
            self.accounts = TeamAccounts(self.data_root / '.accounts')
            legacy.init(self.shared)
            with legacy.connect(self.shared) as db:
                for table in ('cases', 'oa_cases'):
                    columns = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
                    if 'owner_key' not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN owner_key TEXT NOT NULL DEFAULT ''")
                    if 'row_version' not in columns:
                        db.execute(f'ALTER TABLE {table} ADD COLUMN row_version INTEGER NOT NULL DEFAULT 1')
                db.execute('''CREATE TABLE IF NOT EXISTS team_audit(
                    id INTEGER PRIMARY KEY, created TEXT NOT NULL, actor_key TEXT NOT NULL,
                    actor_name TEXT NOT NULL, action TEXT NOT NULL, targets TEXT NOT NULL)''')
                db.execute('''CREATE TABLE IF NOT EXISTS team_reading_comments(
                    user_key TEXT NOT NULL, case_id INTEGER NOT NULL REFERENCES cases(id),
                    body TEXT NOT NULL, PRIMARY KEY(user_key,case_id))''')
                db.execute('''CREATE TABLE IF NOT EXISTS team_reading_stars(
                    user_key TEXT NOT NULL, case_id INTEGER NOT NULL REFERENCES cases(id),
                    PRIMARY KEY(user_key,case_id))''')
            self.ready_data = set()

    @contextmanager
    def lock(self):
        """Same lock order for web requests and the backup CLI; one server worker."""
        with self._lock, legacy.MUTATION_LOCK:
            handle = (self.data_root / '.team.lock').open('a+b')
            try:
                if os.name != 'nt':
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX)
                yield
            finally:
                if os.name != 'nt':
                    fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()

    def private_data(self, key):
        directory = self.data_root / 'personal' / key
        if directory not in self.ready_data:
            legacy.init(directory)
            self.ready_data.add(directory)
        return directory

    @staticmethod
    def table(source):
        if source not in ('ledger', 'oa'):
            raise ValueError('案件来源无效')
        return 'cases' if source == 'ledger' else 'oa_cases'

    def case(self, source, cid):
        with legacy.connect(self.shared) as db:
            return db.execute(f'SELECT * FROM {self.table(source)} WHERE id=?', (int(cid),)).fetchone()

    def version(self, source, cid):
        row = self.case(source, cid)
        if not row:
            raise LookupError('案件不存在')
        return row['row_version']

    def can_edit(self, user, source, cid):
        row = self.case(source, cid)
        return bool(row and (user['role'] in MANAGERS or
                    (user['role'] == 'agent' and row['owner_key'] == user['storage_key'])))

    def assign(self, source, cid, owner, actor):
        member = self.accounts.member(owner, active_only=True)
        if not member or member['role'] == 'reader':
            raise ValueError('负责人须为启用的管理员、主管或经办人账号。')
        with legacy.connect(self.shared) as db:
            changed = db.execute(f'''UPDATE {self.table(source)} SET owner_key=?,assignee=?,
                row_version=row_version+1 WHERE id=?''', (owner, member['username'], int(cid)))
            if not changed.rowcount:
                raise LookupError('案件不存在')
        self.audit(actor, '分配负责人', [(source, int(cid), owner)])

    def audit(self, actor, action, targets):
        member = self.accounts.member(actor)
        with legacy.connect(self.shared) as db:
            db.execute('INSERT INTO team_audit(created,actor_key,actor_name,action,targets) VALUES(?,?,?,?,?)',
                       (dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), actor,
                        member['username'] if member else actor, action,
                        json.dumps(targets, ensure_ascii=False)))

    def bump(self, targets):
        with legacy.connect(self.shared) as db:
            for source, cid in set(targets):
                db.execute(f'UPDATE {self.table(source)} SET row_version=row_version+1 WHERE id=?', (cid,))
