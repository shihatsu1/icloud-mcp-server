#!/usr/bin/env python3
"""Owner-run read-only IMAP capability probe. Never prints login or message data."""

from __future__ import annotations

import argparse
import re
import time

from imapclient import IMAPClient

from icloud_mcp_server.backends.imap_backend import (
    ROLE_NAMES,
    assign_roles,
    prepare_client,
    silence_libraries,
    text,
    tls_context,
)
from icloud_mcp_server.core.mail_models import Mailbox
from icloud_mcp_server.secrets import load_mail_credentials


def _capabilities(client: IMAPClient, label: str) -> None:
    caps = {text(c).upper() for c in client.capabilities()}
    safe = sorted(c for c in caps if re.fullmatch(r"[A-Z0-9=._+-]{1,100}", c))
    print(label + ": " + " ".join(safe))
    for cap in ("MOVE", "UIDPLUS", "SPECIAL-USE", "CONDSTORE", "ESEARCH"):
        print(f"{cap}: {'yes' if cap in caps else 'no'}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show-names", action="store_true", help="also show custom folder names")
    args = parser.parse_args()
    silence_libraries()
    client = None
    try:
        creds = load_mail_credentials()
        client = IMAPClient(
            "imap.mail.me.com",
            port=993,
            ssl=True,
            ssl_context=tls_context(),
            timeout=30,
            use_uid=True,
        )
        prepare_client(client)
        _capabilities(client, "before login")
        client.login(creds.imap_user, creds.password)
        _capabilities(client, "after login")
        boxes = [
            Mailbox(
                text(name), attributes=tuple(text(a) for a in attrs), delimiter=text(delim) or None
            )
            for attrs, delim, name in client.list_folders()
        ]
        assign_roles(boxes)
        other = 0
        delimiters = {b.delimiter for b in boxes}
        print("hierarchy delimiters: " + repr(sorted(d for d in delimiters if d is not None)))
        for box in boxes:
            if box.role is None and box.name.lower() not in set().union(*ROLE_NAMES.values()):
                other += 1
                if args.show_names:
                    print("other folder: " + repr(box.name))
                continue
            status = client.folder_status(box.name, ["MESSAGES", "UNSEEN"])
            print(
                f"folder={box.name!r} attributes={box.attributes!r} messages={status[b'MESSAGES']} unread={status[b'UNSEEN']}"
            )
        print(f"other folders: {other}")
        inbox = [box for box in boxes if box.role == "inbox"]
        if len(inbox) != 1:
            print("SUBJECT search unavailable: no unambiguous inbox")
            return 1
        client.select_folder(inbox[0].name, readonly=True)
        for label, subject, charset in [
            ("ASCII", "example", "US-ASCII"),
            ("UTF-8 Japanese", "日本語", "UTF-8"),
        ]:
            started = time.monotonic()
            try:
                result = client.search(["SUBJECT", subject], charset=charset)
                print(
                    f"{label} SUBJECT search: yes count={len(result)} duration_ms={int((time.monotonic() - started) * 1000)}"
                )
            except Exception as exc:  # noqa: BLE001 - print only the class, never server text
                print(
                    f"{label} SUBJECT search: no error={type(exc).__name__} duration_ms={int((time.monotonic() - started) * 1000)}"
                )
        return 0
    except Exception as exc:  # noqa: BLE001 - probe failures never include exception text
        print(f"probe failed: {type(exc).__name__}")
        return 1
    finally:
        if client is not None:
            try:
                client.shutdown()
            except Exception:  # noqa: BLE001, S110 - do not disclose server text during shutdown
                pass


if __name__ == "__main__":
    raise SystemExit(main())
