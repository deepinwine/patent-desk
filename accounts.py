import hashlib
import hmac
import re
import secrets
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager


REMEMBER_SECONDS = 30 * 24 * 60 * 60
SESSION_SECONDS = 12 * 60 * 60
ITERATIONS = 600_000
ANSWER_LIMIT = 5
ANSWER_COOLDOWN = 15 * 60


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def password_hash(password, salt, iterations):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt, iterations)


def username_key(name):
    return unicodedata.normalize('NFKC', name.strip()).casefold()


class WrongPassword(ValueError):
    """The signed-in account's current password did not verify; count it as a failed login attempt."""


class AccountStore:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.database = directory / 'accounts.sqlite3'
        self.setup_code_path = directory / '首次设置码.txt'
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users(
                    storage_key TEXT PRIMARY KEY, username TEXT NOT NULL,
                    username_key TEXT NOT NULL UNIQUE, salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL, iterations INTEGER NOT NULL,
                    recovery_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions(
                    token_hash TEXT PRIMARY KEY, storage_key TEXT NOT NULL REFERENCES users,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account_questions(
                    storage_key TEXT PRIMARY KEY REFERENCES users,
                    question TEXT NOT NULL, salt BLOB NOT NULL, answer_hash BLOB NOT NULL,
                    failures INTEGER NOT NULL DEFAULT 0, locked_until INTEGER NOT NULL DEFAULT 0
                );
            """)
            db.execute('BEGIN IMMEDIATE')
            if not self.has_users(db) and not self.setup_code_path.exists():
                self.setup_code_path.write_text(secrets.token_urlsafe(24) + '\n', encoding='utf-8')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def has_users(db):
        return db.execute('SELECT 1 FROM users LIMIT 1').fetchone() is not None

    def needs_setup(self):
        with self.connect() as db:
            return not self.has_users(db)

    @staticmethod
    def credentials(password):
        if not 10 <= len(password) <= 256:
            raise ValueError('密码长度须为 10 至 256 个字符。')
        salt = secrets.token_bytes(16)
        return salt, password_hash(password, salt, ITERATIONS), ITERATIONS

    def create(self, name, password, setup_code=None, question='', answer=''):
        name = name.strip()
        key = username_key(name)
        if not 2 <= len(key) <= 40 or not re.fullmatch(r'[\w.\-]+', key):
            raise ValueError('账户名须为 2 至 40 个字符，可用汉字、字母、数字、下划线、点和短横线。')
        question = question.strip()
        answer = username_key(answer)
        if bool(question) != bool(answer) or len(question) > 100 or len(answer) > 256:
            raise ValueError('请同时填写找回密码的问题和答案，或将两项都留空。')
        answer_salt = secrets.token_bytes(16) if question else b''
        answer_digest = password_hash(answer, answer_salt, ITERATIONS) if question else b''
        salt, digest, iterations = self.credentials(password)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            first = not self.has_users(db)
            if first:
                expected = self.setup_code_path.read_text(encoding='utf-8').strip()
                if setup_code is None or not hmac.compare_digest(token_hash(setup_code.strip()), token_hash(expected)):
                    raise ValueError('首次设置码有误，请核对后重试。')
            elif setup_code is not None:
                raise ValueError('首次设置已完成，请登录。')
            storage_key = 'legacy' if first else uuid.uuid4().hex
            result = db.execute('INSERT OR IGNORE INTO users VALUES(?,?,?,?,?,?,?)',
                                (storage_key, name, key, salt, digest, iterations, ''))
            if not result.rowcount:
                raise ValueError('该账户名已使用。')
            if question:
                db.execute('INSERT INTO account_questions(storage_key,question,salt,answer_hash) VALUES(?,?,?,?)',
                           (storage_key, question, answer_salt, answer_digest))
        if first:
            try:
                self.setup_code_path.unlink(missing_ok=True)
            except OSError:
                pass  # The setup code is already invalid after the first account is committed.
        return storage_key

    def authenticate(self, name, password, remember):
        if not 10 <= len(password) <= 256:
            raise ValueError('账户名或密码有误。')
        with self.connect() as db:
            user = db.execute('SELECT * FROM users WHERE username_key=?', (username_key(name),)).fetchone()
            salt = user['salt'] if user else bytes(16)
            iterations = user['iterations'] if user else ITERATIONS
            digest = password_hash(password, salt, iterations)
            if not user or not hmac.compare_digest(digest, user['password_hash']):
                raise ValueError('账户名或密码有误。')
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT password_hash FROM users WHERE storage_key=?', (user['storage_key'],)).fetchone()
            if not hmac.compare_digest(current[0], digest):
                raise ValueError('账户名或密码有误。')
            token = secrets.token_urlsafe(32)
            now = int(time.time())
            db.execute('DELETE FROM sessions WHERE expires_at<=?', (now,))
            db.execute('INSERT INTO sessions VALUES(?,?,?)',
                       (token_hash(token), user['storage_key'], now + (REMEMBER_SECONDS if remember else SESSION_SECONDS)))
        return token

    def user_for(self, token):
        if not token:
            return None
        with self.connect() as db:
            return db.execute('''SELECT users.storage_key, users.username FROM sessions JOIN users USING(storage_key)
                                 WHERE token_hash=? AND expires_at>?''', (token_hash(token), int(time.time()))).fetchone()

    def sign_out(self, token):
        if token:
            with self.connect() as db:
                db.execute('DELETE FROM sessions WHERE token_hash=?', (token_hash(token),))

    def recovery_question(self, name):
        with self.connect() as db:
            row = db.execute('SELECT question FROM account_questions JOIN users USING(storage_key) WHERE username_key=?',
                             (username_key(name),)).fetchone()
            return row['question'] if row else ''

    def reset_with_answer(self, name, answer, password):
        answer = username_key(answer)
        salt, digest, iterations = self.credentials(password)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT q.* FROM account_questions q JOIN users USING(storage_key) WHERE username_key=?',
                             (username_key(name),)).fetchone()
            if not row:
                raise ValueError('该账户未设置找回问题。')
            now = int(time.time())
            if row['locked_until'] > now:
                raise ValueError('尝试次数过多，请 15 分钟后再试，或在本机重设密码。')
            matched = 0 < len(answer) <= 256 and hmac.compare_digest(
                password_hash(answer, row['salt'], ITERATIONS), row['answer_hash'])
            if matched:
                self.update_password(db, row['storage_key'], salt, digest, iterations)
            else:
                failures = (0 if row['locked_until'] else row['failures']) + 1
                locked_until = now + ANSWER_COOLDOWN if failures >= ANSWER_LIMIT else 0
                db.execute('UPDATE account_questions SET failures=?, locked_until=? WHERE storage_key=?',
                           (failures, locked_until, row['storage_key']))
        if not matched:
            raise ValueError('答案有误，请重试。')

    @staticmethod
    def update_password(db, storage_key, salt, digest, iterations):
        db.execute("UPDATE users SET salt=?, password_hash=?, iterations=?, recovery_hash='' WHERE storage_key=?",
                   (salt, digest, iterations, storage_key))
        db.execute('DELETE FROM sessions WHERE storage_key=?', (storage_key,))
        db.execute('UPDATE account_questions SET failures=0, locked_until=0 WHERE storage_key=?', (storage_key,))

    def reset_local_password(self, name, password):
        salt, digest, iterations = self.credentials(password)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            user = db.execute('SELECT storage_key FROM users WHERE username_key=?',
                              (username_key(name),)).fetchone()
            if not user:
                raise ValueError('账户不存在。')
            self.update_password(db, user['storage_key'], salt, digest, iterations)

    def change_password(self, token, current, new):
        """Signed-in password change: every session is dropped, then this browser gets a new one."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT u.storage_key,u.salt,u.iterations,u.password_hash,s.expires_at FROM sessions s
                                JOIN users u USING(storage_key) WHERE token_hash=?''', (token_hash(token),)).fetchone()
            if not row:
                raise LookupError('登录已失效，请重新登录。')
            # One hash per attempt, like /login: the new password is only hashed once this one verifies.
            if not hmac.compare_digest(password_hash(current, row['salt'], row['iterations']), row['password_hash']):
                raise WrongPassword('当前密码不正确。')
            if new == current:
                raise ValueError('新密码不能与当前密码相同。')
            salt, digest, iterations = self.credentials(new)
            self.update_password(db, row['storage_key'], salt, digest, iterations)
            now = int(time.time())
            # Only a "stay signed in" session outlives the ordinary session length.
            remember = row['expires_at'] - now > SESSION_SECONDS
            token = secrets.token_urlsafe(32)
            db.execute('INSERT INTO sessions VALUES(?,?,?)',
                       (token_hash(token), row['storage_key'], now + (REMEMBER_SECONDS if remember else SESSION_SECONDS)))
        return token
