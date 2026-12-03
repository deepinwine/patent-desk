import os

bind = os.environ.get('PATENT_DESK_BIND', '127.0.0.1:8000')
# Ownership writes and backups share a process lock. Do not raise this without
# changing the service/preview concurrency design and testing it.
workers = 1
worker_class = 'gthread'
threads = 4
timeout = 120
graceful_timeout = 120
keepalive = 5
limit_request_line = 4094
limit_request_fields = 64
limit_request_field_size = 8190
accesslog = '-'
# Do not log query strings containing business identifiers.
access_log_format = '%(h)s %(m)s %(U)s %(s)s %(L)s'
errorlog = '-'
capture_output = True
umask = 0o077
