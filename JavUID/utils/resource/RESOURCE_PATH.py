import sys
from pathlib import Path

from gsuid_core.data_store import get_res_path

MAIN_PATH = get_res_path() / "JavUID"
sys.path.append(str(MAIN_PATH))

CONFIG_PATH = MAIN_PATH / "config.json"
CACHE_PATH = MAIN_PATH / "cache"
QR_PATH = CACHE_PATH / "qr"
TEMPLATE_PATH = Path(__file__).resolve().parents[2] / "templates"

for _path in (MAIN_PATH, CACHE_PATH, QR_PATH):
    _path.mkdir(parents=True, exist_ok=True)
