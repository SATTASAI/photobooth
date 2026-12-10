import hashlib
import os
import secrets
import tempfile
import threading
from pathlib import Path
import tkinter as tk

from waitress import create_server

from kiosk import Kiosk
from server import create_app

with tempfile.TemporaryDirectory(prefix='photobooth-') as folder:
    website = os.getenv('DEMO_URL', 'http://127.0.0.1:8080')
    key = secrets.token_urlsafe(32)
    app = create_app({'PUBLIC_URL': website, 'BOOTH_SECRET': key, 'DEMO': True,
                      'DRIVE_FOLDER': '', 'DIRECTORY': Path(folder) / 'server'})
    server = create_server(app, host=os.getenv('DEMO_BIND', '127.0.0.1'), port=8080)
    threading.Thread(target=server.run, daemon=True).start()
    try:
        root = tk.Tk()
        kiosk = Kiosk(root, {
            'website': website, 'secret': key, 'webcam_index': 0, 'local_data': folder,
            'tether_folder': folder, 'staff_pin_hash': hashlib.sha256(b'123456').hexdigest(),
        }, True)
        root.mainloop()
    finally:
        server.close()
