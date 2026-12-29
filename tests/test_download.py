"""TelegramClient 路径解析测试(2.2.25 download 行为适配)。"""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from kurigram_mcp.errors import McpError
from kurigram_mcp.telegram.client import TelegramClient


class FakeRaw:
    """伪 pyrogram Client:记录 download_media 调用并落盘。"""

    def __init__(self) -> None:
        self.calls = []
        self._media = types.SimpleNamespace()

    async def get_messages(self, chat_id, message_id):
        return types.SimpleNamespace(media=self._media)

    async def download_media(self, msg, file_name=None):
        self.calls.append(file_name)
        # 模拟 pyrogram 返回落盘路径(真实创建文件供 stat)
        p = Path(file_name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        return str(p)


def make_client(tmp_path) -> TelegramClient:
    settings = types.SimpleNamespace(
        downloads_dir=tmp_path / "downloads",
        sessions_dir=tmp_path / "sessions",
    )
    client = TelegramClient.__new__(TelegramClient)  # 跳过 __init__
    client.settings = settings
    client._client = FakeRaw()
    return client


@pytest.mark.parametrize("path", [None, "media/x.png"])
async def test_download_media(tmp_path, path) -> None:
    client = make_client(tmp_path)
    target = tmp_path / "downloads" / (path or "-1001/7")
    out = await client.download_media(-1001, 7, path)
    assert out == {"path": str(target), "size_bytes": 1}
    assert target.read_bytes() == b"x"
    assert not Path(client.raw.calls[0]).exists()


@pytest.mark.parametrize(
    "path",
    ["", ".", "../outside", "media/../../outside", "link/file", r"..\outside", "C:/outside", "existing", "absolute"],
)
async def test_reject_unsafe_target(tmp_path, path) -> None:
    client = make_client(tmp_path)
    root = client.settings.downloads_dir
    root.mkdir()
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    (root / "existing").write_bytes(b"original")
    if path == "absolute":
        path = str(tmp_path / "outside")
    with pytest.raises(McpError) as error:
        await client.download_media(-1001, 7, path)
    assert error.value.code == "BAD_PATH"
    assert not client.raw.calls
    assert (root / "existing").read_bytes() == b"original"


async def test_file_created_during_download(tmp_path, monkeypatch) -> None:
    client = make_client(tmp_path)
    target = client.settings.downloads_dir / "file"
    download = client.raw.download_media

    async def competing_download(msg, file_name):
        target.write_bytes(b"first")
        return await download(msg, file_name)

    monkeypatch.setattr(client.raw, "download_media", competing_download)
    with pytest.raises(McpError, match="已存在"):
        await client.download_media(-1001, 7, "file")
    assert target.read_bytes() == b"first"
    assert list(target.parent.iterdir()) == [target]
