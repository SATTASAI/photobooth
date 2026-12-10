import base64
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import qrcode
from flask import Flask, abort, jsonify, render_template, redirect, request, send_file, url_for
from PIL import Image, UnidentifiedImageError

RETENTION = 30 * 86400
MAX_PHOTO = 6_000_000
KEY = re.compile(r'[A-Za-z0-9_-]{32,64}')
PHONE = re.compile(r'(?:0[0-9]{8,9}|\+66[0-9]{8,9})')
DRIVE = 'https://www.googleapis.com/drive/v3'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3'


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Photos:
    def __init__(self, directory, drive_folder):
        self.directory = directory
        self.drive_folder = drive_folder
        self.client = None
        if drive_folder:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession
            credentials, _ = google.auth.default(scopes=['https://www.googleapis.com/auth/drive'])
            self.client = AuthorizedSession(credentials)

    def reserve(self):
        if not self.client:
            return secrets.token_urlsafe(24)
        response = self.client.get(f'{DRIVE}/files/generateIds', params={'count': 1}, timeout=20)
        response.raise_for_status()
        return response.json()['ids'][0]

    def put(self, file_id, payload):
        if not self.client:
            staging = self.directory / (file_id + '.part')
            staging.write_bytes(payload)
            staging.replace(self.directory / (file_id + '.jpg'))
            return

        import json
        boundary = secrets.token_hex(20)
        meta = json.dumps({'id': file_id, 'name': file_id + '.jpg', 'parents': [self.drive_folder]})
        body = (
            f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'
            f'{meta}\r\n--{boundary}\r\nContent-Type: image/jpeg\r\n\r\n'
        ).encode() + payload + f'\r\n--{boundary}--\r\n'.encode()
        response = self.client.post(
            f'{UPLOAD}/files', params={'uploadType': 'multipart', 'supportsAllDrives': 'true'},
            headers={'Content-Type': f'multipart/related; boundary={boundary}'},
            data=body, timeout=40,
        )
        if response.status_code != 409:
            response.raise_for_status()
            return
        # A lost response can leave the reserved ID already written. Verify the
        # original bytes before accepting a retry.
        if not hmac.compare_digest(self.get(file_id), payload):
            raise ValueError('The stored photo differs from this retry.')

    def get(self, file_id):
        if not self.client:
            return (self.directory / (file_id + '.jpg')).read_bytes()
        response = self.client.get(
            f'{DRIVE}/files/{file_id}', params={'alt': 'media', 'supportsAllDrives': 'true'}, timeout=30
        )
        response.raise_for_status()
        return response.content

    def remove(self, file_id):
        if not self.client:
            for extension in ('.jpg', '.part'):
                (self.directory / (file_id + extension)).unlink(missing_ok=True)
            return
        response = self.client.delete(
            f'{DRIVE}/files/{file_id}', params={'supportsAllDrives': 'true'}, timeout=25
        )
        if response.status_code != 404:
            response.raise_for_status()


def create_app(settings=None):
    app = Flask(__name__)
    app.config.update(
        DIRECTORY=os.environ.get('BOOTH_DATA', 'data'),
        PUBLIC_URL=os.environ.get('BOOTH_PUBLIC_URL', 'http://127.0.0.1:8080').rstrip('/'),
        BOOTH_SECRET=os.environ.get('BOOTH_SECRET', ''),
        DRIVE_FOLDER=os.environ.get('BOOTH_DRIVE_FOLDER', ''),
        DEMO=os.environ.get('BOOTH_DEMO') == '1',
        MAX_CONTENT_LENGTH=MAX_PHOTO,
        PRICE_BAHT=int(os.environ.get('BOOTH_PRICE_BAHT', '20')),
    )
    if settings:
        app.config.update(settings)
    if app.config['PRICE_BAHT'] <= 0:
        raise ValueError('BOOTH_PRICE_BAHT must be a positive integer.')
    if len(app.config['BOOTH_SECRET']) < 32:
        raise ValueError('Set BOOTH_SECRET to a random secret of at least 32 characters.')
    if not app.config['DEMO'] and (
        not app.config['DRIVE_FOLDER'] or not app.config['PUBLIC_URL'].startswith('https://')
    ):
        raise ValueError('Production requires BOOTH_DRIVE_FOLDER and an HTTPS BOOTH_PUBLIC_URL.')
    directory = Path(app.config['DIRECTORY'])
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    photos = Photos(directory, app.config['DRIVE_FOLDER'])
    database = directory / 'booth.sqlite3'

    @contextmanager
    def db(write=False):
        conn = sqlite3.connect(database, timeout=60)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    with db() as conn:
        conn.execute('PRAGMA secure_delete=ON')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS rounds (
                ticket TEXT PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL,
                expires INTEGER NOT NULL, session TEXT UNIQUE, download TEXT UNIQUE,
                file_id TEXT, checksum TEXT, ready INTEGER NOT NULL DEFAULT 0
            )
        ''')

        columns = {column['name'] for column in conn.execute('PRAGMA table_info(rounds)')}
        for name, sql_type in (
            ('order_hash', 'TEXT'), ('receipt', 'TEXT'), ('amount', 'INTEGER'),
            ('paid_at', 'INTEGER'), ('delivery', 'TEXT')
        ):
            if name not in columns:
                conn.execute(f'ALTER TABLE rounds ADD COLUMN {name} {sql_type}')
        conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS rounds_order ON rounds(order_hash)')
        conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS rounds_receipt ON rounds(receipt)')

    def booth_only():
        authorization = request.headers.get('Authorization', '')
        if not authorization.startswith('Bearer '):
            abort(401)
        token = authorization[7:]
        if not hmac.compare_digest(token.encode(), app.config['BOOTH_SECRET'].encode()):
            abort(401)

    def valid_token(token):
        return isinstance(token, str) and KEY.fullmatch(token)

    def now():
        return int(time.time())

    def cleanup():
        with db(True) as conn:
            conn.execute('PRAGMA secure_delete=ON')
            # Immediately erase identifying data, even if Drive is temporarily unavailable.
            conn.execute(
                "UPDATE rounds SET name='', phone='', download=NULL, order_hash=NULL, receipt=NULL "
                "WHERE expires<=?", (now(),)
            )
            expired = conn.execute('SELECT ticket, file_id FROM rounds WHERE expires<=?', (now(),)).fetchall()
        for row in expired:
            try:
                if row['file_id']:
                    photos.remove(row['file_id'])
            except Exception:
                app.logger.warning('Expired photo deletion deferred until retry')
                continue
            with db(True) as conn:
                conn.execute('DELETE FROM rounds WHERE ticket=?', (row['ticket'],))
    app.extensions['booth_cleanup'] = cleanup

    @app.after_request
    def privacy(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        return response

    @app.get('/healthz')
    def health():
        return {'ok': True}

    def issue_key(order):
        secret = app.config['BOOTH_SECRET'].encode()
        return hmac.new(secret, ('booth-ticket:' + order).encode(), hashlib.sha256).hexdigest()

    @app.route('/', methods=['GET', 'POST'])
    def register():
        price = app.config['PRICE_BAHT']
        if request.method == 'GET':
            return render_template('mobile.html', page='register', price=price)
        name = ' '.join(request.form.get('name', '').split())
        phone = re.sub(r'[\s()-]', '', request.form.get('phone', ''))
        if not 1 <= len(name) <= 100 or not PHONE.fullmatch(phone):
            return render_template('mobile.html', page='register', price=price, name=name, phone=phone,
                                   error='กรุณากรอกชื่อและเบอร์โทรให้ถูกต้อง'), 400
        order = secrets.token_urlsafe(24)
        with db(True) as conn:
            while True:
                receipt = secrets.token_hex(4).upper()
                if conn.execute('SELECT 1 FROM rounds WHERE receipt=?', (receipt,)).fetchone() is None:
                    break
            conn.execute(
                'INSERT INTO rounds(ticket,name,phone,expires,order_hash,receipt,amount) VALUES(?,?,?,?,?,?,?)',
                (digest(issue_key(order)), name, phone, now() + RETENTION, digest(order), receipt, price)
            )
        return redirect(url_for('payment', order=order), 303)

    @app.get('/order/<order>')
    def payment(order):
        if not valid_token(order):
            abort(404)
        with db() as conn:
            row = conn.execute(
                'SELECT receipt,amount,paid_at,session FROM rounds WHERE order_hash=? AND expires>?',
                (digest(order), now())
            ).fetchone()
        if row is None:
            abort(404)
        if request.args.get('status') == '1':
            return {'paid': row['paid_at'] is not None, 'used': row['session'] is not None}
        if row['session']:
            return render_template('mobile.html', page='used')
        if row['paid_at'] is None:
            return render_template('mobile.html', page='payment', receipt=row['receipt'], price=row['amount'])
        key = 'PB1:' + issue_key(order)
        buffer = io.BytesIO()
        qrcode.make(key).save(buffer, format='PNG')
        return render_template('mobile.html', page='ticket',
                               qr=base64.b64encode(buffer.getvalue()).decode(),
                               demo_key=key if app.config['DEMO'] else None)

    @app.post('/api/payments/pending')
    def pending_payments():
        booth_only()
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            abort(400)
        receipt = data.get('receipt', '')
        if not isinstance(receipt, str) or (receipt and not re.fullmatch(r'[0-9A-F]{8}', receipt)):
            abort(400)
        with db() as conn:
            rows = conn.execute(
                """SELECT receipt,name,substr(phone,-4) AS phone_suffix,amount FROM rounds
                WHERE receipt IS NOT NULL AND paid_at IS NULL AND expires>?
                AND (?='' OR receipt=?) ORDER BY rowid DESC LIMIT 50""",
                (now(), receipt, receipt)
            ).fetchall()
        return {'payments': [dict(row) for row in rows]}

    @app.post('/api/payments/<receipt>/approve')
    def approve_cash(receipt):
        booth_only()
        if not re.fullmatch(r'[0-9A-F]{8}', receipt):
            abort(404)
        with db(True) as conn:
            row = conn.execute('SELECT amount FROM rounds WHERE receipt=? AND expires>?',
                               (receipt, now())).fetchone()
            if row is None:
                abort(404)
            conn.execute('UPDATE rounds SET paid_at=? WHERE receipt=? AND paid_at IS NULL',
                         (now(), receipt))
        return {'ok': True, 'amount': row['amount']}

    @app.post('/api/redeem')
    def redeem():
        booth_only()
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            abort(400)
        ticket = data.get('ticket')
        session = data.get('session')
        if not valid_token(ticket) or not valid_token(session):
            abort(400)
        with db(True) as conn:
            row = conn.execute('SELECT session,expires,paid_at FROM rounds WHERE ticket=?',
                               (digest(ticket),)).fetchone()
            if row is None or row['expires'] <= now():
                abort(404)
            if row['paid_at'] is None and not row['session']:
                return {'error': 'payment_required'}, 402
            encoded = digest(session)
            if row['session'] and row['session'] != encoded:
                abort(409)
            conn.execute('UPDATE rounds SET session=? WHERE ticket=?', (encoded, digest(ticket)))
        return {'ok': True, 'expires': row['expires']}

    @app.post('/api/rounds/<session>/print')
    def print_only(session):
        booth_only()
        if not valid_token(session):
            abort(400)
        encoded = digest(session)
        with db(True) as conn:
            row = conn.execute(
                'SELECT delivery,file_id,expires FROM rounds WHERE session=? AND expires>?',
                (encoded, now())
            ).fetchone()
            if row is None:
                abort(404)
            if row['delivery'] not in (None, 'print') or row['file_id']:
                abort(409)
            conn.execute("UPDATE rounds SET delivery='print' WHERE session=?", (encoded,))
        return {'expires': row['expires']}

    @app.post('/api/rounds/<session>/photo')
    def save_photo(session):
        booth_only()
        delivery = request.headers.get('X-Delivery', '')
        if delivery not in ('file', 'both'):
            abort(400)
        download = request.headers.get('X-Photo-Token', '')
        if not valid_token(session) or not valid_token(download) or request.mimetype != 'image/jpeg':
            abort(400)
        payload = request.get_data(cache=False)
        try:
            with Image.open(io.BytesIO(payload)) as image:
                if image.format != 'JPEG' or image.size not in ((1200, 1800), (600, 1800)):
                    abort(400)
                image.verify()
            with Image.open(io.BytesIO(payload)) as image:
                image.load()
        except (OSError, UnidentifiedImageError, Image.DecompressionBombError):
            abort(400)
        encoded = digest(session)
        checksum = hashlib.sha256(payload).hexdigest()
        with db(True) as conn:
            row = conn.execute('SELECT * FROM rounds WHERE session=? AND expires>?',
                               (encoded, now())).fetchone()
            if row is None:
                abort(404)
            if row['delivery'] not in (None, delivery):
                abort(409)
            if row['file_id'] and (row['checksum'] != checksum or row['download'] != digest(download)):
                abort(409)
            if not row['file_id']:
                conn.execute(
                    'UPDATE rounds SET file_id=?,checksum=?,download=?,delivery=? WHERE session=?',
                    (photos.reserve(), checksum, digest(download), delivery, encoded)
                )
            elif row['delivery'] is None:
                conn.execute('UPDATE rounds SET delivery=? WHERE session=?', (delivery, encoded))
        with db(True) as conn:
            row = conn.execute('SELECT * FROM rounds WHERE session=? AND expires>?',
                               (encoded, now())).fetchone()
            if row is None:
                abort(404)
            if not row['ready']:
                photos.put(row['file_id'], payload)
                conn.execute('UPDATE rounds SET ready=1 WHERE session=?', (encoded,))
        return jsonify(url=app.config['PUBLIC_URL'] + '/p/' + download, expires=row['expires'])

    def photo_row(token):
        if not valid_token(token):
            abort(404)
        with db() as conn:
            row = conn.execute(
                'SELECT file_id FROM rounds WHERE download=? AND expires>? AND ready=1',
                (digest(token), now())
            ).fetchone()
        if row is None:
            abort(404)
        return row

    @app.get('/p/<token>')
    def gallery(token):
        photo_row(token)
        return render_template('mobile.html', page='photo', token=token)

    @app.get('/p/<token>/image')
    def download_image(token):
        row = photo_row(token)
        return send_file(io.BytesIO(photos.get(row['file_id'])), mimetype='image/jpeg',
                         as_attachment=request.args.get('save') == '1',
                         download_name='photobooth.jpg')

    @app.errorhandler(404)
    def missing(_):
        return render_template('mobile.html', page='missing'), 404

    return app


if __name__ == '__main__':
    import threading
    from waitress import serve

    app = create_app()

    def maintain():
        while True:
            try:
                app.extensions['booth_cleanup']()
            except Exception:
                app.logger.warning('Could not complete scheduled cleanup')
            time.sleep(60)

    threading.Thread(target=maintain, daemon=True).start()
    serve(app, host=os.environ.get('BOOTH_HOST', '127.0.0.1'),
          port=int(os.environ.get('BOOTH_PORT', '8080')), clear_untrusted_proxy_headers=True)
