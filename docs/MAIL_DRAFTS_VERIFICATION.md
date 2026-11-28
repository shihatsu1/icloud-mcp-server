# Draft write verification (2026-11-28)

**Later the same day, on real iCloud (owner-run):** the draft test passed after one fix (iCloud appends a CRLF
to appended messages; see MAIL_DESIGN.md). The "UNVERIFIED" notes below about `APPENDUID`/`COPYUID` and
safe-copy cleanup are superseded; rendering on other devices is still unverified. The text below records the
offline verification before that run.

All checks used synthetic mail and recording transports. No real mailbox, Keychain, network service, deployment or repository git mutation was used. The owner-run smoke script was tested offline, including its ledger-before-APPEND invariant and cleanup-failure exit/count behavior.

IMAPClient 4.3 source was inspected locally: public append/copy return data[0]; imaplib retains bracketed APPENDUID/COPYUID codes too. Public append discards the typed status and uses the same exception type for some protocol failures. The adapter therefore uses IMAPClient's literal framing through _raw_command for APPEND and retains typ: only tagged NO/BAD proves not_applied. Installed-client serialization is exercised by test_installed_imapclient_append_wire_exact_bytes. An unclassified exception after submission is unknown.

Eight temporary safeguard mutations were each detected by a failing test, then restored before final verification:

| Removed safeguard | Test that failed |
|---|---|
| Backend default-off write guard | test_backend_guard_prevents_connection |
| Old draft hash/flags comparison | test_changed_between_preview_and_confirm_writes_nothing |
| COPYUID required before source deletion | test_safe_move_transport[missing_copyuid] |
| Destination UIDVALIDITY/content verification | test_safe_move_transport[wrong_validity] |
| UID-specific expunge (mutated to plain EXPUNGE) | test_safe_move_transport[None] |
| Refusal to remove from Trash | test_move_capability_and_trash_guard |
| Unknown-token replay reads only (mutated to append again) | test_lost_append_no_retry_and_read_only_replay |
| Explicit From domain for Message-ID (mutated to bare make_msgid) | test_preview_no_write_exact_bytes_and_no_hostname |

Other regression coverage: test_principal_expiry_and_mail_rate_limit; test_injection_all_address_fields; test_body_controls_removed_but_header_looking_text_stays_body; test_update_without_appenduid_transport; test_update_preview_transport_no_mutations; test_cleanup_fault_never_undoes_saved_draft; test_unclassified_append_protocol_error_is_unknown; test_thread_fallback_command_bound_flat_ids. The fallback's maximum is 38 commands per attempt, 76 with one read retry.

Final verification: 735 passed, 49 skipped, 5 deselected; ruff and mypy passed.

The complete test collection is run with a task-local pytest policy: skip tests needing radicale_url/live_url (network, even localhost) and test_a_dirty_tree_is_refused_without_the_override (git init). Real-account integration tests remain deselected by project defaults. IPv4/IPv6 socket connect/bind/sendto are blocked during the final test run. FastMCP's home is redirected to /private/tmp so OAuth tests do not write outside the sandbox. Ruff uses --extend-ignore EXE002; mypy includes the new mail_compose and mail_drafts core modules in its strict list.

MAIL_TOOLS/MAIL_DESIGN changes clarify built scope versus future tools, unknown-create duplicate refusal, faithful header rebuilding, fresh version IDs, read-only reconciliation without cleanup retries, and the changed-subject thread fallback. They do not enable sending or general mailbox write tools.

UNVERIFIED: real-iCloud APPENDUID/COPYUID responses, exact-byte preservation by iCloud, draft rendering/synchronization, safe-copy cleanup behavior and timings. The write path is not deployed. Owner-run scripts/smoke_drafts.py remains the required real check, only with explicit authorization and ICLOUD_TEST_WRITES=yes. Pending tokens, outcomes and unknown-create protection are memory-only and can be lost on restart/eviction. IMAP does not provide an atomic content/flags comparison with COPY/STORE, so other clients may race those checks; the adapter rechecks before source removal and stops on detected changes.
