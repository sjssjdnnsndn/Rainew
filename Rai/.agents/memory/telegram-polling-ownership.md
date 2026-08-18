---
name: Telegram polling ownership
description: Telegram Bot API polling requires a single active consumer for each bot token.
---

Only one long-polling process should run for a Telegram bot token at a time. A stale local/workflow process can keep polling and cause `409 Conflict: terminated by other getUpdates request`, which makes callbacks and messages appear intermittently unresponsive.

**Why:** Telegram delivers updates to one polling consumer; a second consumer interrupts the first rather than sharing updates.

**How to apply:** Before debugging missing callback responses, check for duplicate bot processes and keep one managed workflow as the sole polling owner.