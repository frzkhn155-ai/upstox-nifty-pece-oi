#!/usr/bin/env python3
from pathlib import Path
parts = sorted(Path(".script_parts").glob("chunk_*.txt"))
text = "".join(p.read_text() for p in parts)
Path("pece_oi_live.py").write_text(text)
print(f"assembled {len(text)} bytes from {len(parts)} parts")
