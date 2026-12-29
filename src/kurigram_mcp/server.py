"""MCP 服务器装配与运行。"""

from __future__ import annotations

import asyncio
import hmac
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from loguru import logger
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from pyrogram.types import User

from . import __version__
from .access import AccessControl
from .config import Settings, parse_toolsets
from .errors import ACCOUNT_NOT_FOUND, McpError
from .files import FileGateway, default_base_url
from .telegram.client import TelegramClient
from .tools import ServerState, register_tools


class StaticTokenVerifier:
    """比对静态 Bearer token(AUTH_TOKEN 环境变量)。"""

    def __init__(self, expected: str) -> None:
        self._expected = expected

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token, self._expected):
            return AccessToken(token=token, client_id="kurigram-mcp", scopes=[])
        return None


# 占位 URL:鉴权真正依赖 token_verifier,issuer/resource 仅为满足 AuthSettings 的类型要求。
# 必须传字符串而非预构造的 AnyHttpUrl:AuthSettings 开了 url_preserve_empty_path,
# 由 pydantic 校验才能保持 "http://127.0.0.1" 原样(AnyHttpUrl(...) 会补成带尾斜杠的形式)。
_PLACEHOLDER_URL = "http://127.0.0.1"


def _auth_settings() -> AuthSettings:
    """本地静态 Bearer 鉴权:issuer/resource 填占位 URL,token_verifier 才是真正校验。"""
    return AuthSettings(
        issuer_url=_PLACEHOLDER_URL,  # type: ignore[arg-type]  # pydantic 运行时校验为 AnyHttpUrl
        validate_token_resource=False,  # 静态令牌由 StaticTokenVerifier 校验,没有 OAuth audience
        resource_server_url=_PLACEHOLDER_URL,  # type: ignore[arg-type]
    )


_SERVER_INSTRUCTIONS = (
    "全局约定:\n"
    "- chat_id 统一支持数字 ID(含群/频道负 ID)、@username 或 'me'(Saved Messages);聊天操作均强制白名单。\n"
    "- account 为可选账号名(可用值见 mcp_get_server_info;省略用默认账号)。\n"
    "- 聚合工具(stickers_query/stickers_manage/manage_forum_topics/send_extra/manage_message_extras)"
    "描述中括号内的键均放进 params 字典。\n"
    "- 远程文件传输:先 create_upload_url + HTTP PUT 上传拿到 upload://<uid>/<name>,再传给 media/sticker 参数。"
)


def build_server(
    settings: Settings,
    accounts: list[str] | None = None,
    base_url: str | None = None,
    toolsets: str | None = None,
) -> MCPServer[ServerState]:
    """accounts 为 None 时启动全部已注册账号;否则只启动指定账号列表。

    base_url 为签名文件 URL 的对外基址(缺省按 settings 推导;run_server 会按
    实际生效的 host/port 计算后传入)。
    toolsets 控制注册的工具组(缺省取 settings.toolsets,支持 all 或逗号分隔)。
    """
    enabled_toolsets = parse_toolsets(toolsets if toolsets is not None else settings.toolsets)
    gateway = FileGateway(
        auth_token=settings.auth_token,
        base_url=base_url or default_base_url(settings.public_base_url, settings.host, settings.port),
        ttl=settings.file_url_ttl_seconds,
        max_upload_bytes=settings.upload_max_bytes,
        uploads_dir=settings.uploads_dir,
        retention_seconds=settings.upload_retention_hours * 3600,
    )

    @asynccontextmanager
    async def lifespan(server: MCPServer[ServerState]) -> AsyncIterator[ServerState]:
        names = settings.account_names() if accounts is None else accounts
        clients: dict[str, TelegramClient] = {}
        accesses: dict[str, AccessControl] = {}
        for name in names:
            acc_settings = settings.resolve_account(name)
            client = TelegramClient(acc_settings)
            try:
                await client.start()
            except McpError as exc:
                logger.warning("账号 '{}' 启动失败,跳过: {}", name, exc.message)
                continue
            access = AccessControl(acc_settings.allowed_chat_ids, acc_settings.strict_usernames)
            await access.resolve(client.raw, me_id=client.me.id)
            client.bus.set_allowed_ids(access.ids())
            me = client.me
            dc = getattr(getattr(client.raw, "session", None), "dc_id", None)
            _refresh_me_snapshot(acc_settings, me, dc)
            logger.info(
                "账号 '{}' (api_id={}) 已连接: {} @{}",
                name,
                acc_settings.api_id,
                getattr(me, "first_name", "?"),
                getattr(me, "username", None) or getattr(me, "id", "?"),
            )
            clients[name] = client
            accesses[name] = access
        if not clients:
            raise McpError(
                ACCOUNT_NOT_FOUND,
                "没有可用的已登录账号;请先运行 `kurigram-mcp session add <name>` 完成登录",
            )
        default = names[0] if names[0] in clients else next(iter(clients))
        state = ServerState(clients=clients, accesses=accesses, default=default, started_at=time.monotonic())
        state.files = gateway
        gateway.state = state
        cleanup = asyncio.create_task(gateway.cleanup_loop())
        try:
            yield state
        finally:
            cleanup.cancel()
            for client in clients.values():
                try:
                    await client.stop()
                except Exception as exc:  # noqa: BLE001 - 停止失败不影响退出
                    logger.debug("关闭账号客户端时出错: {}", exc)

    kwargs: dict = {"lifespan": lifespan}
    if settings.auth_token:
        kwargs["auth"] = _auth_settings()
        kwargs["token_verifier"] = StaticTokenVerifier(settings.auth_token)

    mcp: MCPServer[ServerState] = MCPServer(
        name="kurigram-mcp",
        title="Kurigram MCP",
        description="MCP server for debugging Telegram bots via a user session (kurigram/pyrogram MTProto)",
        instructions=_SERVER_INSTRUCTIONS,
        version=__version__,
        **kwargs,
    )
    register_tools(mcp, toolsets=enabled_toolsets)
    gateway.register_routes(mcp)
    return mcp


def _refresh_me_snapshot(acc_settings: Settings, me: User, dc: int | None) -> None:
    """启动成功后刷新注册表中的身份快照(让 `session list` 离线展示保持新鲜)。"""
    try:
        from .sessions import make_me_snapshot, update_me

        update_me(
            acc_settings,
            make_me_snapshot(
                first_name=getattr(me, "first_name", "") or "",
                username=getattr(me, "username", None),
                dc=dc,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - 快照刷新失败不影响启动
        logger.debug("刷新身份快照失败: {}", exc)


def run_server(settings: Settings, accounts: list[str] | None = None, **overrides: Any) -> None:
    host = overrides.get("host", settings.host)
    port = overrides.get("port", settings.port)
    mcp = build_server(
        settings,
        accounts,
        base_url=default_base_url(overrides.get("public_url") or settings.public_base_url, host, port),
        toolsets=overrides.get("toolsets"),
    )
    mcp.run(
        transport="streamable-http",
        host=host,
        port=port,
        streamable_http_path=overrides.get("path", "/mcp"),
        stateless_http=bool(overrides.get("stateless", False)),
        json_response=bool(overrides.get("json_response", False)),
    )
