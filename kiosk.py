import argparse
import ctypes
import hashlib
import hmac
import io
import json
import os
import queue
import re
import secrets
import sqlite3
import threading
import time
import tkinter as tk
from contextlib import closing
from ctypes import wintypes
from pathlib import Path
from tkinter import messagebox, simpledialog

import qrcode
import requests
from PIL import Image, ImageTk
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from devices import TetherCamera, print_photo
from imaging import FILTERS, FRAMES, POSES, compose, pose_card

BG, PANEL, TEXT, MUTED, LILAC = '#141222', '#211c36', '#f7f2ff', '#c5b9d9', '#d4baff'
FONT = 'Leelawadee UI'
DELIVERY = {
    'print': ('ภาพพิมพ์', 'พิมพ์จากตู้ 1 แผ่น'),
    'file': ('ไฟล์ QR', 'สแกน QR เพื่อดาวน์โหลดภาพ'),
    'both': ('รับทั้งสองแบบ', 'พิมพ์ 1 แผ่นและรับไฟล์ผ่าน QR'),
}
PENDING = 'รอจัดส่งภาพ'
PRINT_READY = 'พร้อมส่งพิมพ์'
FILE_READY = 'ไฟล์พร้อมดาวน์โหลด'


class Jobs:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, token TEXT NOT NULL, image BLOB NOT NULL, expires INTEGER NOT NULL,
                status TEXT NOT NULL, url TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
            )''')
            fields = {row[1] for row in db.execute('PRAGMA table_info(jobs)')}
            if 'delivery' not in fields:
                db.execute("ALTER TABLE jobs ADD COLUMN delivery TEXT NOT NULL DEFAULT 'both'")
            db.execute("UPDATE jobs SET status='รอจัดส่งภาพ' WHERE url='' AND status='รออัปโหลด'")
            db.execute("UPDATE jobs SET status='ตรวจคิว Windows' WHERE status='กำลังส่งพิมพ์'")
        self.expire()

    def expire(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('PRAGMA secure_delete=ON')
            db.execute('DELETE FROM jobs WHERE expires<=?', (int(time.time()),))

    def stage(self, job, token, image, expires, delivery):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                'INSERT OR IGNORE INTO jobs(id,token,image,expires,status,delivery) VALUES(?,?,?,?,?,?)',
                (job, token, image, expires, PENDING, delivery)
            )

    def get(self, job):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM jobs WHERE id=? AND expires>?',
                             (job, int(time.time()))).fetchone()
            if row is None:
                raise ValueError('ไม่พบงานหรือหมดอายุแล้ว')
            return dict(row)

    def update(self, job, **values):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('PRAGMA secure_delete=ON')
            columns = ','.join(key + '=?' for key in values)
            db.execute(f'UPDATE jobs SET {columns} WHERE id=?', (*values.values(), job))

    def recent(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT id,status,detail FROM jobs WHERE expires>? ORDER BY rowid DESC LIMIT 50',
                              (int(time.time()),)).fetchall()


class Kiosk:
    def __init__(self, root, settings, demo):
        self.root, self.settings, self.demo = root, settings, demo
        self.state = 'idle'
        self.session, self.ticket, self.expires = None, None, None
        self.frame = tk.StringVar(value=next(iter(FRAMES)))
        self.preset = tk.StringVar(value=FILTERS[0])
        self.paper = tk.StringVar(value='4 × 6')
        self.group = tk.StringVar(value='คนเดี่ยว')
        self.delivery = tk.StringVar(value='')
        self.notice = tk.StringVar()
        self.shots = []
        self.webcam = None
        self.decoder = None
        self.webcam_frame = None
        self.camera = TetherCamera(settings['tether_folder'], settings.get('shutter_point', []))
        self.events = queue.Queue()
        self.last_scan = 0
        self.next_cleanup = 0
        self.staff_window = None
        self.cash_window = None
        data = Path(settings['local_data']).expanduser()
        data.mkdir(exist_ok=True, parents=True)
        self.jobs = Jobs(data / 'print-queue.sqlite3')
        self.http = requests.Session()
        self.http.headers['Authorization'] = 'Bearer ' + settings['secret']
        self.http.mount('https://', HTTPAdapter(max_retries=Retry(
            total=1, connect=1, read=0, status=0, allowed_methods=None
        )))
        self.base = settings['website'].rstrip('/')
        root.title('Photo Booth')
        root.configure(bg=BG)
        root.geometry('1150x750')
        root.minsize(900, 680)
        if settings.get('fullscreen', True) and not demo:
            root.attributes('-fullscreen', True)
        root.bind('<F2>', lambda _: self.staff())
        root.protocol('WM_DELETE_WINDOW', self.close)
        header = tk.Frame(root, background=BG)
        header.pack(fill='x', padx=28, pady=(18, 0))
        self.label(header, '◈   PHOTO BOOTH', 23, LILAC, bold=True).pack(side='left')
        self.button(header, 'เจ้าหน้าที่ · F2', self.staff, False).pack(side='right')
        self.content = tk.Frame(root, bg=BG)
        self.content.pack(expand=True, fill='both', padx=28, pady=16)
        tk.Label(root, textvariable=self.notice, font=(FONT, 13), bg=BG, fg=LILAC,
                 wraplength=900).pack(pady=(0, 14))
        self.idle()
        self.tick()

    def label(self, parent, text, size=14, foreground=TEXT, bold=False):
        return tk.Label(parent, text=text, bg=parent['bg'], fg=foreground,
                        font=(FONT, size, 'bold' if bold else 'normal'), wraplength=480)

    def button(self, parent, text, command, primary=True):
        return tk.Button(parent, text=text, command=command, bg=LILAC if primary else '#3c3257',
                         fg='#231637' if primary else TEXT, activebackground='#ead9ff',
                         activeforeground='#231637', font=(FONT, 13, 'bold'), padx=14, pady=8,
                         relief='flat', cursor='hand2')

    def layout(self):
        for widget in self.content.winfo_children():
            widget.destroy()
        self.left = tk.Frame(self.content, bg=PANEL, padx=22, pady=18)
        self.right = tk.Frame(self.content, bg=PANEL, padx=22, pady=18)
        self.content.grid_columnconfigure((0, 1), weight=1, uniform='panel')
        self.content.grid_rowconfigure(0, weight=1)
        self.left.grid(row=0, column=0, sticky='nsew', padx=(0, 8))
        self.right.grid(row=0, column=1, sticky='nsew', padx=(8, 0))

    def set_image(self, label, image, width, height):
        image = image.copy()
        image.thumbnail((width, height), Image.Resampling.LANCZOS)
        label.photo = ImageTk.PhotoImage(image)
        label.configure(image=label.photo, text='')

    def show_qr(self, place, value):
        display = self.label(place, '')
        display.pack(pady=14)
        # Keep QR modules aligned to whole screen pixels.
        code = qrcode.QRCode(box_size=6, border=4)
        code.add_data(value)
        code.make(fit=True)
        self.set_image(display, code.make_image().convert('RGB'), 500, 500)

    def idle(self):
        self.state = 'idle'
        self.ticket = self.session = None
        self.shots.clear()
        self.frame.set(next(iter(FRAMES)))
        self.preset.set(FILTERS[0])
        self.paper.set('4 × 6')
        self.group.set('คนเดี่ยว')
        self.delivery.set('')
        self.notice.set('')
        self.layout()
        self.label(self.left, 'ลงทะเบียนจากมือถือ', 23, bold=True).pack(pady=(22, 8))
        self.label(self.left, 'กรอกข้อมูลและชำระเงินสดที่จุดบริการ', 14, MUTED).pack()
        self.show_qr(self.left, self.base + '/')
        self.label(self.right, 'สแกน QR คีย์ที่ตู้', 23, bold=True).pack(pady=(22, 8))
        self.label(self.right, 'เมื่อชำระแล้ว ให้ยื่น QR คีย์จากมือถือเข้าหาเว็บแคม', 14, MUTED).pack()
        self.scan_display = self.label(self.right, 'กำลังเปิดเว็บแคม')
        self.scan_display.pack(pady=24)
        if self.demo:
            self.button(self.right, 'ป้อนคีย์สำหรับทดสอบ', self.manual_key, False).pack()

    def manual_key(self):
        value = simpledialog.askstring('ทดสอบ', 'ใส่ข้อความ QR คีย์ (PB1:...)', parent=self.root)
        if value:
            self.redeem(value)

    def run(self, task, done, failed=None):
        def worker():
            try:
                self.events.put((done, task()))
            except Exception as exc:
                self.events.put((failed or self.error, exc))
        threading.Thread(target=worker, daemon=True).start()

    def error(self, exc):
        if isinstance(exc, requests.HTTPError):
            messages = {401: 'ตั้งค่าคีย์เชื่อมต่อของตู้ไม่ตรงกับเว็บ',
                        402: 'รอเจ้าหน้าที่ยืนยันการชำระเงินก่อน',
                        404: 'คีย์หรือรอบถ่ายหมดอายุแล้ว', 409: 'คีย์ถูกใช้แล้วหรือข้อมูลไม่ตรงกับรอบถ่าย'}
            self.notice.set(messages.get(exc.response.status_code, 'เว็บตอบกลับผิดพลาด ลองอีกครั้ง'))
        elif isinstance(exc, requests.RequestException):
            self.notice.set('เชื่อมต่อเว็บไม่ได้ ลองอีกครั้งเมื่อต่ออินเทอร์เน็ตแล้ว')
        else:
            self.notice.set(str(exc))

    def tick(self):
        while not self.events.empty():
            callback, value = self.events.get_nowait()
            callback(value)
        now = time.monotonic()
        if now >= self.next_cleanup:
            self.next_cleanup = now + 60
            self.jobs.expire()
        if self.state == 'idle' and now >= self.last_scan and not self.staff_window:
            self.scan()
        self.root.after(100, self.tick)

    def scan(self):
        import cv2
        if self.webcam is None:
            self.webcam = cv2.VideoCapture(int(self.settings['webcam_index']),
                                          cv2.CAP_DSHOW if os.name == 'nt' else cv2.CAP_ANY)
            self.decoder = cv2.QRCodeDetector()
        ok, image = self.webcam.read()
        if not ok:
            self.scan_display.configure(text='ยังไม่พบเว็บแคม')
            self.webcam.release()
            self.webcam = None
            self.last_scan = time.monotonic() + 3
            return
        self.webcam_frame = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
        self.set_image(self.scan_display, self.webcam_frame, 420, 305)
        try:
            value, _, _ = self.decoder.detectAndDecode(image)
        except cv2.error:
            return
        if value:
            self.redeem(value)

    def api(self, path, **kwargs):
        response = self.http.post(self.base + path, timeout=(8, 75), **kwargs)
        response.raise_for_status()
        return response.json()

    def redeem(self, value):
        if self.state != 'idle' or not re.fullmatch(r'PB1:[A-Za-z0-9_-]{32,64}', value):
            return
        ticket = value[4:]
        if self.ticket != ticket or not self.session:
            self.session = secrets.token_urlsafe(24)
            self.ticket = ticket
        self.state = 'redeeming'
        self.notice.set('กำลังตรวจคีย์')
        self.run(lambda: self.api('/api/redeem', json={'ticket': ticket, 'session': self.session}),
                 self.redeemed, self.redeem_failed)

    def redeemed(self, result):
        self.expires = result['expires']
        self.options()

    def redeem_failed(self, exc):
        self.state = 'idle'
        self.last_scan = time.monotonic() + 2
        self.error(exc)

    def options(self):
        self.state = 'options'
        self.shots.clear()
        self.layout()
        self.label(self.left, 'แต่งภาพก่อนถ่าย', 24, bold=True).pack(anchor='w')
        self.option_buttons = []
        for title, var, options, columns in (
            ('ขนาดภาพ', self.paper, ('4 × 6', '2 × 6'), 2),
            ('ไกด์ท่าโพส', self.group, POSES, 3),
            ('กรอบ', self.frame, FRAMES, 4),
            ('ฟิลเตอร์', self.preset, FILTERS, 3)
        ):
            self.label(self.left, title, 12, MUTED).pack(anchor='w', pady=(7, 1))
            choices = tk.Frame(self.left, bg=PANEL)
            choices.pack(fill='x')
            for column in range(columns):
                choices.grid_columnconfigure(column, weight=1, uniform='choices')
            for index, choice in enumerate(options):
                button = self.button(choices, choice, lambda v=var, c=choice: self.select_option(v, c), False)
                button.configure(font=(FONT, 11, 'bold'), padx=4, pady=4)
                button.grid(row=index // columns, column=index % columns, sticky='ew', padx=2, pady=2)
                self.option_buttons.append((button, var, choice))
        self.button(self.left, 'เริ่มถ่ายภาพ', self.start_shots).pack(fill='x', pady=(13, 0))
        self.label(self.right, 'ไกด์ท่าโพส', 22, bold=True).pack(pady=(0, 8))
        self.pose = self.label(self.right, '')
        self.pose.pack()
        self.tip = self.label(self.right, '', 16)
        self.tip.pack(pady=8)
        self.palette = self.label(self.right, '')
        self.palette.pack()
        self.update_options()

    def select_option(self, variable, value):
        variable.set(value)
        self.update_options()

    def update_options(self):
        for button, variable, choice in self.option_buttons:
            selected = choice == variable.get()
            button.configure(bg=LILAC if selected else '#3c3257', fg='#231637' if selected else TEXT)
        self.show_pose(0)
        bg, fg, _ = FRAMES[self.frame.get()]
        self.palette.configure(text='  ' + self.frame.get() + '  ·  ' + self.preset.get() + '  ',
                               bg=bg, fg=fg)

    def show_pose(self, index):
        group = self.group.get()
        self.set_image(self.pose, pose_card(group, index), 425, 244)
        self.tip.configure(text=POSES[group][index % 3])

    def start_shots(self):
        if self.state != 'options':
            return
        self.state = 'taking'
        self.notice.set('')
        self.layout()
        self.count_label = self.label(self.left, '', 64, LILAC, True)
        self.count_label.pack(expand=True)
        self.pose = self.label(self.right, '')
        self.pose.pack(pady=(24, 6))
        self.tip = self.label(self.right, '', 17)
        self.tip.pack()
        self.shot_count = 3 if self.paper.get() == '2 × 6' else 1
        self.count(4)

    def count(self, seconds):
        shot = len(self.shots)
        self.show_pose(shot)
        self.count_label.configure(text=str(seconds) if seconds else 'ถ่ายภาพ')
        self.notice.set(f'ภาพที่ {shot + 1} / {self.shot_count}')
        if seconds:
            self.root.after(1000, self.count, seconds - 1)
        elif self.demo:
            image = self.webcam_frame
            if image is None:
                image = pose_card(self.group.get(), shot)
            self.shot_ready(image.copy())
        else:
            # Reveal the configured NX Tether window before clicking its shutter.
            self.root.withdraw()
            self.root.after(450, lambda: self.run(self.camera.capture, self.shot_ready, self.shot_failed))

    def restore(self):
        self.root.deiconify()
        self.root.lift()

    def shot_ready(self, image):
        self.restore()
        self.shots.append(image)
        if len(self.shots) < self.shot_count:
            self.count(4)
            return
        self.review()

    def shot_failed(self, exc):
        self.restore()
        self.options()
        self.error(exc)

    def review(self):
        self.state = 'review'
        self.layout()
        self.delivery.set('')
        self.label(self.left, 'ตรวจภาพของคุณ', 23, bold=True).pack()
        self.final_photo = compose(self.shots, self.paper.get(), self.frame.get(), self.preset.get())
        display = self.label(self.left, '')
        display.pack(expand=True)
        self.set_image(display, self.final_photo, 390, 475)
        self.label(self.right, 'เลือกรับภาพ', 23, bold=True).pack(anchor='w', pady=(13, 9))
        self.delivery_buttons = {}
        for mode, (title, description) in DELIVERY.items():
            button = self.button(self.right, title + '  ·  ' + description,
                                 lambda value=mode: self.select_delivery(value), False)
            button.pack(fill='x', pady=3)
            self.delivery_buttons[mode] = button
        self.confirm_button = self.button(self.right, 'ยืนยันรับภาพ', self.finish)
        self.confirm_button.configure(state='disabled')
        self.confirm_button.pack(fill='x', pady=(16, 6))
        self.retake = self.button(self.right, 'ถ่ายใหม่', self.options, False)
        self.retake.pack(fill='x')

    def select_delivery(self, mode):
        if self.state != 'review':
            return
        self.delivery.set(mode)
        for value, button in self.delivery_buttons.items():
            selected = value == mode
            button.configure(bg=LILAC if selected else '#3c3257', fg='#231637' if selected else TEXT)
        self.confirm_button.configure(state='normal')

    def finish(self):
        mode = self.delivery.get()
        if self.state != 'review' or mode not in DELIVERY:
            return
        self.state = 'finishing'
        self.confirm_button.configure(state='disabled')
        self.retake.configure(state='disabled')
        for button in self.delivery_buttons.values():
            button.configure(state='disabled')
        output = io.BytesIO()
        self.final_photo.save(output, 'JPEG', quality=94)
        try:
            self.jobs.stage(self.session, secrets.token_urlsafe(24), output.getvalue(), self.expires, mode)
        except sqlite3.Error as exc:
            self.retake.configure(state='normal')
            for button in self.delivery_buttons.values():
                button.configure(state='normal')
            self.finish_failed(exc)
            return
        self.notice.set('กำลังจัดเตรียมภาพ')
        job = self.session

        def uploaded(item):
            self.events.put((self.show_download, item))

        self.run(lambda: self.process(job, uploaded=uploaded), self.completed, self.finish_failed)

    def finish_failed(self, exc):
        self.state = 'review'
        self.confirm_button.configure(state='normal', text='ลองส่งภาพอีกครั้ง')
        self.error(exc)

    def process(self, job, printer=None, uploaded=None):
        item = self.jobs.get(job)
        mode = item['delivery']
        if item['status'] == PENDING:
            if mode == 'print':
                result = self.api('/api/rounds/' + job + '/print')
                self.jobs.update(job, expires=result['expires'], status=PRINT_READY)
            else:
                result = self.api('/api/rounds/' + job + '/photo', data=item['image'], headers={
                    'Content-Type': 'image/jpeg', 'X-Photo-Token': item['token'], 'X-Delivery': mode,
                })
                self.jobs.update(job, url=result['url'], expires=result['expires'],
                                 status=FILE_READY if mode == 'file' else PRINT_READY)
            item = self.jobs.get(job)
        if uploaded and item['url'] and mode == 'both':
            uploaded(item)
        if mode == 'file' or (printer is None and item['status'] != PRINT_READY):
            return item
        target = printer if printer is not None else self.settings.get('printer', '')
        self.jobs.update(job, status='กำลังส่งพิมพ์', detail='')
        try:
            if self.demo:
                status, detail = 'จำลองงานพิมพ์', ''
            else:
                with Image.open(io.BytesIO(item['image'])) as photo:
                    spool_id = print_photo(photo, target, 'PhotoBooth-' + job[:9])
                status = 'ส่งเข้าคิว Windows แล้ว'
                detail = f'{target} · {spool_id}' if spool_id else target
        except Exception as exc:
            status, detail = 'ตรวจเครื่องพิมพ์', str(exc)
        self.jobs.update(job, status=status, detail=detail)
        return self.jobs.get(job)

    def show_download(self, item):
        self.delivery_panel(item, complete=False)

    def completed(self, item):
        self.state = 'complete'
        self.delivery_panel(item, complete=True)

    def delivery_panel(self, item, complete):
        self.layout()
        if item['url']:
            self.label(self.left, 'สแกนเพื่อดาวน์โหลดภาพ', 23, bold=True).pack(pady=(21, 8))
            self.show_qr(self.left, item['url'])
            self.label(self.left, 'เปิดลิงก์ได้ 30 วันนับจากลงทะเบียน', 13, MUTED).pack()
        else:
            self.label(self.left, 'ภาพพิมพ์ของคุณ', 23, bold=True).pack(pady=(21, 8))
            display = self.label(self.left, '')
            display.pack(expand=True)
            with Image.open(io.BytesIO(item['image'])) as photo:
                self.set_image(display, photo, 350, 420)
        self.label(self.right, item['status'], 23, bold=True).pack(pady=(60, 12))
        self.label(self.right, item['detail'], 14, MUTED).pack()
        if complete:
            self.button(self.right, 'จบรอบ', self.idle).pack(pady=24)
        self.notice.set('')

    def staff(self):
        if self.state not in ('idle', 'complete'):
            return
        if self.staff_window:
            self.staff_window.lift()
            return
        pin = simpledialog.askstring('เจ้าหน้าที่', 'รหัสเจ้าหน้าที่', show='•', parent=self.root)
        if not pin or not hmac.compare_digest(
            hashlib.sha256(pin.encode()).hexdigest(), self.settings['staff_pin_hash']
        ):
            return
        window = self.staff_window = tk.Toplevel(self.root)
        window.title('เจ้าหน้าที่ · Photo Booth')
        window.configure(bg=BG)
        window.geometry('830x515')
        self.button(window, 'ยืนยันการรับเงินสด', self.open_cash).pack(pady=(12, 0))
        self.job_list = tk.Listbox(window, font=(FONT, 13), bg=PANEL, fg=TEXT, selectmode='browse')
        self.job_list.pack(expand=True, fill='both', padx=14, pady=14)
        self.refresh_jobs()
        controls = tk.Frame(window, bg=BG)
        controls.pack(fill='x', padx=12, pady=(0, 12))
        self.button(controls, 'ส่งงานที่ค้าง', self.retry_job, False).pack(side='left', padx=3)
        self.button(controls, 'พิมพ์ซ้ำเครื่องหลัก', lambda: self.reprint('printer'), False).pack(side='left', padx=3)
        self.button(controls, 'พิมพ์ซ้ำเครื่องสำรอง', lambda: self.reprint('backup_printer'), False).pack(side='left', padx=3)
        self.button(controls, 'แสดง QR', self.staff_qr, False).pack(side='left', padx=3)
        self.button(controls, 'ตั้งปุ่ม Nikon', self.calibrate, False).pack(side='left', padx=3)
        window.protocol('WM_DELETE_WINDOW', self.close_staff)

    def refresh_jobs(self):
        if not self.staff_window:
            return
        self.job_list.delete(0, tk.END)
        self.staff_rows = self.jobs.recent()
        for job, status, detail in self.staff_rows:
            self.job_list.insert(tk.END, f'{job[:9]}  ·  {status}  ·  {detail}')

    def open_cash(self):
        if self.cash_window:
            self.cash_window.lift()
            return
        window = self.cash_window = tk.Toplevel(self.staff_window, bg=PANEL)
        window.title('ยืนยันการรับเงินสด')
        window.geometry('630x455')
        self.label(window, 'เลือกรายการหลังรับเงินสดจริง', 19, bold=True).pack(pady=(15, 5))
        search = tk.Frame(window, bg=PANEL)
        search.pack(fill='x', padx=15, pady=6)
        self.receipt_filter = tk.Entry(search, font=(FONT, 13))
        self.receipt_filter.pack(side='left', expand=True, fill='x', ipady=5, padx=(0, 7))
        self.receipt_filter.bind('<Return>', lambda _: self.refresh_cash())
        self.button(search, 'ค้นหารหัส / รีเฟรช', self.refresh_cash, False).pack(side='right')
        self.cash_list = tk.Listbox(window, font=(FONT, 13), bg='#302748', fg=TEXT, selectmode='browse')
        self.cash_list.pack(expand=True, fill='both', padx=15, pady=7)
        self.cash_status = self.label(window, '', 13, MUTED)
        self.cash_status.pack()
        self.cash_approve = self.button(window, 'ยืนยันว่าได้รับเงินแล้ว', self.approve_cash)
        self.cash_approve.pack(pady=(5, 14))
        self.cash_rows = []
        self.cash_lookup = 0
        window.protocol('WM_DELETE_WINDOW', self.close_cash)
        self.refresh_cash()

    def refresh_cash(self):
        window = self.cash_window
        if not window:
            return
        receipt = self.receipt_filter.get().strip().upper()
        if receipt and not re.fullmatch(r'[0-9A-F]{8}', receipt):
            self.cash_status.configure(text='รหัสรายการมี 8 ตัว')
            return
        self.cash_lookup += 1
        lookup = self.cash_lookup
        self.cash_status.configure(text='กำลังค้นหารายการ')
        self.cash_approve.configure(state='disabled')

        def render(result):
            if self.cash_window is not window or self.cash_lookup != lookup:
                return
            self.cash_rows = result['payments']
            self.cash_list.delete(0, tk.END)
            for row in self.cash_rows:
                self.cash_list.insert(tk.END, f"{row['receipt']}  ·  {row['name']}  ·  ••••{row['phone_suffix']}  ·  {row['amount']} บาท")
            self.cash_status.configure(text='' if self.cash_rows else 'ไม่มีรายการรอชำระเงิน')
            self.cash_approve.configure(state='normal' if self.cash_rows else 'disabled')

        self.run(lambda: self.api('/api/payments/pending', json={'receipt': receipt}),
                 render, lambda exc: self.cash_error(window, exc))

    def cash_error(self, window, exc):
        self.error(exc)
        if self.cash_window is window:
            self.cash_status.configure(text=self.notice.get())

    def approve_cash(self):
        window = self.cash_window
        if not window or not self.cash_list.curselection():
            return
        row = self.cash_rows[self.cash_list.curselection()[0]]
        if not messagebox.askyesno('ยืนยันรับเงินสด',
                                   f"ได้รับเงินสด {row['amount']} บาท สำหรับรายการ {row['receipt']} แล้ว?",
                                   parent=window):
            return
        self.cash_approve.configure(state='disabled')

        def approved(_):
            if self.cash_window is window:
                self.refresh_cash()
            self.notice.set(f"ยืนยันรายการ {row['receipt']} แล้ว ผู้ใช้เปิด QR คีย์ได้")

        self.run(lambda: self.api('/api/payments/' + row['receipt'] + '/approve'),
                 approved, lambda exc: self.cash_error(window, exc))

    def close_cash(self):
        if self.cash_window:
            self.cash_window.destroy()
            self.cash_window = None

    def close_staff(self):
        self.close_cash()
        self.staff_window.destroy()
        self.staff_window = None

    def selected_job(self):
        if self.staff_window and self.job_list.curselection():
            return self.staff_rows[self.job_list.curselection()[0]][0]
        return None

    def staff_process(self, job, printer=None):
        if self.state == 'staff-processing':
            return
        previous = self.state
        self.state = 'staff-processing'
        self.notice.set('กำลังประมวลผลงานที่เลือก')
        def success(item):
            self.state = previous
            self.refresh_jobs()
            self.notice.set(item['status'])
        def failure(exc):
            self.state = previous
            self.refresh_jobs()
            self.error(exc)
        self.run(lambda: self.process(job, printer), success, failure)

    def retry_job(self):
        job = self.selected_job()
        if job:
            self.staff_process(job)

    def reprint(self, which):
        job = self.selected_job()
        if not job:
            return
        item = self.jobs.get(job)
        if item['delivery'] in ('print', 'both') and item['status'] != PENDING and messagebox.askyesno(
            'พิมพ์ซ้ำ', 'ตรวจคิว Windows ก่อนยืนยันว่าจะพิมพ์อีก 1 แผ่น', parent=self.staff_window
        ):
            self.staff_process(job, self.settings.get(which, ''))

    def staff_qr(self):
        job = self.selected_job()
        if job and self.jobs.get(job)['url']:
            window = tk.Toplevel(self.staff_window, bg=PANEL)
            window.title('QR ดาวน์โหลด')
            self.show_qr(window, self.jobs.get(job)['url'])

    def calibrate(self):
        if os.name != 'nt' or self.state == 'staff-processing':
            return
        messagebox.showinfo('ตั้งปุ่ม Nikon', 'หลังปิดข้อความนี้ ให้ชี้เมาส์ที่ปุ่มถ่ายใน NX Tether ภายใน 5 วินาที',
                            parent=self.staff_window)
        self.close_staff()
        previous = self.state
        self.state = 'calibrating'
        self.root.withdraw()
        def save():
            point = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
            self.camera.click = self.settings['shutter_point'] = [point.x, point.y]
            CONFIG.write_text(json.dumps(self.settings, ensure_ascii=False, indent=2), encoding='utf-8')
            self.state = previous
            self.restore()
            self.notice.set(f'บันทึกตำแหน่งปุ่ม Nikon แล้ว ({point.x}, {point.y})')
        self.root.after(5000, save)

    def close(self):
        if self.state in ('finishing', 'taking', 'staff-processing', 'redeeming'):
            return
        if self.webcam is not None:
            self.webcam.release()
        self.root.destroy()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--config', default='kiosk-settings.json')
    args = parser.parse_args()
    CONFIG = Path(args.config)
    settings = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
    if not args.demo and (not settings['website'].startswith('https://') or len(settings['secret']) < 32):
        raise SystemExit('HTTPS and a booth secret of at least 32 characters are required.')
    lock_path = Path(settings['local_data']).expanduser()
    lock_path.mkdir(parents=True, exist_ok=True)
    with (lock_path / 'kiosk.lock').open('a+b') as kiosk_lock:
        if os.name == 'nt':
            import msvcrt
            kiosk_lock.seek(0)
            try:
                msvcrt.locking(kiosk_lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise SystemExit('This kiosk is already open.') from None
        root = tk.Tk()
        Kiosk(root, settings, args.demo)
        root.mainloop()
