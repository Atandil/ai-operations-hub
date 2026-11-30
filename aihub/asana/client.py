"""Asana and Coordinator HTTP clients."""
import copy
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .common import (AdapterError, ASANA_API,
                     STORY_FIELDS,
                     TASK_FIELDS)


def _json_request(url, token, method='GET', body=None, timeout=60):
    headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/json'}
    data = None
    if body is not None:
        data, headers['Content-Type'] = json.dumps(body).encode(), 'application/json'
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b'null')
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read() or b'null')
        except ValueError:
            return error.code, None
    except (urllib.error.URLError, OSError) as error:
        raise AdapterError(f'{urllib.parse.urlsplit(url).netloc} unreachable: {error.__class__.__name__}') from None


class Asana:
    """Minimal Asana REST client (personal access token)."""

    def __init__(self, token, base=ASANA_API):
        self.token, self.base = token, base.rstrip('/')
        # Per-process request counts and latency, reported once per poll (additive, no extra requests).
        self.stats = {'requests': 0, 'reads': 0, 'writes': 0, 'errors': 0, 'seconds': 0.0, 'cache_hits': 0}
        # Execution-scoped read cache: identical GETs within one poll are served once; any write drops it.
        self._reads = {}

    def _call(self, method, path, params=None, body=None, *, fresh=False):
        url = self.base + path + ('?' + urllib.parse.urlencode(params) if params else '')
        if method == 'GET' and not fresh and url in self._reads:
            self.stats['cache_hits'] += 1
            return copy.deepcopy(self._reads[url])
        if method != 'GET':
            self._reads.clear()
        started = time.monotonic()
        status, reply = _json_request(url, self.token, method, body)
        self.stats['requests'] += 1
        self.stats['reads' if method == 'GET' else 'writes'] += 1
        self.stats['seconds'] = round(self.stats['seconds'] + time.monotonic() - started, 3)
        if status >= 400:
            self.stats['errors'] += 1
            errors = (reply or {}).get('errors') or [{}]
            raise AdapterError(f'Asana {method} {path}: HTTP {status} {errors[0].get("message", "")}'[:300])
        if method == 'GET':
            self._reads[url] = copy.deepcopy(reply)
        return reply

    def get_all(self, path, **params):
        params.setdefault('limit', 100)
        items, offset = [], None
        while True:
            reply = self._call('GET', path, {**params, **({'offset': offset} if offset else {})})
            items += reply.get('data') or []
            offset = ((reply.get('next_page') or {}).get('offset'))
            if not offset:
                return items

    def get(self, path, **params):
        return self._call('GET', path, params)['data']

    def sections(self, project):
        return self.get_all(f'/projects/{project}/sections', opt_fields='name')

    def section_tasks(self, section, fields='name'):
        return self.get_all(f'/sections/{section}/tasks', opt_fields=fields)

    def stories(self, task):
        return self.get_all(f'/tasks/{task}/stories', opt_fields=STORY_FIELDS)

    def task(self, task, *, fresh=False):
        return self._call('GET', f'/tasks/{task}', {'opt_fields': TASK_FIELDS}, fresh=fresh)['data']

    def me(self):
        return self.get('/users/me', opt_fields='gid')

    def complete(self, task):
        self._call('PUT', f'/tasks/{task}', body={'data': {'completed': True}})

    def subtasks(self, task):
        return self.get_all(f'/tasks/{task}/subtasks', opt_fields='gid,notes')

    def create_follow_up(self, parent, project, section, key, name, notes):
        """One requested follow-up task (subtask of the requester), created in Planning, never Ready."""
        item = self._call('POST', '/tasks', body={'data': {
            'name': name[:240], 'parent': parent, 'projects': [project], 'notes': f'{key}\n{notes}'}})['data']
        self.move(item['gid'], section)
        return item['gid']

    def set_notes(self, task, notes):
        self._call('PUT', f'/tasks/{task}', body={'data': {'notes': notes}})

    def attachments(self, task):
        return self.get_all('/attachments', parent=task, opt_fields='name')

    def comment(self, task, text):
        self._call('POST', f'/tasks/{task}/stories', body={'data': {'text': text}})

    def move(self, task, section):
        self._call('POST', f'/sections/{section}/addTask', body={'data': {'task': task}})

    def attach(self, task, name, content, media_type):
        boundary = uuid.uuid4().hex
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="parent"\r\n\r\n{task}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                f'Content-Type: {media_type}\r\n\r\n').encode() + content + f'\r\n--{boundary}--\r\n'.encode()
        request = urllib.request.Request(self.base + '/attachments', data=body, method='POST', headers={
            'Authorization': f'Bearer {self.token}', 'Accept': 'application/json',
            'Content-Type': f'multipart/form-data; boundary={boundary}'})
        try:
            with urllib.request.urlopen(request, timeout=120):
                return
        except urllib.error.HTTPError as error:
            raise AdapterError(f'Asana attachment upload: HTTP {error.code}') from None
        except (urllib.error.URLError, OSError) as error:
            raise AdapterError(f'Asana unreachable: {error.__class__.__name__}') from None


class Hub:
    """Coordinator HQ API client (HQ token)."""

    def __init__(self, url, token, allow_http=False):
        if not (url.startswith('https://') or allow_http):
            raise AdapterError('Coordinator URL must use HTTPS.')
        self.url, self.token = url.rstrip('/'), token

    def call(self, method, path, body=None):
        return _json_request(self.url + path, self.token, method, body)
