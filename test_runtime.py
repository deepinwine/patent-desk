"""Real Gunicorn/HTTP smoke test with production cookie and proxy settings."""
import http.client
import os
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

from bs4 import BeautifulSoup


class RuntimeTest(unittest.TestCase):
    def test_production_entrypoint(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
            reservation.close()
            environment = dict(os.environ, PATENT_DESK_DATA=directory,
                PATENT_DESK_SECRET='runtime-test-secret-with-at-least-32-characters',
                PATENT_DESK_PRODUCTION='1', PATENT_DESK_TRUST_PROXY='1',
                PATENT_DESK_HOSTS='patent.test,127.0.0.1', PATENT_DESK_BIND=f'127.0.0.1:{port}')
            executable = Path(__file__).parent / '.venv' / 'bin' / 'gunicorn'
            command = [str(executable)] if executable.exists() else ['gunicorn']
            with tempfile.TemporaryFile() as log:
                process = subprocess.Popen(command+['--config', 'gunicorn.conf.py', 'wsgi:application'],
                    cwd=Path(__file__).parent, env=environment, stdout=log, stderr=log)
                try:
                    for _ in range(100):
                        if process.poll() is not None:
                            log.seek(0)
                            self.fail(log.read().decode())
                        try:
                            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                            connection.request('GET', '/healthz')
                            response = connection.getresponse()
                            response.read()
                            connection.close()
                            if response.status == 200:
                                break
                        except OSError:
                            time.sleep(.1)
                    else:
                        self.fail('Gunicorn did not become ready')
                    headers = {'Host': 'patent.test', 'X-Forwarded-Proto': 'https'}
                    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
                    connection.request('GET', '/setup', headers=headers)
                    response = connection.getresponse()
                    cookie = response.getheader('Set-Cookie')
                    self.assertIn('Secure', cookie)
                    self.assertIn('HttpOnly', cookie)
                    self.assertIn('Strict-Transport-Security', dict(response.getheaders()))
                    soup = BeautifulSoup(response.read(), 'html.parser')
                    csrf = soup.find('input', attrs={'name': '_csrf'})['value']
                    code = (Path(directory)/'.accounts'/'首次设置码.txt').read_text().strip()
                    headers.update(Cookie=cookie.split(';')[0], Origin='https://patent.test',
                                   **{'Content-Type': 'application/x-www-form-urlencoded'})
                    fields = dict(_csrf=csrf, setup_code=code, username='运行管理员',
                                  password='runtime-password', confirm_password='runtime-password')
                    connection.request('POST', '/setup', body=urlencode(fields), headers=headers)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 303, response.read())
                    headers['Cookie'] = response.getheader('Set-Cookie').split(';')[0]
                    response.read()
                    connection.request('GET', '/', headers=headers)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn('账号管理', response.read().decode())
                    connection.request('GET', '/', headers={'Host': 'untrusted.example'})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 400)
                    response.read()
                    connection.close()
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


if __name__ == '__main__':
    unittest.main()
