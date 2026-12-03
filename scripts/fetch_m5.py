"""Download the M5 dataset from Nixtla's public mirror, verify it, and build the
compact panel used by supplysense.real_data.   python scripts/fetch_m5.py

If the download is blocked, fetch this file manually and put it at
data/raw/m5/m5.zip, then re-run this script:
    https://github.com/Nixtla/m5-forecasts/raw/main/datasets/m5.zip
"""
from __future__ import annotations

import hashlib
import pathlib
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from supplysense.real_data import PANEL, RAW_ZIP, build_panel  # noqa: E402

URL = "https://github.com/Nixtla/m5-forecasts/raw/main/datasets/m5.zip"
SHA256 = "cc704ba15d6802f8262e6ec7d4c6041e4ad6366a94365e8c84f721e450eed774"   # observed 2026-12-04


def main() -> None:
    RAW_ZIP.parent.mkdir(parents=True, exist_ok=True)
    if not RAW_ZIP.exists():
        print(f"downloading {URL} ...")
        urllib.request.urlretrieve(URL, RAW_ZIP)
    digest = hashlib.sha256(RAW_ZIP.read_bytes()).hexdigest()
    if digest != SHA256:
        print(f"WARNING: sha256 {digest} differs from the version results were produced with ({SHA256})")
    panel = build_panel()
    print(f"panel: {len(panel['items'])} items x {len(panel['stores'])} stores x {len(panel['dates'])} days "
          f"({panel['dates'][0]} .. {panel['dates'][-1]}) -> {PANEL}")


if __name__ == "__main__":
    main()
