import hashlib
import hmac
import io
import re
import secrets
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image
from server import create_app


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.secret = secrets.token_urlsafe(32)
        self.auth = {'Authorization': 'Bearer ' + self.secret}
        self.app = create_app({'DIRECTORY': self.data, 'BOOTH_SECRET': self.secret, 'DEMO': True,
                               'DRIVE_FOLDER': '', 'PRICE_BAHT': 20})
        self.client = self.app.test_client()

    def register(self):
        response = self.client.post('/', data={'name': 'สมมติ', 'phone': '0812345678'})
        self.assertEqual(response.status_code, 303)
        url = response.headers['Location']
        pending = self.client.get(url)
        receipt = re.search(rb'<strong>([A-F0-9]{8})</strong>', pending.data)[1].decode()
        return url, receipt, pending

    def confirm(self, receipt):
        return self.client.post(f'/api/payments/{receipt}/approve', headers=self.auth)

    def redeem(self, ticket, session):
        with self.app.test_client() as client:
            return client.post('/api/redeem', headers=self.auth, json={'ticket': ticket, 'session': session})

    def test_payment_is_required_and_paid_key_is_single_use(self):
        url, receipt, pending = self.register()
        self.assertIn('20 บาท'.encode(), pending.data)
        self.assertNotIn(b'data:image/png', pending.data)
        self.assertEqual(self.client.post('/api/payments/pending').status_code, 401)
        rows = self.client.post('/api/payments/pending', headers=self.auth, json={'receipt': receipt}).json
        self.assertEqual(rows['payments'][0]['phone_suffix'], '5678')
        self.assertEqual(rows['payments'][0]['amount'], 20)
        order = url.rsplit('/', 1)[1]
        key = hmac.new(self.secret.encode(), ('booth-ticket:' + order).encode(), hashlib.sha256).hexdigest()
        session = secrets.token_urlsafe(24)
        self.assertEqual(self.redeem(key, session).status_code, 402)
        self.assertEqual(self.client.post(f'/api/payments/{receipt}/approve').status_code, 401)
        self.assertEqual(self.confirm(receipt).status_code, 200)
        self.assertEqual(self.confirm(receipt).status_code, 200)
        self.assertIn(('PB1:' + key).encode(), self.client.get(url).data)
        sessions = [session, secrets.token_urlsafe(24), secrets.token_urlsafe(24)]
        with ThreadPoolExecutor() as pool:
            outcomes = list(pool.map(lambda value: self.redeem(key, value).status_code, sessions))
        self.assertEqual(sorted(outcomes), [200, 409, 409])
        self.assertEqual(self.redeem(key, sessions[outcomes.index(200)]).status_code, 200)
        self.assertNotIn(b'data:image/png', self.client.get(url).data)

    def test_three_delivery_modes_and_expiration(self):
        downloaded = []
        payload = io.BytesIO()
        Image.new('RGB', (600, 1800), 'white').save(payload, 'JPEG')
        for mode in ('print', 'file', 'both'):
            url, receipt, _ = self.register()
            self.confirm(receipt)
            key = re.search(rb'value="PB1:([^"]+)"', self.client.get(url).data)[1].decode()
            session = secrets.token_urlsafe(24)
            self.assertEqual(self.redeem(key, session).status_code, 200)
            token = secrets.token_urlsafe(24)
            endpoint = f'/api/rounds/{session}'
            headers = {**self.auth, 'Content-Type': 'image/jpeg', 'X-Photo-Token': token,
                       'X-Delivery': mode if mode != 'print' else 'file'}
            if mode == 'print':
                self.assertEqual(self.client.post(endpoint + '/print', headers=self.auth).status_code, 200)
                self.assertEqual(self.client.post(endpoint + '/print', headers=self.auth).status_code, 200)
                result = self.client.post(endpoint + '/photo', data=payload.getvalue(), headers=headers)
                self.assertEqual(result.status_code, 409)
                self.assertEqual(len(list(self.data.glob('*.jpg'))), 0)
            else:
                first = self.client.post(endpoint + '/photo', data=payload.getvalue(), headers=headers)
                again = self.client.post(endpoint + '/photo', data=payload.getvalue(), headers=headers)
                self.assertEqual(first.status_code, 200)
                self.assertEqual(first.json, again.json)
                self.assertEqual(self.client.post(endpoint + '/print', headers=self.auth).status_code, 409)
                route = '/p/' + token + '/image'
                self.assertEqual(self.client.get(route).data, payload.getvalue())
                downloaded.append(route)
        with sqlite3.connect(self.data / 'booth.sqlite3') as conn:
            conn.execute('UPDATE rounds SET expires=?', (int(time.time()) - 1,))
        self.app.extensions['booth_cleanup']()
        for route in downloaded:
            self.assertEqual(self.client.get(route).status_code, 404)
        with sqlite3.connect(self.data / 'booth.sqlite3') as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM rounds').fetchone()[0], 0)
        self.assertFalse(list(self.data.glob('*.jpg')))
