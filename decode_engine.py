#!/usr/bin/env python3
import base64, gzip
from pathlib import Path
b64 = Path('pece_oi_live.py.gz.b64').read_text().strip()
Path('pece_oi_live.py').write_bytes(gzip.decompress(base64.b64decode(b64)))
print('decoded', Path('pece_oi_live.py').stat().st_size, 'bytes')
