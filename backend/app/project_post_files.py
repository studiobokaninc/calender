"""cmd_820 (c)/§12: 案件投稿の添付の本体(旗 PROJECT_POST_FILES_ENABLED・既定 off=本体は受けぬ=今の挙動)。

置き場は /static の**外**(backend/data/project_post_files/{project_id}/{post_id}/{uuid})・ディスク名は推測不能な uuid のみ(元名はパスに使わぬ)。
配信は投稿と同じ閲覧の絞りを通す認証つき口のみ(無認証の /static を通さぬ)。容量は読みながら数えて超えたら中断・一時ファイルを消す。
"""
import hashlib
import hmac
import os
import re
import time
import uuid
from pathlib import Path
from typing import Optional, Tuple

DEFAULT_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_TOTAL_MAX_BYTES = 20 * 1024 * 1024 * 1024
MAX_FILES_PER_POST = 10

# 拡張子 → (content-type, inline で開いてよいか)。.html/.svg/.js/.exe/.zip 等は許可しない(スクリプト実行・配布の経路になる)
ALLOWED = {
    "png": ("image/png", True), "jpg": ("image/jpeg", True), "jpeg": ("image/jpeg", True), "gif": ("image/gif", True),
    "webp": ("image/webp", True), "mp4": ("video/mp4", True), "pdf": ("application/pdf", True),
    "txt": ("text/plain", False), "csv": ("text/csv", False),
}


def enabled() -> bool:
    return os.getenv("PROJECT_POST_FILES_ENABLED", "").strip().lower() in ("1", "true", "on", "yes")


def base_dir() -> Path:
    env = os.getenv("PROJECT_POST_FILES_DIR", "").strip()
    return Path(env) if env else Path(__file__).resolve().parents[1] / "data" / "project_post_files"


def max_bytes() -> int:
    try:
        return int(os.getenv("PROJECT_POST_FILE_MAX_BYTES", "") or DEFAULT_MAX_BYTES)
    except ValueError:
        return DEFAULT_MAX_BYTES


def total_max_bytes() -> int:
    try:
        return int(os.getenv("PROJECT_POST_FILES_TOTAL_MAX_BYTES", "") or DEFAULT_TOTAL_MAX_BYTES)
    except ValueError:
        return DEFAULT_TOTAL_MAX_BYTES


def clean_original_name(name: Optional[str]) -> str:
    """表示専用の元名: パス区切り・制御文字を除き 255 字まで。"""
    n = os.path.basename((name or "").replace("\\", "/"))
    n = re.sub(r"[\x00-\x1f\x7f]", "", n).strip()
    return n[:255] or "file"


def ext_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def sniff_ok(ext: str, head: bytes) -> bool:
    """先頭バイト(magic)と拡張子の突き合わせ。txt/csv は NUL を含まぬことのみ。"""
    if ext == "png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == "gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if ext == "webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == "pdf":
        return head.startswith(b"%PDF")
    if ext == "mp4":
        return head[4:8] == b"ftyp"
    if ext in ("txt", "csv"):
        return b"\x00" not in head
    return False


def stored_path(project_id: int, post_id: int, stored_name: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", stored_name or ""):
        raise ValueError("bad stored name")
    return base_dir() / str(int(project_id)) / str(int(post_id)) / stored_name


def new_stored_name() -> str:
    return uuid.uuid4().hex


# ---- 短寿命の署名つき URL(PROJECT_POST_FILE_SIGN_KEY 未設定なら使えぬ=安全側) ----
def sign_key() -> Optional[str]:
    k = os.getenv("PROJECT_POST_FILE_SIGN_KEY", "").strip()
    return k or None


def url_ttl() -> int:
    try:
        return max(10, int(os.getenv("PROJECT_POST_FILE_URL_TTL", "") or 300))
    except ValueError:
        return 300


def make_sig(file_id: int, exp: int) -> str:
    return hmac.new(sign_key().encode(), f"{int(file_id)}:{int(exp)}".encode(), hashlib.sha256).hexdigest()


def verify_sig(file_id: int, exp: int, sig: str) -> bool:
    if sign_key() is None or int(exp) < int(time.time()):
        return False
    return hmac.compare_digest(make_sig(file_id, exp), sig or "")
