from __future__ import annotations

import pytest

from src.llm.media import MediaBlob, sniff_mime, validate_public_url
from src.llm.pinned import is_public_ip
from src.llm.types import LLMError


def test_public_ip_classification() -> None:
    assert is_public_ip("8.8.8.8")
    assert not is_public_ip("127.0.0.1")
    assert not is_public_ip("10.0.0.1")
    assert not is_public_ip("192.168.1.1")
    assert not is_public_ip("169.254.169.254")
    assert not is_public_ip("::1")
    assert not is_public_ip("::ffff:127.0.0.1")
    assert not is_public_ip("fc00::1")


def test_validate_public_url_rejects_local_and_userinfo() -> None:
    for url in (
        "file:///etc/passwd",
        "http://user:pass@example.com/a",
        "http://127.0.0.1/a",
        "http://localhost/a",
        "http://[::1]/a",
        "http://169.254.169.254/latest/meta-data",
    ):
        with pytest.raises(LLMError):
            validate_public_url(url)


def test_validate_public_url_accepts_public_domain() -> None:
    validate_public_url("https://cdn.discordapp.com/avatars/1/a.png")


def test_sniff_mime_signatures() -> None:
    assert sniff_mime(b"\x89PNG\r\n\x1a\nxxxx") == "image/png"
    assert sniff_mime(b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert sniff_mime(b"GIF89a") == "image/gif"
    assert sniff_mime(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert sniff_mime(b"\x00\x00\x00\x18ftypheic") == "image/heic"
    assert sniff_mime(b"not an image") is None


def test_media_blob_holds_raw_bytes() -> None:
    blob = MediaBlob(data=b"abc", mime_type="image/png", source_url="https://x")
    assert blob.data == b"abc"
    assert blob.mime_type == "image/png"
