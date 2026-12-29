#!/usr/bin/env python3
from pathlib import Path
p0 = Path('.script_parts/part0.txt').read_text()
p1 = Path('.script_parts/part1.txt').read_text()
Path('pece_oi_live.py').write_text(p0 + p1)
print(f'assembled {len(p0)+len(p1)} bytes')
