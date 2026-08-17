"""Shared configuration for Telegram emoji games.

Telegram's send_dice API generates the result. This module only describes
the supported emoji, score range, and display names; it never generates a
random result locally.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class EmojiGame:
    key: str
    command: str
    title: str
    emoji: str
    max_value: int


EMOJI_GAMES: dict[str, EmojiGame] = {
    "dice": EmojiGame("dice", "dice", "Dice Battle", "🎲", 6),
    "dart": EmojiGame("dart", "dart", "Dart Battle", "🎯", 6),
    "bowl": EmojiGame("bowl", "bowl", "Bowling Battle", "🎳", 6),
    "ball": EmojiGame("ball", "ball", "Football", "⚽", 5),
    "bask": EmojiGame("bask", "bask", "Basketball Battle", "🏀", 5),
    "slots": EmojiGame("slots", "slots", "Slot Battle", "🎰", 64),
}


def game_for(key: str) -> EmojiGame:
    """Return a configured game or default to the Telegram dice game."""

    return EMOJI_GAMES.get(key, EMOJI_GAMES["dice"])


def score_label(game: EmojiGame, value: int) -> str:
    """Human-readable result text without changing Telegram's outcome."""

    if game.key == "ball":
        return "Goal" if value >= 3 else "Miss"
    if game.key == "bask":
        return "Basket" if value >= 4 else "Miss"
    if game.key == "dart":
        return "Bullseye" if value == 6 else "Hit"
    if game.key == "bowl":
        return "Strike" if value == 6 else "Spare" if value == 5 else "Miss"
    if game.key == "slots":
        return "Jackpot" if value == 64 else "Match" if value in (1, 22, 43) else "Spin"
    return str(value)


def normalize_score(game: EmojiGame, value: int) -> int:
    """Convert game-specific Telegram values into a comparable score."""

    if game.key == "slots":
        # The slot value is still Telegram-provided; this only makes the
        # generic battle comparison fit the 1-6 style point system.
        if value == 64:
            return 6
        if value in (1, 22, 43):
            return 5
        return max(1, min(4, value % 5))
    return value