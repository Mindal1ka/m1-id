"""Сховище файлів itstep поза доменом itstep.org.

З грудня 2026 fs*.itstep.org / fsx*.itstep.org на /api/v1/files/<token>
відповідають 302 на підписаний URL Backblaze B2 (S3-сумісний), напр.
https://s3.eu-central-003.backblazeb2.com/itstep/files/materials/...?X-Amz-...

Такий хост дозволяємо ЛИШЕ як ціль редиректу з fs itstep (не як вхідний
URL від клієнта) і лише бакет itstep — SSRF-запобіжник лишається вузьким.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

# s3.<region>.backblazeb2.com/itstep/...  (path-style S3 URL)
_B2_S3_HOST = re.compile(r"^s3\.[a-z0-9-]+\.backblazeb2\.com$")
_B2_S3_PREFIX = "/itstep/"
# f<NNN>.backblazeb2.com/file/itstep/...  (нативний download URL B2)
_B2_NATIVE_HOST = re.compile(r"^f\d+\.backblazeb2\.com$")
_B2_NATIVE_PREFIX = "/file/itstep/"
# itstep.s3.<region>.backblazeb2.com/...  (virtual-host-style S3 URL)
_B2_VHOST = re.compile(r"^itstep\.s3\.[a-z0-9-]+\.backblazeb2\.com$")


def is_itstep_storage_url(url: str) -> bool:
    """True — https-посилання на бакет itstep у Backblaze B2."""
    try:
        u = urlparse(url)
        port = u.port
    except ValueError:
        return False
    if u.scheme != "https" or u.username or u.password or port not in (None, 443):
        return False
    host = (u.hostname or "").lower().rstrip(".")
    path = u.path or ""
    if _B2_S3_HOST.match(host):
        return path.startswith(_B2_S3_PREFIX)
    if _B2_NATIVE_HOST.match(host):
        return path.startswith(_B2_NATIVE_PREFIX)
    if _B2_VHOST.match(host):
        return path.startswith("/")
    return False
