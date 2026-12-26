"""Google Drive sync for ZeroWriter.

Keeps the documents in the data folder in step with a "ZeroWriter" folder in
the connected Google Drive. Each document is stored there as a Google Doc, so
it can be read and edited in Google Docs on a phone or computer; edits made
there come back to the device as plain text.

Sign-in uses Google's flow for devices without a browser: the device shows a
short code, and the person enters it at google.com/device on any phone or
computer. The device only asks for the drive.file permission, so it can only
see and change files it created itself, nothing else in the Drive.

Nothing is ever deleted:
  - A document archived on the device is moved to ZeroWriter/Archive in Drive.
  - A document changed both on the device and in Drive keeps the device's
    version, and the Drive version is saved on the device as a separate
    document, "Name (from Drive)".
  - A document removed from Drive is uploaded again from the device.

Files (config folder, which git ignores):
  google_client.json  the sign-in ID from Google Cloud ("TVs and Limited Input")
  google_token.json   the connected account's sign-in (written here)
  google_sync.json    which Drive file each document is

Standard library only.
"""
import base64
import hashlib
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

SCOPES = 'openid email https://www.googleapis.com/auth/drive.file'
DEVICE_CODE_URL = 'https://oauth2.googleapis.com/device/code'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
REVOKE_URL = 'https://oauth2.googleapis.com/revoke'
FILES_URL = 'https://www.googleapis.com/drive/v3/files'
UPLOAD_URL = 'https://www.googleapis.com/upload/drive/v3/files'
FOLDER_MIME = 'application/vnd.google-apps.folder'
DOC_MIME = 'application/vnd.google-apps.document'
FOLDER_NAME = 'ZeroWriter'
ARCHIVE_NAME = 'Archive'
SYNC_EVERY = 10 * 60          # seconds between background syncs
RETRY_OFFLINE = 60            # seconds between tries while there's no internet
SAVE_DELAY = 5                # seconds after a save before syncing it


class DriveError(Exception):
    pass


class Offline(DriveError):
    """No internet connection (or Google couldn't be reached)."""


class SignedOut(DriveError):
    """The sign-in was removed (e.g. in the Google account's settings)."""


def http_request(method, url, data=None, headers=None, timeout=30):
    """Make a request; return (status, body bytes). Raises Offline."""
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        raise Offline(str(e))


def _json(body):
    try:
        return json.loads(body.decode('utf-8') or '{}')
    except ValueError:
        return {}


def _write_json(path, data):
    # Atomic, and readable only by this user (it holds a sign-in)
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def drive_text_to_local(text):
    # Google Docs exports plain text with a byte-order mark and \r\n
    text = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    return text if text.endswith('\n') or not text else text + '\n'


class GoogleDrive:
    def __init__(self, config_dir, data_dir, archive_dir, request=http_request,
                 file_lock=None, on_status=None, on_remote_change=None):
        """
        on_status():        called (from the sync thread) whenever status() changes.
        on_remote_change(name, text) -> bool:
                            called before replacing a document with its version
                            from Drive, with file_lock held. Return False to keep
                            the device's file (the Drive version is then saved as
                            a separate document). Used for the open document.
        """
        self.config_dir = config_dir
        self.data_dir = data_dir
        self.archive_dir = archive_dir
        self.request = request
        self.file_lock = file_lock or threading.RLock()
        self.on_status = on_status or (lambda: None)
        self.on_remote_change = on_remote_change or (lambda name, text: True)
        self.client_path = os.path.join(config_dir, 'google_client.json')
        self.token_path = os.path.join(config_dir, 'google_token.json')
        self.state_path = os.path.join(config_dir, 'google_sync.json')
        self.client = self._load_client()
        self.token = _read_json(self.token_path) or {}
        self.state = self._load_state()
        self.lock = threading.RLock()          # guards token and state
        self.sync_lock = threading.Lock()      # one sync at a time
        self._status = {'state': 'idle', 'last_sync': self.state.get('last_sync'), 'error': None}
        self.signin = None                     # {'state', 'user_code', ...} while connecting
        self._signin_cancel = None
        self._wake = threading.Event()
        self._sync_at = None
        self._worker = None
        self.lost_signin = False               # Google refused the saved sign-in

    # ---- setup ----

    def _load_client(self):
        data = _read_json(self.client_path) or {}
        client = data.get('installed') or data.get('web') or data
        if client.get('client_id') and client.get('client_secret'):
            return client
        return None

    def _load_state(self):
        state = _read_json(self.state_path) or {}
        state.setdefault('docs', {})
        state.setdefault('to_archive', [])
        return state

    def available(self):
        """True if this device has a sign-in ID (google_client.json)."""
        return self.client is not None

    def connected(self):
        return bool(self.token.get('refresh_token'))

    def email(self):
        return self.token.get('email')

    def status(self):
        s = dict(self._status)
        if not self.available():
            s['state'] = 'unavailable'
        elif not self.connected():
            s['state'] = 'signed_out' if s['state'] == 'signed_out' else 'off'
        return s

    def _set_status(self, **changes):
        self._status.update(changes)
        try:
            self.on_status()
        except Exception as e:
            print("drive status callback failed:", e)

    def _save_token(self):
        _write_json(self.token_path, self.token)

    def _save_state(self):
        _write_json(self.state_path, self.state)

    # ---- sign-in (device flow) ----

    def start_sign_in(self, on_update):
        """Get a code and wait for the person to enter it, on a thread.

        on_update(info) is called with info['state'] one of: 'requesting',
        'code' (with user_code, verification_url, expires_at), 'connected',
        'offline', 'denied', 'expired', 'error'.
        """
        self.cancel_sign_in()
        cancel = threading.Event()
        self._signin_cancel = cancel

        def update(**info):
            if not cancel.is_set():
                self.signin = info
                on_update(info)

        def run():
            try:
                update(state='requesting')
                status, body = self.request('POST', DEVICE_CODE_URL, urllib.parse.urlencode({
                    'client_id': self.client['client_id'], 'scope': SCOPES}).encode(),
                    {'Content-Type': 'application/x-www-form-urlencoded'})
                code = _json(body)
                if status != 200 or 'device_code' not in code:
                    print("device code request failed:", status, body[:300])
                    update(state='error')
                    return
                expires_at = time.time() + int(code.get('expires_in', 1800))
                interval = float(code.get('interval', 5))
                update(state='code', user_code=code['user_code'],
                       verification_url=code.get('verification_url', 'https://www.google.com/device'),
                       expires_at=expires_at)
                while not cancel.wait(interval):
                    if time.time() > expires_at:
                        update(state='expired')
                        return
                    status, body = self.request('POST', TOKEN_URL, urllib.parse.urlencode({
                        'client_id': self.client['client_id'],
                        'client_secret': self.client['client_secret'],
                        'device_code': code['device_code'],
                        'grant_type': 'urn:ietf:params:oauth:grant-type:device_code'}).encode(),
                        {'Content-Type': 'application/x-www-form-urlencoded'})
                    reply = _json(body)
                    if status == 200 and reply.get('refresh_token'):
                        if cancel.is_set():
                            return
                        with self.lock:
                            self.token = {
                                'refresh_token': reply['refresh_token'],
                                'access_token': reply.get('access_token'),
                                'expires_at': time.time() + int(reply.get('expires_in', 3600)) - 60,
                                'email': self._email_from_id_token(reply.get('id_token')),
                            }
                            self.state = self._load_state() if self._same_account() else \
                                {'docs': {}, 'to_archive': []}
                            self._save_token()
                            self._save_state()
                        self.lost_signin = False
                        self._set_status(state='idle', error=None)
                        update(state='connected', email=self.token['email'])
                        self.request_sync(0)
                        return
                    error = reply.get('error')
                    if error == 'authorization_pending':
                        continue
                    if error == 'slow_down':
                        interval += 5
                        continue
                    if error == 'access_denied':
                        update(state='denied')
                    elif error == 'expired_token':
                        update(state='expired')
                    else:
                        print("sign-in failed:", status, body[:300])
                        update(state='error')
                    return
            except Offline:
                update(state='offline')
            except Exception as e:
                print("sign-in failed:", e)
                update(state='error')

        threading.Thread(target=run, name='drive-signin', daemon=True).start()

    def cancel_sign_in(self):
        if self._signin_cancel:
            self._signin_cancel.set()
        self._signin_cancel = None
        self.signin = None

    def _same_account(self):
        # Reconnecting the same account keeps the record of which Drive file
        # each document is; a different account starts fresh.
        return self.state.get('email') in (None, self.token.get('email'))

    @staticmethod
    def _email_from_id_token(id_token):
        # The id_token comes straight from Google over HTTPS; only its payload is read
        try:
            payload = id_token.split('.')[1]
            payload += '=' * (-len(payload) % 4)
            return json.loads(base64.urlsafe_b64decode(payload)).get('email')
        except Exception:
            return None

    def disconnect(self):
        """Forget the account here and ask Google to cancel the sign-in.
        Documents stay on the device and in Drive."""
        self.cancel_sign_in()
        self.lost_signin = False
        with self.lock:
            token = self.token.get('refresh_token')
            self.token = {}
            self.state = {'docs': {}, 'to_archive': []}
            for path in (self.token_path, self.state_path):
                if os.path.exists(path):
                    os.remove(path)
        self._set_status(state='idle', error=None, last_sync=None)
        if token:
            def revoke():
                try:
                    self.request('POST', REVOKE_URL, urllib.parse.urlencode({'token': token}).encode(),
                                 {'Content-Type': 'application/x-www-form-urlencoded'}, timeout=10)
                except Offline:
                    pass   # signed out here anyway; Google also expires unused sign-ins
            self.revoker = threading.Thread(target=revoke, name='drive-revoke', daemon=True)
            self.revoker.start()

    # ---- API calls ----

    def _access_token(self):
        with self.lock:
            if not self.connected():
                raise SignedOut()
            if self.token.get('access_token') and time.time() < self.token.get('expires_at', 0):
                return self.token['access_token']
            status, body = self.request('POST', TOKEN_URL, urllib.parse.urlencode({
                'client_id': self.client['client_id'],
                'client_secret': self.client['client_secret'],
                'refresh_token': self.token['refresh_token'],
                'grant_type': 'refresh_token'}).encode(),
                {'Content-Type': 'application/x-www-form-urlencoded'})
            reply = _json(body)
            if status == 200 and reply.get('access_token'):
                self.token['access_token'] = reply['access_token']
                self.token['expires_at'] = time.time() + int(reply.get('expires_in', 3600)) - 60
                self._save_token()
                return self.token['access_token']
            if reply.get('error') in ('invalid_grant', 'unauthorized_client', 'invalid_client'):
                # Access was removed in the Google account, or the sign-in expired
                self.lost_signin = True
                self.token = {}
                if os.path.exists(self.token_path):
                    os.remove(self.token_path)
                raise SignedOut()
            raise DriveError("token refresh failed: %s %s" % (status, body[:200]))

    def api(self, method, url, params=None, body=None, content_type='application/json', ok=(200,)):
        """Call the Drive API. Returns (status, body bytes)."""
        if params:
            url += '?' + urllib.parse.urlencode(params)
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        for attempt in (1, 2):
            headers = {'Authorization': 'Bearer ' + self._access_token()}
            if body is not None:
                headers['Content-Type'] = content_type
            status, data = self.request(method, url, body, headers)
            if status == 401 and attempt == 1:
                with self.lock:
                    self.token['access_token'] = None     # expired early: refresh and retry
                continue
            if status in ok:
                return status, data
            raise DriveError("%s %s -> %s %s" % (method, url.split('?')[0], status, data[:300]))

    def _get_meta(self, file_id):
        # File details, or None if it's gone (deleted, or in the Drive trash)
        status, data = self.api('GET', FILES_URL + '/' + file_id,
                                {'fields': 'id,name,modifiedTime,trashed,parents'}, ok=(200, 404))
        meta = _json(data)
        if status == 404 or meta.get('trashed'):
            return None
        return meta

    def _create_folder(self, name, parent=None):
        meta = {'name': name, 'mimeType': FOLDER_MIME}
        if parent:
            meta['parents'] = [parent]
        _, data = self.api('POST', FILES_URL, {'fields': 'id'}, meta)
        return _json(data)['id']

    def _folder(self):
        with self.lock:
            folder = self.state.get('folder_id')
        if folder and self._get_meta(folder):
            return folder
        folder = self._create_folder(FOLDER_NAME)
        with self.lock:
            self.state['folder_id'] = folder
            self.state.pop('archive_id', None)
            self._save_state()
        return folder

    def _archive_folder(self, folder):
        with self.lock:
            archive = self.state.get('archive_id')
        if archive and self._get_meta(archive):
            return archive
        archive = self._create_folder(ARCHIVE_NAME, folder)
        with self.lock:
            self.state['archive_id'] = archive
            self._save_state()
        return archive

    def _upload_new(self, title, text, folder):
        boundary = 'zerowriter-' + uuid.uuid4().hex
        meta = json.dumps({'name': title, 'mimeType': DOC_MIME, 'parents': [folder]})
        body = ('--%s\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n%s\r\n'
                '--%s\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n%s\r\n--%s--\r\n'
                % (boundary, meta, boundary, text, boundary)).encode('utf-8')
        _, data = self.api('POST', UPLOAD_URL, {'uploadType': 'multipart', 'fields': 'id,modifiedTime'},
                           body, 'multipart/related; boundary=' + boundary)
        return _json(data)

    def _upload_update(self, file_id, text):
        _, data = self.api('PATCH', UPLOAD_URL + '/' + file_id,
                           {'uploadType': 'media', 'fields': 'id,modifiedTime'},
                           text.encode('utf-8'), 'text/plain; charset=UTF-8')
        return _json(data)

    def _download(self, file_id):
        _, data = self.api('GET', FILES_URL + '/' + file_id + '/export', {'mimeType': 'text/plain'})
        return drive_text_to_local(data.decode('utf-8', errors='replace'))

    def _rename_remote(self, file_id, title):
        _, data = self.api('PATCH', FILES_URL + '/' + file_id, {'fields': 'id,modifiedTime'},
                           {'name': title})
        return _json(data)

    def _move(self, file_id, to_folder, from_folder):
        self.api('PATCH', FILES_URL + '/' + file_id,
                 {'addParents': to_folder, 'removeParents': from_folder, 'fields': 'id'}, {})

    # ---- notes from the app (called with the app's file operations) ----

    def renamed(self, old_name, new_name):
        with self.lock:
            rec = self.state['docs'].pop(old_name, None)
            if rec:
                rec['rename'] = True
                self.state['docs'][new_name] = rec
                self._save_state()
        self.request_sync()

    def archived(self, name):
        with self.lock:
            rec = self.state['docs'].pop(name, None)
            if rec:
                self.state['to_archive'].append(rec['id'])
                self._save_state()
        self.request_sync()

    # ---- sync ----

    def _local_docs(self):
        try:
            names = os.listdir(self.data_dir)
        except OSError:
            return []
        return sorted(n for n in names if n.endswith('.txt') and n != 'cache.txt'
                      and os.path.isfile(os.path.join(self.data_dir, n)))

    def _read_local(self, name):
        with self.file_lock:
            with open(os.path.join(self.data_dir, name), encoding='utf-8', errors='replace') as f:
                return f.read()

    def _unique_name(self, base):
        name, n = base + '.txt', 2
        while os.path.exists(os.path.join(self.data_dir, name)):
            name = '%s %d.txt' % (base, n)
            n += 1
        return name

    def sync(self):
        """Sync now, on the calling thread. Returns True if it finished."""
        if not self.connected():
            return False
        with self.sync_lock:
            self._set_status(state='syncing')
            try:
                self._sync()
            except Offline:
                self._set_status(state='offline')
                return False
            except SignedOut:
                # Lost the sign-in (vs. Disconnect pressed during a sync)
                self._set_status(state='signed_out' if self.lost_signin else 'idle', error=None)
                return False
            except Exception as e:
                print("Google Drive sync failed:", e)
                self._set_status(state='error', error=str(e)[:200])
                return False
            now = time.time()
            with self.lock:
                self.state['last_sync'] = now
                self.state['email'] = self.token.get('email')
                self._save_state()
            self._set_status(state='idle', last_sync=now, error=None)
            return True

    def _record(self, name, file_id, text, modified):
        with self.lock:
            self.state['docs'][name] = {'id': file_id, 'hash': _digest(text), 'modified': modified}
            self._save_state()

    def _sync(self):
        folder = self._folder()

        # Documents archived on the device: move their Drive copies to Archive
        local = set(self._local_docs())
        with self.lock:
            to_archive = list(self.state['to_archive'])
            for name in list(self.state['docs']):
                if name not in local:          # archived or removed another way
                    to_archive.append(self.state['docs'].pop(name)['id'])
            self.state['to_archive'] = to_archive
            self._save_state()
        if to_archive:
            archive = self._archive_folder(folder)
            for file_id in to_archive:
                meta = self._get_meta(file_id)
                if meta and folder in meta.get('parents', []):
                    self._move(file_id, archive, folder)
                with self.lock:
                    self.state['to_archive'].remove(file_id)
                    self._save_state()

        for name in self._local_docs():
            self._sync_document(name, folder)

    def _sync_document(self, name, folder):
        title = name[:-4]
        try:
            text = self._read_local(name)
        except OSError:
            return
        with self.lock:
            rec = dict(self.state['docs'].get(name) or {})

        meta = self._get_meta(rec['id']) if rec else None
        if not meta:
            # New on the device, or removed from Drive: upload it
            created = self._upload_new(title, text, folder)
            self._record(name, created['id'], text, created.get('modifiedTime'))
            return

        local_changed = _digest(text) != rec.get('hash')
        remote_changed = meta.get('modifiedTime') != rec.get('modified')
        modified = meta.get('modifiedTime')

        if remote_changed:
            remote_text = self._download(rec['id'])
            if not local_changed and _digest(remote_text) != _digest(text):
                with self.file_lock:
                    # Re-check: the person may have saved since it was read
                    if self._read_local(name) == text and self.on_remote_change(name, remote_text):
                        with open(os.path.join(self.data_dir, name), 'w', encoding='utf-8') as f:
                            f.write(remote_text)
                        text = remote_text
                        local_changed = False
                    else:
                        local_changed = True       # keep the device's text; copy Drive's below
            if local_changed and _digest(remote_text) != _digest(text):
                # Changed in both places: keep both
                with self.file_lock:
                    copy = self._unique_name(title + ' (from Drive)')
                    with open(os.path.join(self.data_dir, copy), 'w', encoding='utf-8') as f:
                        f.write(remote_text)
                created = self._upload_new(copy[:-4], remote_text, folder)
                self._record(copy, created['id'], remote_text, created.get('modifiedTime'))
            elif local_changed:
                local_changed = False              # same words on both sides

        if local_changed:
            modified = self._upload_update(rec['id'], text).get('modifiedTime', modified)
        if rec.get('rename'):                      # renamed on the device
            modified = self._rename_remote(rec['id'], title).get('modifiedTime', modified)
        self._record(name, rec['id'], text, modified)

    # ---- background syncing ----

    def start(self):
        """Sync in the background: soon after start-up, after saves, and every
        few minutes."""
        if self._worker or not self.available():
            return
        self._sync_at = time.time() + 20      # let Wi-Fi come up first
        self._worker = threading.Thread(target=self._run, name='drive-sync', daemon=True)
        self._worker.start()

    def request_sync(self, delay=SAVE_DELAY):
        if not self.connected():
            return
        at = time.time() + delay
        if self._sync_at is None or at < self._sync_at:
            self._sync_at = at
        self._wake.set()

    def _run(self):
        while True:
            wait = (self._sync_at or time.time() + SYNC_EVERY) - time.time()
            if wait > 0:
                self._wake.wait(min(wait, SYNC_EVERY))
                self._wake.clear()
                continue
            self._sync_at = None
            ok = self.sync() if self.connected() else True
            if self._sync_at is None:
                retry = RETRY_OFFLINE if (not ok and self._status['state'] == 'offline') else SYNC_EVERY
                self._sync_at = time.time() + retry
