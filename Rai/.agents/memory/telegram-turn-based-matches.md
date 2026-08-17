---
name: Telegram turn-based matches
description: Match turns must use Telegram dice messages from the bot and the user rather than locally generated user outcomes.
---

A match is turn-based: the bot sends its Telegram dice first, mentions the player, then scores the player’s incoming Telegram dice messages against the stored bot result. A winning player receives the configured multiplier applied to the original stake.

**Why:** User-controlled turns require Telegram to provide the player’s actual dice value; generating or simulating the user result would not match the product behavior.

**How to apply:** Keep the active match state separate from the pre-game challenge, collect one user dice message per required roll, compare normalized Telegram values, and settle the wallet only after the target score is reached.