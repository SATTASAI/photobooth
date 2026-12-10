import ctypes
import os
import time
from ctypes import wintypes
from pathlib import Path

from PIL import Image, ImageOps


class TetherCamera:
    def __init__(self, folder, click):
        self.folder = Path(folder)
        self.click = click

    def capture(self):
        if os.name != 'nt' or len(self.click) != 2 or not self.folder.is_dir():
            raise RuntimeError('ตั้งค่าโฟลเดอร์ NX Tether และตำแหน่งปุ่มถ่ายก่อน')
        existing = set(self.folder.iterdir())
        user = ctypes.windll.user32
        user.WindowFromPoint.argtypes = [wintypes.POINT]
        user.WindowFromPoint.restype = wintypes.HWND
        user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetAncestor.restype = wintypes.HWND
        user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        x, y = self.click
        window = user.GetAncestor(user.WindowFromPoint(wintypes.POINT(x, y)), 2)
        title = ctypes.create_unicode_buffer(256)
        user.GetWindowTextW(window, title, len(title))
        if 'NX Tether' not in title.value:
            raise RuntimeError('เปิด NX Tether ให้เห็นปุ่มถ่าย แล้วตรวจตำแหน่งปุ่มอีกครั้ง')
        user.SetCursorPos(x, y)
        user.mouse_event(0x02, 0, 0, 0, 0)
        user.mouse_event(0x04, 0, 0, 0, 0)
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            for file in self.folder.iterdir():
                if file in existing or file.suffix.lower() not in ('.jpg', '.jpeg'):
                    continue
                try:
                    with Image.open(file) as image:
                        image.load()
                        photo = ImageOps.exif_transpose(image).convert('RGB')
                except OSError:
                    continue
                file.unlink()
                return photo
            time.sleep(.2)
        raise RuntimeError('ยังไม่ได้รับ JPEG จาก Nikon ตรวจสาย USB และโฟลเดอร์ปลายทาง')


def print_photo(photo, printer, job_name):
    import win32con
    import win32print
    import win32ui
    from PIL import ImageWin
    from imaging import print_layout

    if not printer:
        raise RuntimeError('เลือกชื่อเครื่องพิมพ์ก่อน')
    handle = win32print.OpenPrinter(printer)
    try:
        mode = win32print.GetPrinter(handle, 9).get('pDevMode')
        if mode is None:
            mode = win32print.GetPrinter(handle, 8).get('pDevMode')
        if mode is not None and mode.Copies > 1:
            raise RuntimeError('ตั้งจำนวนสำเนาในไดรเวอร์เป็น 1 ก่อนพิมพ์')
    finally:
        win32print.ClosePrinter(handle)
    dc = win32ui.CreateDC()
    try:
        dc.CreatePrinterDC(printer)
        caps = dc.GetDeviceCaps
        dx, dy = caps(win32con.LOGPIXELSX), caps(win32con.LOGPIXELSY)
        physical_w = caps(win32con.PHYSICALWIDTH) / dx
        physical_h = caps(win32con.PHYSICALHEIGHT) / dy
        if abs(physical_w - 4) > .14 or abs(physical_h - 6) > .14:
            raise RuntimeError('ตั้งไดรเวอร์เครื่องพิมพ์เป็นกระดาษ 4 × 6 นิ้วแนวตั้ง')
        target_w = caps(win32con.HORZRES) / dx
        target_h = caps(win32con.VERTRES) / dy
        scale = min(target_w / 4, target_h / 6)
        width, height = round(4 * dx * scale), round(6 * dy * scale)
        left = (caps(win32con.HORZRES) - width) // 2
        top = (caps(win32con.VERTRES) - height) // 2
        job = dc.StartDoc(job_name)
        try:
            dc.StartPage()
            ImageWin.Dib(print_layout(photo)).draw(
                dc.GetHandleOutput(), (left, top, left + width, top + height)
            )
            dc.EndPage()
            dc.EndDoc()
        except Exception:
            dc.AbortDoc()
            raise
        return job
    finally:
        dc.DeleteDC()
