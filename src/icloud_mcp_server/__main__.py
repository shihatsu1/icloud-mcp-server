"""Command line entry point: `icloud-mcp-server`.

Refuses to start an unauthenticated server unless it is bound to localhost for development.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace

from starlette.middleware import Middleware

from .auth import AuthConfigError, AuthSettings, build_auth, owner_check
from .backends.caldav_backend import CalDavBackend
from .config import MailSettings, Settings
from .core.service import CalendarService
from .httplog import RequestTiming
from .secrets import MissingCredentials, load_credentials, load_mail_credentials
from .server import build_server
from .state import build_client_storage

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _parser(env: Mapping[str, str] | None = None) -> argparse.ArgumentParser:
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(
        prog="icloud-mcp-server",
        description="iCloud calendar MCP server (read-only unless writes are enabled).",
    )
    p.add_argument(
        "--service", choices=("calendar", "mail"), default=env.get("SERVICE", "calendar")
    )
    p.add_argument("--host", default="127.0.0.1", help="bind address (the container uses 0.0.0.0)")
    p.add_argument(
        "--port", type=int, default=int(env.get("PORT", "8080")), help="default: $PORT or 8080"
    )
    p.add_argument("--dev-no-auth", action="store_true", help="NO authentication; localhost only")
    p.add_argument(
        "--allow-writes",
        action="store_true",
        help="enable create/update/delete (same as ALLOW_WRITES=true)",
    )
    p.add_argument(
        "--writable-calendars",
        default="",
        help="comma-separated calendar NAMES that may be written (same as WRITABLE_CALENDARS)",
    )
    p.add_argument(
        "--writable-calendar-ids",
        default="",
        help="comma-separated stable calendar IDs (cal-...) that may be written (same as WRITABLE_CALENDAR_IDS); wins over names",
    )
    return p


def build(args: argparse.Namespace, env: Mapping[str, str]):
    """Build the server or raise SystemExit-worthy errors as (message, code) via ValueError."""
    is_mail = args.service == "mail"
    if args.service not in {"calendar", "mail"}:
        raise ValueError("SERVICE must be calendar or mail.")
    if is_mail:
        if (
            env.get("STATE_BACKEND", "file").strip().lower() == "firestore"
            and not env.get("STATE_NAMESPACE", "").strip()
        ):
            raise ValueError("Mail with STATE_BACKEND=firestore requires a nonempty STATE_NAMESPACE.")
        if env.get("ENABLE_MAIL", "").lower() not in {"1", "true", "yes", "on"}:
            raise ValueError("Mail mode requires ENABLE_MAIL=true.")
        mail_settings = MailSettings.from_env(env)
        send_ledger = None
        if mail_settings.allow_mail_send:
            from .core.send_ledger import ledger_from_env

            send_ledger = ledger_from_env(env)
        if MailSettings.from_env(env).allow_mail_writes and args.dev_no_auth:
            raise ValueError("--dev-no-auth cannot be combined with mail writes.")
        if args.allow_writes:
            raise ValueError(
                "Use ALLOW_MAIL_WRITES for mail drafts; --allow-writes is calendar-only."
            )
    settings = Settings() if is_mail else Settings.from_env(env)
    allow = args.allow_writes or settings.allow_writes
    names = (
        frozenset(n.strip() for n in args.writable_calendars.split(",") if n.strip())
        or settings.writable_calendars
    )
    ids = (
        frozenset(n.strip() for n in args.writable_calendar_ids.split(",") if n.strip())
        or settings.writable_calendar_ids
    )
    if allow and not names and not ids:
        raise ValueError(
            "Writes are on but no calendar may be written. Name the calendars in WRITABLE_CALENDARS "
            "(or --writable-calendars), or list their IDs in WRITABLE_CALENDAR_IDS, for example TEST."
        )
    if allow and args.dev_no_auth:
        raise ValueError(
            "--dev-no-auth cannot be combined with writes: an unauthenticated server must stay read-only."
        )
    settings = replace(
        settings, allow_writes=allow, writable_calendars=names, writable_calendar_ids=ids
    )
    if args.dev_no_auth:
        if args.host not in LOOPBACK:
            raise ValueError("--dev-no-auth only works with --host 127.0.0.1 (or localhost).")
        if env.get("PUBLIC_BASE_URL"):
            raise ValueError(
                "--dev-no-auth refuses to start while PUBLIC_BASE_URL is set: that looks like a deployment."
            )
        auth = None
        tool_auth = None
    else:
        try:
            auth_settings = AuthSettings.from_env(env)
        except AuthConfigError as exc:
            raise ValueError(f"Authentication is not configured: {exc}.") from None
        try:
            storage = build_client_storage(env, auth_settings.jwt_signing_key)
        except AuthConfigError as exc:
            raise ValueError(f"Authentication is not configured: {exc}.") from None
        auth = build_auth(auth_settings, storage)
        tool_auth = owner_check(auth_settings.owner_id)

    if is_mail:
        from .backends.imap_backend import ImapBackend
        from .core.mail_service import MailService
        from .mail_server import build_mail_server

        try:
            mail_creds = load_mail_credentials(env)
        except MissingCredentials as exc:
            raise ValueError(str(exc)) from None
        smtp = None
        if mail_settings.allow_mail_send:
            from .backends.smtp_backend import SMTPBackend

            smtp = SMTPBackend(mail_creds.address, mail_creds.password)
        mail_service = MailService(
            ImapBackend(mail_creds, allow_writes=mail_settings.allow_mail_writes),
            mail_settings,
            smtp=smtp,
            send_ledger=send_ledger,
        )
        return build_mail_server(mail_service, auth=auth, tool_auth=tool_auth)

    try:
        creds = load_credentials(env)
    except MissingCredentials as exc:
        raise ValueError(str(exc)) from None

    backend = CalDavBackend(creds.apple_id, creds.password)
    service = CalendarService(backend, settings)
    return build_server(service, auth=auth, tool_auth=tool_auth)


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    args = _parser(env).parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    log = logging.getLogger("icloud_mcp_server.startup")
    log.info(
        "startup: imports done"
    )  # with Cloud Run's "Starting new instance" time, shows where a cold start goes
    try:
        server = build(args, env)
    except ValueError as exc:
        print(f"icloud-mcp-server: {exc}", file=sys.stderr)
        return 2
    log.info("startup: server built, about to listen")
    if args.dev_no_auth:
        print(
            "WARNING: running WITHOUT authentication on localhost (development only).",
            file=sys.stderr,
        )
    # access_log off: OAuth callback URLs carry one-time codes and must not be written to logs
    server.run(
        transport="http",
        host=args.host,
        port=args.port,
        uvicorn_config={"access_log": False},
        middleware=[Middleware(RequestTiming)],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
