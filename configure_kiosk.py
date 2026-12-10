import getpass
import hashlib
import json
import os
from pathlib import Path

target = Path('kiosk-settings.json')
if target.exists():
    raise SystemExit('kiosk-settings.json already exists. Edit it or move it before rerunning setup.')

website = input('Public website URL (https://...): ').strip().rstrip('/')
secret = getpass.getpass('Server booth secret (32+ characters): ')
pin = getpass.getpass('Staff PIN (6+ digits): ')
if not website.startswith('https://') or len(secret) < 32 or not pin.isdigit() or len(pin) < 6:
    raise SystemExit('Check the HTTPS URL, secret and staff PIN.')

if os.name == 'nt':
    import win32print
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    print('\nWindows printers:')
    for printer in win32print.EnumPrinters(flags):
        print('  ' + printer[2])

folder = Path(input('Dedicated NX Tether folder (example C:\\PhotoBooth\\capture): ').strip()).expanduser()
if not folder.is_absolute():
    raise SystemExit('Use an absolute path for the capture folder.')
folder.mkdir(parents=True, exist_ok=True)
data = Path(os.getenv('LOCALAPPDATA', str(Path.home()))) / 'PhotoBooth'
settings = {
    'website': website, 'secret': secret, 'webcam_index': 0, 'local_data': str(data),
    'tether_folder': str(folder), 'shutter_point': [], 'fullscreen': True,
    'staff_pin_hash': hashlib.sha256(pin.encode()).hexdigest(),
    'printer': input('Primary printer name: ').strip(),
    'backup_printer': input('Backup printer name: ').strip()
}
target.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
print('\nSaved kiosk-settings.json.')
