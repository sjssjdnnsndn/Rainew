"""Raiyka Game Telegram bot.

The game flow mirrors the supplied Telegram screenshots:

    /ball -> wallet -> bet -> points -> mode -> challenge -> result

Practice games use coins. Real-balance games use the same flow but require a
positive balance. Every roll comes from Telegram's send_dice API; this bot
does not call random.random(), seed outcomes, or replace Telegram values.

Balances, user profiles, game history, and broadcasts are stored in MongoDB.
Before enabling real-money play, connect a compliant payment/payout provider
and keep all ledger changes behind server-side review and audit logging.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import MongoClient, ReturnDocument
from telegram import Bot, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from games_emoji import EMOJI_GAMES, EmojiGame, game_for, normalize_score, score_label


LOGGER = logging.getLogger(__name__)
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
MONGODB_URI = os.environ.get("MONGODB_URI", "")
MONGODB_DB_NAME = os.environ.get("MONGODB_DB_NAME", "raiyka")
ADMIN_TELEGRAM_IDS = {
    int(value.strip())
    for value in os.environ.get("ADMIN_TELEGRAM_IDS", "").split(",")
    if value.strip().isdigit()
}

COIN_SYMBOL = "🐱"
DEFAULT_COINS = 100
DAILY_BONUS_COINS = 100
BONUS_TIMEZONE = ZoneInfo("Asia/Kolkata")
MIN_COIN_BET = 50
MIN_DEPOSIT = Decimal("0.50")
MIN_WITHDRAWAL = Decimal("3.00")
DEFAULT_MULTIPLIER = Decimal("1.93")
INITIAL_HOUSE_BALANCE = Decimal("100000.00")
HOUSE_SETTINGS_ID = "house"
BET_OPTIONS = (50, 123, 246)
REAL_BET_OPTIONS = (Decimal("0.50"), Decimal("1.00"), Decimal("2.00"))
PAYMENT_ASSETS = {
    "usdt_trc20": "USDT TRC20",
    "bnb": "BNB",
    "tron": "TRON",
    "sol": "SOL",
    "ltc": "LTC",
    "eth": "ETH",
    "doge": "DOGE",
}
WITHDRAWAL_ASSETS = {
    "usdt_trc20": "USDT TRC20",
    "bnb": "BNB",
}


@dataclass
class GameSession:
    game_key: str
    wallet: str
    bet: Decimal
    target: int
    mode: str
    multiplier: Decimal = DEFAULT_MULTIPLIER


@dataclass
class ActiveMatch:
    session: GameSession
    chat_id: int
    mention: str
    house_reserved: Decimal = Decimal("0.00")
    round_number: int = 0
    user_points: int = 0
    bot_points: int = 0
    bot_rolls: list[int] = field(default_factory=list)
    user_rolls: list[int] = field(default_factory=list)


class MongoStore:
    """MongoDB-backed user, wallet, game history, and admin data store."""

    def __init__(self) -> None:
        if not MONGODB_URI:
            raise RuntimeError("Set MONGODB_URI before starting the bot")
        self.client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=5000)
        self.db = self.client[MONGODB_DB_NAME]
        self.users = self.db["users"]
        self.games = self.db["games"]
        self.broadcasts = self.db["broadcasts"]
        self.balance_adjustments = self.db["balanceAdjustments"]
        self.payment_methods = self.db["paymentMethods"]
        self.deposits = self.db["deposits"]
        self.withdrawals = self.db["withdrawals"]
        self.approved_groups = self.db["approvedGroups"]
        self.system_settings = self.db["systemSettings"]
        self.locks: dict[int, asyncio.Lock] = {}

    def ensure_indexes(self) -> None:
        """Verify MongoDB connectivity and create the indexes used by the bot."""
        self.client.admin.command("ping")
        self.users.create_index("lastSeenAt")
        self.users.create_index("username")
        self.games.create_index([("telegramId", 1), ("createdAt", -1)])
        self.balance_adjustments.create_index([("telegramId", 1), ("createdAt", -1)])
        self.deposits.create_index([("telegramId", 1), ("createdAt", -1)])
        self.deposits.create_index("status")
        self.withdrawals.create_index([("telegramId", 1), ("createdAt", -1)])
        self.withdrawals.create_index("status")
        self.approved_groups.create_index("approvedAt")
        self.system_settings.update_one(
            {"_id": HOUSE_SETTINGS_ID},
            {
                "$setOnInsert": {
                    "houseBalance": self._decimal(INITIAL_HOUSE_BALANCE),
                    "houseReserved": self._decimal(Decimal("0.00")),
                    "createdAt": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )

    @staticmethod
    def _decimal(value: Decimal) -> Any:
        from bson.decimal128 import Decimal128

        return Decimal128(str(value.quantize(Decimal("0.01"))))

    @staticmethod
    def _as_decimal(value: Any) -> Decimal:
        if value is None:
            return Decimal("0.00")
        if hasattr(value, "to_decimal"):
            return value.to_decimal()
        return Decimal(str(value))

    def ensure_user(self, user: Any) -> None:
        now = datetime.now(timezone.utc)
        user_id = str(user.id)
        self.users.update_one(
            {"_id": user_id},
            {
                "$set": {
                    "telegramId": user_id,
                    "username": user.username,
                    "displayName": user.full_name or user.username or user_id,
                    "language": getattr(user, "language_code", None),
                    "lastSeenAt": now,
                },
                "$setOnInsert": {
                    "firstSeenAt": now,
                    "coins": DEFAULT_COINS,
                    "realBalance": self._decimal(Decimal("0.00")),
                    "gamesPlayed": 0,
                    "wins": 0,
                    "losses": 0,
                    "totalWagered": self._decimal(Decimal("0.00")),
                    "totalWon": self._decimal(Decimal("0.00")),
                    "totalLost": self._decimal(Decimal("0.00")),
                    "isBlocked": False,
                },
            },
            upsert=True,
        )

    def ensure_user_id(self, user_id: int) -> None:
        now = datetime.now(timezone.utc)
        self.users.update_one(
            {"_id": str(user_id)},
            {
                "$setOnInsert": {
                    "telegramId": str(user_id),
                    "displayName": str(user_id),
                    "firstSeenAt": now,
                    "lastSeenAt": now,
                    "coins": DEFAULT_COINS,
                    "realBalance": self._decimal(Decimal("0.00")),
                    "gamesPlayed": 0,
                    "wins": 0,
                    "losses": 0,
                    "totalWagered": self._decimal(Decimal("0.00")),
                    "totalWon": self._decimal(Decimal("0.00")),
                    "totalLost": self._decimal(Decimal("0.00")),
                    "isBlocked": False,
                }
            },
            upsert=True,
        )

    def coin_balance(self, user_id: int) -> int:
        self.ensure_user_id(user_id)
        doc = self.users.find_one({"_id": str(user_id)}, {"coins": 1})
        return int((doc or {}).get("coins", DEFAULT_COINS))

    def real_balance(self, user_id: int) -> Decimal:
        self.ensure_user_id(user_id)
        doc = self.users.find_one({"_id": str(user_id)}, {"realBalance": 1})
        return self._as_decimal((doc or {}).get("realBalance"))

    def house_balance(self) -> Decimal:
        doc = self.system_settings.find_one({"_id": HOUSE_SETTINGS_ID})
        return self._as_decimal((doc or {}).get("houseBalance"))

    def reserve_house_payout(self, amount: Decimal) -> bool:
        amount = amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        result = self.system_settings.update_one(
            {
                "_id": HOUSE_SETTINGS_ID,
                "$expr": {
                    "$gte": [
                        {"$subtract": ["$houseBalance", "$houseReserved"]},
                        self._decimal(amount),
                    ]
                },
            },
            {"$inc": {"houseReserved": self._decimal(amount)}},
        )
        return result.modified_count == 1

    def release_house_payout(self, amount: Decimal) -> None:
        amount = amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        self.system_settings.update_one(
            {"_id": HOUSE_SETTINGS_ID},
            {"$inc": {"houseReserved": self._decimal(-amount)}},
        )

    def settle_house_game(
        self,
        won: bool,
        bet: Decimal,
        payout: Decimal,
        reserved_payout: Decimal,
    ) -> None:
        delta = (bet - payout) if won else bet
        self.system_settings.update_one(
            {"_id": HOUSE_SETTINGS_ID},
            {
                "$inc": {
                    "houseBalance": self._decimal(delta),
                    "houseReserved": self._decimal(-reserved_payout),
                }
            },
        )

    def is_group_approved(self, chat_id: int) -> bool:
        return self.approved_groups.find_one({"_id": str(chat_id)}) is not None

    def approve_group(self, chat: Any, admin_id: int, reference: str) -> None:
        self.approved_groups.update_one(
            {"_id": str(chat.id)},
            {
                "$set": {
                    "chatId": str(chat.id),
                    "title": chat.title or str(chat.id),
                    "username": getattr(chat, "username", None),
                    "type": chat.type,
                    "reference": reference,
                    "approvedBy": str(admin_id),
                    "approvedAt": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )

    def approved_group_list(self) -> list[dict[str, Any]]:
        return list(self.approved_groups.find().sort("approvedAt", -1))

    def remove_approved_group(self, chat_id: str) -> bool:
        return self.approved_groups.delete_one({"_id": str(chat_id)}).deleted_count == 1

    def claim_daily_bonus(self, user_id: int) -> bool:
        self.ensure_user_id(user_id)
        today = datetime.now(BONUS_TIMEZONE).date().isoformat()
        result = self.users.update_one(
            {
                "_id": str(user_id),
                "lastDailyBonusDate": {"$ne": today},
            },
            {
                "$inc": {"coins": DAILY_BONUS_COINS},
                "$set": {"lastDailyBonusDate": today},
            },
        )
        return result.modified_count == 1

    def lock_for(self, user_id: int) -> asyncio.Lock:
        return self.locks.setdefault(user_id, asyncio.Lock())

    def debit(self, user_id: int, wallet: str, amount: Decimal) -> bool:
        self.ensure_user_id(user_id)
        if wallet == "coins":
            value = int(amount)
            result = self.users.update_one(
                {"_id": str(user_id), "coins": {"$gte": value}},
                {"$inc": {"coins": -value}},
            )
            return result.modified_count == 1

        result = self.users.update_one(
            {"_id": str(user_id), "realBalance": {"$gte": self._decimal(amount)}},
            {"$inc": {"realBalance": self._decimal(-amount)}},
        )
        return result.modified_count == 1

    def credit(self, user_id: int, wallet: str, amount: Decimal) -> None:
        self.ensure_user_id(user_id)
        if wallet == "coins":
            self.users.update_one(
                {"_id": str(user_id)}, {"$inc": {"coins": int(amount)}}
            )
        else:
            self.users.update_one(
                {"_id": str(user_id)},
                {"$inc": {"realBalance": self._decimal(amount)}},
            )

    def record_game(
        self, user_id: int, session: GameSession, won: bool, payout: Decimal
    ) -> None:
        self.ensure_user_id(user_id)
        wager = session.bet if session.wallet == "real" else Decimal("0.00")
        won_amount = payout if won and session.wallet == "real" else Decimal("0.00")
        lost_amount = session.bet if not won and session.wallet == "real" else Decimal("0.00")
        self.users.update_one(
            {"_id": str(user_id)},
            {
                "$inc": {
                    "gamesPlayed": 1,
                    "wins": 1 if won else 0,
                    "losses": 0 if won else 1,
                    "totalWagered": self._decimal(wager),
                    "totalWon": self._decimal(won_amount),
                    "totalLost": self._decimal(lost_amount),
                },
                "$set": {"lastSeenAt": datetime.now(timezone.utc)},
            },
        )
        self.games.insert_one(
            {
                "telegramId": str(user_id),
                "game": session.game_key,
                "wallet": session.wallet,
                "bet": self._decimal(session.bet),
                "multiplier": self._decimal(session.multiplier),
                "outcome": "win" if won else "loss",
                "createdAt": datetime.now(timezone.utc),
            }
        )

    def dashboard(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        active_since = now - timedelta(hours=24)
        total_users = self.users.count_documents({})
        active_users = self.users.count_documents({"lastSeenAt": {"$gte": active_since}})
        totals = next(
            self.users.aggregate(
                [
                    {
                        "$group": {
                            "_id": None,
                            "coinBalance": {"$sum": "$coins"},
                            "realBalance": {"$sum": "$realBalance"},
                            "totalWagered": {"$sum": "$totalWagered"},
                            "totalPayouts": {"$sum": "$totalWon"},
                            "totalGames": {"$sum": "$gamesPlayed"},
                        }
                    }
                ]
            ),
            {},
        )
        recent = [
            self._summary(doc)
            for doc in self.users.find().sort("lastSeenAt", -1).limit(5)
        ]
        return {
            "totalUsers": total_users,
            "activeUsers24h": active_users,
            "totalGames": int(totals.get("totalGames", 0)),
            "totalWagered": float(self._as_decimal(totals.get("totalWagered"))),
            "totalPayouts": float(self._as_decimal(totals.get("totalPayouts"))),
            "coinBalance": int(totals.get("coinBalance", 0)),
            "realBalance": float(self._as_decimal(totals.get("realBalance"))),
            "pendingDeposits": self.deposits.count_documents({"status": "processing"}),
            "pendingWithdrawals": self.withdrawals.count_documents({"status": "processing"}),
            "recentUsers": recent,
        }

    def _summary(self, doc: dict[str, Any]) -> dict[str, Any]:
        return {
            "telegramId": str(doc.get("telegramId", doc.get("_id"))),
            "username": doc.get("username"),
            "displayName": doc.get("displayName", "Unknown"),
            "coins": int(doc.get("coins", 0)),
            "realBalance": float(self._as_decimal(doc.get("realBalance"))),
            "gamesPlayed": int(doc.get("gamesPlayed", 0)),
            "wins": int(doc.get("wins", 0)),
            "lastSeenAt": (
                doc["lastSeenAt"].isoformat() if doc.get("lastSeenAt") else None
            ),
        }

    def list_users(self, search: str = "", limit: int = 10) -> list[dict[str, Any]]:
        query: dict[str, Any] = {}
        if search:
            safe = re.escape(search[:80])
            query = {
                "$or": [
                    {"telegramId": {"$regex": safe, "$options": "i"}},
                    {"username": {"$regex": safe, "$options": "i"}},
                    {"displayName": {"$regex": safe, "$options": "i"}},
                ]
            }
        return [
            self._summary(doc)
            for doc in self.users.find(query).sort("lastSeenAt", -1).limit(limit)
        ]

    def user_detail(self, user_id: str) -> dict[str, Any] | None:
        doc = self.users.find_one({"_id": str(user_id)})
        if not doc:
            return None
        result = self._summary(doc)
        result.update(
            {
                "firstSeenAt": (
                    doc["firstSeenAt"].isoformat() if doc.get("firstSeenAt") else None
                ),
                "language": doc.get("language"),
                "isBlocked": bool(doc.get("isBlocked", False)),
                "totalWagered": float(self._as_decimal(doc.get("totalWagered"))),
                "totalWon": float(self._as_decimal(doc.get("totalWon"))),
                "totalLost": float(self._as_decimal(doc.get("totalLost"))),
                "games": [
                    {
                        "game": game.get("game", ""),
                        "wallet": game.get("wallet", ""),
                        "bet": float(self._as_decimal(game.get("bet"))),
                        "multiplier": float(self._as_decimal(game.get("multiplier"))),
                        "outcome": game.get("outcome", ""),
                        "createdAt": game["createdAt"].isoformat(),
                    }
                    for game in self.games.find({"telegramId": str(user_id)})
                    .sort("createdAt", -1)
                    .limit(20)
                ],
            }
        )
        return result

    def adjust_balance(
        self,
        user_id: str,
        wallet: str,
        amount: Decimal,
        admin_id: int | None = None,
    ) -> dict[str, Any] | None:
        self.ensure_user_id(int(user_id))
        field = "coins" if wallet == "coins" else "realBalance"
        increment: Any = int(amount) if wallet == "coins" else self._decimal(amount)
        if wallet == "coins":
            filter_query: dict[str, Any] = {"_id": str(user_id)}
            if amount < 0:
                filter_query["coins"] = {"$gte": abs(int(amount))}
        else:
            filter_query = {"_id": str(user_id)}
            if amount < 0:
                filter_query["realBalance"] = {"$gte": self._decimal(abs(amount))}
        result = self.users.update_one(filter_query, {"$inc": {field: increment}})
        if result.modified_count != 1:
            return None
        self.balance_adjustments.insert_one(
            {
                "telegramId": str(user_id),
                "adminId": str(admin_id) if admin_id is not None else None,
                "wallet": wallet,
                "amount": int(amount) if wallet == "coins" else self._decimal(amount),
                "reason": "admin_adjustment",
                "createdAt": datetime.now(timezone.utc),
            }
        )
        return self.user_detail(user_id)

    def user_ids(self, audience: str) -> list[int]:
        query: dict[str, Any] = {}
        if audience == "active":
            query["lastSeenAt"] = {"$gte": datetime.now(timezone.utc) - timedelta(days=7)}
        return [int(doc["_id"]) for doc in self.users.find(query, {"_id": 1})]

    def save_broadcast(
        self,
        admin_id: int,
        message: str,
        audience: str,
        sent: int,
        failed: int,
        content_type: str = "text",
    ) -> None:
        self.broadcasts.insert_one(
            {
                "adminId": str(admin_id),
                "message": message,
                "contentType": content_type,
                "audience": audience,
                "sent": sent,
                "failed": failed,
                "createdAt": datetime.now(timezone.utc),
            }
        )

    def payment_method(self, asset: str) -> dict[str, Any]:
        doc = self.payment_methods.find_one({"asset": asset}) or {}
        return {
            "asset": asset,
            "label": PAYMENT_ASSETS.get(asset, asset),
            "address": doc.get("address"),
            "updatedAt": doc.get("updatedAt"),
        }

    def set_payment_address(self, asset: str, address: str, admin_id: int) -> None:
        self.payment_methods.update_one(
            {"asset": asset},
            {
                "$set": {
                    "asset": asset,
                    "address": address.strip(),
                    "updatedAt": datetime.now(timezone.utc),
                    "updatedBy": str(admin_id),
                }
            },
            upsert=True,
        )

    def create_deposit(self, user: Any, asset: str, amount: Decimal) -> str:
        now = datetime.now(timezone.utc)
        result = self.deposits.insert_one(
            {
                "telegramId": str(user.id),
                "username": user.username,
                "displayName": user.full_name or user.username or str(user.id),
                "asset": asset,
                "amount": self._decimal(amount),
                "status": "awaiting_confirmation",
                "createdAt": now,
            }
        )
        return str(result.inserted_id)

    @staticmethod
    def _object_id(value: str) -> ObjectId | None:
        try:
            return ObjectId(value)
        except Exception:
            return None

    def confirm_deposit(self, deposit_id: str, user_id: int) -> dict[str, Any] | None:
        object_id = self._object_id(deposit_id)
        if object_id is None:
            return None
        return self.deposits.find_one_and_update(
            {
                "_id": object_id,
                "telegramId": str(user_id),
                "status": "awaiting_confirmation",
            },
            {
                "$set": {
                    "status": "processing",
                    "confirmedAt": datetime.now(timezone.utc),
                }
            },
            return_document=ReturnDocument.AFTER,
        )

    def _request_summary(self, doc: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(doc.get("_id")),
            "telegramId": str(doc.get("telegramId")),
            "username": doc.get("username"),
            "displayName": doc.get("displayName", "Unknown"),
            "asset": doc.get("asset", ""),
            "amount": self._as_decimal(doc.get("amount")),
            "status": doc.get("status", ""),
        }

    def approve_deposit(self, deposit_id: str, admin_id: int) -> dict[str, Any] | None:
        object_id = self._object_id(deposit_id)
        if object_id is None:
            return None
        doc = self.deposits.find_one_and_update(
            {"_id": object_id, "status": "processing"},
            {
                "$set": {
                    "status": "approved",
                    "reviewedAt": datetime.now(timezone.utc),
                    "reviewedBy": str(admin_id),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if not doc:
            return None
        amount = self._as_decimal(doc.get("amount"))
        self.users.update_one(
            {"_id": str(doc["telegramId"])},
            {"$inc": {"realBalance": self._decimal(amount)}},
        )
        self.balance_adjustments.insert_one(
            {
                "telegramId": str(doc["telegramId"]),
                "adminId": str(admin_id),
                "wallet": "real",
                "amount": self._decimal(amount),
                "reason": "deposit_approved",
                "requestId": str(doc["_id"]),
                "createdAt": datetime.now(timezone.utc),
            }
        )
        return self._request_summary(doc)

    def reject_deposit(self, deposit_id: str, admin_id: int) -> dict[str, Any] | None:
        object_id = self._object_id(deposit_id)
        if object_id is None:
            return None
        doc = self.deposits.find_one_and_update(
            {"_id": object_id, "status": "processing"},
            {
                "$set": {
                    "status": "rejected",
                    "reviewedAt": datetime.now(timezone.utc),
                    "reviewedBy": str(admin_id),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        return self._request_summary(doc) if doc else None

    def create_withdrawal(
        self, user: Any, amount: Decimal, asset: str, address: str
    ) -> str | None:
        user_id = str(user.id)
        debit_result = self.users.update_one(
            {"_id": user_id, "realBalance": {"$gte": self._decimal(amount)}},
            {"$inc": {"realBalance": self._decimal(-amount)}},
        )
        if debit_result.modified_count != 1:
            return None
        try:
            result = self.withdrawals.insert_one(
                {
                    "telegramId": user_id,
                    "username": user.username,
                    "displayName": user.full_name or user.username or user_id,
                    "asset": asset,
                    "amount": self._decimal(amount),
                    "address": address.strip(),
                    "status": "processing",
                    "createdAt": datetime.now(timezone.utc),
                }
            )
        except Exception:
            self.users.update_one(
                {"_id": user_id},
                {"$inc": {"realBalance": self._decimal(amount)}},
            )
            raise
        return str(result.inserted_id)

    def approve_withdrawal(self, withdrawal_id: str, admin_id: int) -> dict[str, Any] | None:
        object_id = self._object_id(withdrawal_id)
        if object_id is None:
            return None
        doc = self.withdrawals.find_one_and_update(
            {"_id": object_id, "status": "processing"},
            {
                "$set": {
                    "status": "approved",
                    "reviewedAt": datetime.now(timezone.utc),
                    "reviewedBy": str(admin_id),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        return self._request_summary(doc) if doc else None

    def reject_withdrawal(
        self, withdrawal_id: str, admin_id: int
    ) -> dict[str, Any] | None:
        object_id = self._object_id(withdrawal_id)
        if object_id is None:
            return None
        doc = self.withdrawals.find_one_and_update(
            {"_id": object_id, "status": "processing"},
            {
                "$set": {
                    "status": "rejected",
                    "reviewedAt": datetime.now(timezone.utc),
                    "reviewedBy": str(admin_id),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if not doc:
            return None
        amount = self._as_decimal(doc.get("amount"))
        self.users.update_one(
            {"_id": str(doc["telegramId"])},
            {"$inc": {"realBalance": self._decimal(amount)}},
        )
        self.balance_adjustments.insert_one(
            {
                "telegramId": str(doc["telegramId"]),
                "adminId": str(admin_id),
                "wallet": "real",
                "amount": self._decimal(amount),
                "reason": "withdrawal_rejected_refund",
                "requestId": str(doc["_id"]),
                "createdAt": datetime.now(timezone.utc),
            }
        )
        return self._request_summary(doc)


WALLETS = MongoStore()
SESSIONS: dict[int, GameSession] = {}
ACTIVE_MATCHES: dict[int, ActiveMatch] = {}
ADMIN_ACTIONS: dict[int, str] = {}
USER_ACTIONS: dict[int, str] = {}


def money(value: Decimal) -> str:
    return f"${value.quantize(Decimal('0.01')):.2f}"


def callback_keyboard(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


def main_keyboard(user_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🎮 Play", callback_data="play")],
        [
            InlineKeyboardButton("💸 Withdraw", callback_data="withdraw"),
            InlineKeyboardButton("💰 Deposit", callback_data="deposit"),
        ],
        [
            InlineKeyboardButton("👤 Profile", callback_data="profile"),
            InlineKeyboardButton("🎁 Bonuses", callback_data="bonuses"),
        ],
    ]
    if user_id in ADMIN_TELEGRAM_IDS:
        rows.append([InlineKeyboardButton("🛠 Admin panel", callback_data="admin|home")])
    return callback_keyboard(rows)


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in ADMIN_TELEGRAM_IDS


def is_group_chat(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type in {"group", "supergroup"})


def can_play_in_chat(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and is_group_chat(update) and WALLETS.is_group_approved(chat.id))


async def send_play_access_message(update: Update) -> None:
    await send_or_edit(
        update,
        "⛔ <b>This group is not approved for games.</b>\n\n"
        "Ask the bot administrator to approve this group from the admin panel.",
    )


def group_reference(value: str) -> str:
    value = value.strip()
    if re.fullmatch(r"-?\d+", value):
        return value
    if value.startswith("@"):
        return value
    match = re.fullmatch(r"https?://t\.me/([A-Za-z0-9_]+)(?:/.*)?/?", value)
    if match:
        return f"@{match.group(1)}"
    raise ValueError


def asset_label(asset: str) -> str:
    return PAYMENT_ASSETS.get(asset, asset.upper())


def admin_keyboard() -> InlineKeyboardMarkup:
    return callback_keyboard(
        [
            [
                InlineKeyboardButton("📊 Statistics", callback_data="admin|stats"),
                InlineKeyboardButton("👥 Users", callback_data="admin|users"),
            ],
            [InlineKeyboardButton("📣 Broadcast", callback_data="admin|broadcast")],
            [InlineKeyboardButton("💳 Payment settings", callback_data="admin|payments")],
            [InlineKeyboardButton("👥 Approved groups", callback_data="admin|groups")],
            [InlineKeyboardButton("⬅ Main menu", callback_data="home")],
        ]
    )


def payment_assets_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    assets = list(PAYMENT_ASSETS.items())
    for index in range(0, len(assets), 2):
        rows.append(
            [
                InlineKeyboardButton(
                    label,
                    callback_data=f"dep|{asset}",
                )
                for asset, label in assets[index : index + 2]
            ]
        )
    rows.append([InlineKeyboardButton("⬅ Back", callback_data="home")])
    return callback_keyboard(rows)


def withdrawal_assets_keyboard() -> InlineKeyboardMarkup:
    return callback_keyboard(
        [
            [
                InlineKeyboardButton(
                    label, callback_data=f"withdraw|asset|{asset}"
                )
                for asset, label in WITHDRAWAL_ASSETS.items()
            ],
            [InlineKeyboardButton("⬅ Back", callback_data="home")],
        ]
    )


def admin_payment_settings_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                label,
                callback_data=f"admin|payment|{asset}",
            )
        ]
        for asset, label in PAYMENT_ASSETS.items()
    ]
    rows.append([InlineKeyboardButton("⬅ Admin panel", callback_data="admin|home")])
    return callback_keyboard(rows)


def admin_payment_asset_keyboard(asset: str) -> InlineKeyboardMarkup:
    return callback_keyboard(
        [
            [
                InlineKeyboardButton(
                    "✏️ Set address", callback_data=f"admin|payment|address|{asset}"
                )
            ],
            [
                InlineKeyboardButton(
                    "⬅ Payment settings", callback_data="admin|payments"
                )
            ],
        ]
    )


def games_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    games = list(EMOJI_GAMES.values())
    for index in range(0, len(games), 2):
        pair = games[index : index + 2]
        rows.append(
            [
                InlineKeyboardButton(
                    f"{game.emoji} {game.title.replace(' Battle', '')}",
                    callback_data=f"g|{game.key}",
                )
                for game in pair
            ]
        )
    rows.append([InlineKeyboardButton("⬅ Back", callback_data="home")])
    return callback_keyboard(rows)


def game_intro_keyboard(game: EmojiGame, user_id: int) -> InlineKeyboardMarkup:
    coin_balance = WALLETS.coin_balance(user_id)
    rows = [
        [InlineKeyboardButton("ℹ️ How to play", callback_data=f"help|{game.key}")],
        [
            InlineKeyboardButton(
                f"{COIN_SYMBOL} 50", callback_data=f"b|{game.key}|coins|50"
            ),
            InlineKeyboardButton(
                f"{COIN_SYMBOL} 123", callback_data=f"b|{game.key}|coins|123"
            ),
        ],
        [
            InlineKeyboardButton(
                f"{COIN_SYMBOL} 246", callback_data=f"b|{game.key}|coins|246"
            )
        ],
        [InlineKeyboardButton("✏️ Custom coin bet", callback_data=f"custom|{game.key}|coins")],
        [InlineKeyboardButton("💵 Real balance", callback_data=f"wallet|{game.key}|real")],
    ]
    return callback_keyboard(rows)


def real_balance_keyboard(game: EmojiGame, user_id: int) -> InlineKeyboardMarkup:
    balance = WALLETS.real_balance(user_id)
    if balance <= 0:
        rows = [
            [InlineKeyboardButton("ℹ️ How to play", callback_data=f"help|{game.key}")],
            [InlineKeyboardButton(f"{COIN_SYMBOL} Coins", callback_data=f"wallet|{game.key}|coins")],
            [InlineKeyboardButton("💰 Deposit", callback_data="deposit")],
        ]
    else:
        rows = [
            [InlineKeyboardButton("ℹ️ How to play", callback_data=f"help|{game.key}")],
            [
                InlineKeyboardButton(
                    money(amount), callback_data=f"b|{game.key}|real|{amount}"
                )
                for amount in REAL_BET_OPTIONS
            ],
            [InlineKeyboardButton("✏️ Custom real bet", callback_data=f"custom|{game.key}|real")],
            [InlineKeyboardButton(f"{COIN_SYMBOL} Coins", callback_data=f"wallet|{game.key}|coins")],
            [InlineKeyboardButton("💰 Deposit", callback_data="deposit")],
        ]
    return callback_keyboard(rows)


def points_keyboard(game_key: str, wallet: str, bet: Decimal) -> InlineKeyboardMarkup:
    prefix = f"p|{game_key}|{wallet}|{bet}"
    return callback_keyboard(
        [
            [InlineKeyboardButton("First to 1 point", callback_data=f"{prefix}|1")],
            [InlineKeyboardButton("First to 2 points", callback_data=f"{prefix}|2")],
            [InlineKeyboardButton("First to 3 points", callback_data=f"{prefix}|3")],
            [InlineKeyboardButton("⬅ Back", callback_data=f"g|{game_key}")],
        ]
    )


def mode_keyboard(game_key: str, wallet: str, bet: Decimal, target: int) -> InlineKeyboardMarkup:
    prefix = f"m|{game_key}|{wallet}|{bet}|{target}"
    return callback_keyboard(
        [
            [
                InlineKeyboardButton("Normal", callback_data=f"{prefix}|normal"),
                InlineKeyboardButton("Crazy", callback_data=f"{prefix}|crazy"),
            ],
            [
                InlineKeyboardButton("Double", callback_data=f"{prefix}|double"),
                InlineKeyboardButton("Double Crazy", callback_data=f"{prefix}|double_crazy"),
            ],
            [
                InlineKeyboardButton("Triple", callback_data=f"{prefix}|triple"),
                InlineKeyboardButton("Triple Crazy", callback_data=f"{prefix}|triple_crazy"),
            ],
            [InlineKeyboardButton("🗑 Delete", callback_data=f"g|{game_key}")],
        ]
    )


def mode_title(mode: str) -> str:
    return {
        "normal": "Normal",
        "crazy": "Crazy",
        "double": "Double",
        "double_crazy": "Double Crazy",
        "triple": "Triple",
        "triple_crazy": "Triple Crazy",
    }.get(mode, mode.title())


def mode_rolls(mode: str) -> int:
    return 3 if mode.startswith("triple") else 2 if mode.startswith("double") else 1


def is_crazy(mode: str) -> bool:
    return mode.endswith("crazy")


def bet_text(session: GameSession) -> str:
    if session.wallet == "coins":
        return f"{session.bet:.0f} {COIN_SYMBOL}"
    return money(session.bet)


async def send_or_edit(
    update: Update,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    query = update.callback_query
    if query:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="HTML")
    elif update.message:
        await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="HTML")


async def show_game(update: Update, game_key: str) -> None:
    user_id = update.effective_user.id
    game = game_for(game_key)
    coins = WALLETS.coin_balance(user_id)
    await send_or_edit(
        update,
        f"{game.emoji} <b>{game.title}</b>\n\n"
        "⬆ Choose a bet or enter your own\n"
        f"Minimum bet - {MIN_COIN_BET}{COIN_SYMBOL}\n\n"
        f"🔘 Current coin balance {coins}\n{COIN_SYMBOL}",
        game_intro_keyboard(game, user_id),
    )


async def show_wallet(update: Update, game_key: str, wallet: str) -> None:
    user_id = update.effective_user.id
    game = game_for(game_key)
    if wallet == "coins":
        await show_game(update, game_key)
        return

    balance = WALLETS.real_balance(user_id)
    if balance <= 0:
        text = (
            f"{game.emoji} <b>{game.title}</b>\n\n"
            "⚠️ Not enough funds to play\n\n"
            f"🔘 Current balance: {money(balance)}"
        )
    else:
        text = (
            f"{game.emoji} <b>{game.title}</b>\n\n"
            "⬆ Choose a real-balance bet\n\n"
            f"🔘 Current balance: {money(balance)}"
        )
    await send_or_edit(update, text, real_balance_keyboard(game, user_id))


async def show_points(
    update: Update, game_key: str, wallet: str, bet: Decimal
) -> None:
    game = game_for(game_key)
    await send_or_edit(
        update,
        f"{game.emoji} <b>{game.title}</b>\n\n"
        "⚽ Select the number of points\n"
        "needed to win\n\n"
        "<i>ℹ️ First to reach the selected\n"
        "number of points wins the match</i>",
        points_keyboard(game_key, wallet, bet),
    )


async def show_modes(
    update: Update, game_key: str, wallet: str, bet: Decimal, target: int
) -> None:
    game = game_for(game_key)
    await send_or_edit(
        update,
        f"{game.emoji} <b>{game.title}</b>\n\n"
        "⚽ <b>Select game mode</b>\n\n"
        "<i>Normal mode: Highest value wins\n"
        "Crazy mode: Lowest value wins\n"
        "Double mode: 2 emojis are rolled in 1 round\n"
        "Triple mode: 3 emojis are rolled in 1 round</i>",
        mode_keyboard(game_key, wallet, bet, target),
    )


async def show_challenge(update: Update, session: GameSession) -> None:
    game = game_for(session.game_key)
    wallet_label = "coins" if session.wallet == "coins" else "real balance"
    await send_or_edit(
        update,
        f"{game.emoji} <b>{game.title}</b>\n\n"
        f"Bet: {bet_text(session)}\n"
        f"Multiplier: <b>×{session.multiplier:.2f}</b>\n"
        f"Mode: {mode_title(session.mode)} - First to {session.target} point\n\n"
        f"<i>Bot will roll first. After that, you will be tagged to send "
        f"your {game.emoji} turn.</i>\n\n"
        f"Wallet: {wallet_label}",
        callback_keyboard(
            [
                [InlineKeyboardButton("🤖 Play against bot", callback_data="start_game")],
                [InlineKeyboardButton("❌ Cancel game", callback_data=f"cancel|{session.game_key}")],
            ]
        ),
    )


async def help_text(update: Update, game_key: str) -> None:
    game = game_for(game_key)
    await send_or_edit(
        update,
        f"ℹ️ <b>How to play {game.title}</b>\n\n"
        "1. Choose coins for practice or Real balance.\n"
        "2. Choose your bet and the target points.\n"
        "3. Pick a game mode.\n"
        "4. You and the bot roll Telegram emoji.\n"
        "5. The mode decides whether the highest or lowest score wins.\n\n"
        "The result is received from Telegram's server-side emoji game API. "
        "This bot does not generate or alter roll values.",
        callback_keyboard([[InlineKeyboardButton("⬅ Back", callback_data=f"g|{game_key}")]]),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    WALLETS.ensure_user(user)
    await update.message.reply_text(
        f"🐱 Welcome to <b>Raiyka Game</b>\n\n"
        "Practice with coins or play with your real balance.\n"
        "Practice coins cannot be withdrawn.\n\n"
        f"🎮 Practice coins: {WALLETS.coin_balance(user.id)}\n"
        f"🎁 Daily bonus: +{DAILY_BONUS_COINS} coins\n"
        f"💵 Real balance: {money(WALLETS.real_balance(user.id))}",
        reply_markup=main_keyboard(user.id),
        parse_mode="HTML",
    )


async def play(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_play_in_chat(update):
        await send_play_access_message(update)
        return
    await update.message.reply_text(
        "🎮 <b>Choose a game:</b>", reply_markup=games_keyboard(), parse_mode="HTML"
    )


async def house_balance_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await update.message.reply_text(
        "🏦 <b>House balance</b>\n\n"
        f"Current house balance: <b>{money(WALLETS.house_balance())}</b>",
        parse_mode="HTML",
    )


async def game_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_play_in_chat(update):
        await send_play_access_message(update)
        return
    WALLETS.ensure_user(update.effective_user)
    command = update.message.text.split()[0].lstrip("/").split("@")[0]
    if context.args:
        wallet = "coins"
        raw_bet = context.args[0]
        if context.args[0].lower() == "real" and len(context.args) > 1:
            wallet = "real"
            raw_bet = context.args[1]
        try:
            bet = Decimal(raw_bet)
        except Exception:
            await update.message.reply_text(
                "❌ Invalid bet.\nExample: /ball 75\n"
                "Real balance: /ball real 1.50"
            )
            return
        minimum = Decimal(MIN_COIN_BET if wallet == "coins" else "0.50")
        if bet < minimum or (wallet == "coins" and bet != bet.to_integral_value()):
            await update.message.reply_text(
                f"❌ Minimum bet is {MIN_COIN_BET}{COIN_SYMBOL} for coins "
                "or $0.50 for real balance."
            )
            return
        user_id = update.effective_user.id
        if wallet == "coins" and WALLETS.coin_balance(user_id) < int(bet):
            await update.message.reply_text(
                f"⚠️ Not enough coins. Current balance: "
                f"{WALLETS.coin_balance(user_id)}{COIN_SYMBOL}"
            )
            return
        if wallet == "real" and WALLETS.real_balance(user_id) < bet:
            await show_wallet(update, command, wallet)
            return
        await show_points(update, command, bet=bet, wallet=wallet)
        return
    await show_game(update, command)


async def deposit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_or_edit(
        update,
        "💰 <b>Deposit</b>\n\n"
        "Choose the crypto you want to use.\n"
        f"Minimum deposit: <b>{money(MIN_DEPOSIT)}</b>\n"
        "There is no maximum deposit limit.",
        payment_assets_keyboard(),
    )


async def deposit_amount_prompt(
    update: Update, asset: str, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    USER_ACTIONS[user_id] = f"deposit_amount:{asset}"
    await send_or_edit(
        update,
        f"💰 <b>{html.escape(asset_label(asset))} deposit</b>\n\n"
        f"How much do you want to deposit?\n"
        f"Minimum: <b>{money(MIN_DEPOSIT)}</b>\n"
        "Send the amount in USD, for example: <code>10.50</code>",
    )


async def send_payment_details(
    update: Update, context: ContextTypes.DEFAULT_TYPE, deposit_id: str
) -> None:
    deposit_doc = WALLETS.deposits.find_one({"_id": WALLETS._object_id(deposit_id)})
    if not deposit_doc:
        await send_or_edit(update, "This deposit request has expired.")
        return
    asset = str(deposit_doc["asset"])
    method = WALLETS.payment_method(asset)
    if not method.get("address"):
        await send_or_edit(
            update,
            f"⚠️ {html.escape(asset_label(asset))} is not configured yet. "
            "Please try again later.",
            callback_keyboard([[InlineKeyboardButton("⬅ Back", callback_data="deposit")]]),
        )
        return

    amount = WALLETS._as_decimal(deposit_doc["amount"])
    text = (
        f"💳 <b>Deposit {html.escape(asset_label(asset))}</b>\n\n"
        f"Amount: <b>{money(amount)}</b>\n"
        f"Address:\n<code>{html.escape(str(method['address']))}</code>\n\n"
        "Send the exact amount to this address. "
        "After sending the deposit, press Confirm deposit below — "
        "do not press it before sending."
    )
    markup = callback_keyboard(
        [
            [InlineKeyboardButton("✅ Confirm deposit", callback_data=f"deposit|confirm|{deposit_id}")],
            [InlineKeyboardButton("❌ Cancel", callback_data="deposit")],
        ]
    )
    query = update.callback_query
    if query:
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
    elif update.message:
        await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")


async def withdrawal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    USER_ACTIONS[update.effective_user.id] = "withdraw_amount"
    await send_or_edit(
        update,
        "💸 <b>Withdrawal</b>\n\n"
        f"How much do you want to withdraw?\n"
        f"Minimum withdrawal: <b>{money(MIN_WITHDRAWAL)}</b>\n"
        f"Current real balance: <b>{money(WALLETS.real_balance(update.effective_user.id))}</b>\n\n"
        "Send the amount in USD, for example: <code>5</code>",
    )


async def bonuses(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if WALLETS.claim_daily_bonus(user_id):
        text = (
            f"🎁 <b>Daily bonus claimed!</b>\n\n"
            f"+{DAILY_BONUS_COINS} {COIN_SYMBOL} practice coins added.\n"
            f"Your coin balance: <b>{WALLETS.coin_balance(user_id)}</b>\n\n"
            "These coins are for practice only and cannot be withdrawn."
        )
    else:
        text = (
            "🎁 <b>Daily bonus already claimed</b>\n\n"
            "Come back tomorrow for another "
            f"+{DAILY_BONUS_COINS} {COIN_SYMBOL}."
        )
    await send_or_edit(
        update,
        text,
        callback_keyboard([[InlineKeyboardButton("⬅ Main menu", callback_data="home")]]),
    )


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await send_or_edit(
        update,
        f"👤 <b>Profile</b>\n\n"
        f"Name: {html.escape(user.full_name)}\n"
        f"ID: <code>{user.id}</code>\n"
        f"Practice coins: {WALLETS.coin_balance(user.id)}\n"
        f"Real balance: {money(WALLETS.real_balance(user.id))}",
        callback_keyboard([[InlineKeyboardButton("⬅ Back", callback_data="home")]]),
    )


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await send_or_edit(update, "⛔ You are not authorized to open the admin panel.")
        return
    await send_or_edit(
        update,
        "🛠 <b>Raiyka Admin Panel</b>\n\n"
        "Manage bot statistics, users, balances, and Telegram broadcasts.",
        admin_keyboard(),
    )


async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    stats = WALLETS.dashboard()
    await send_or_edit(
        update,
        "📊 <b>Raiyka Statistics</b>\n\n"
        f"Users: <b>{stats['totalUsers']}</b>\n"
        f"Active in 24h: <b>{stats['activeUsers24h']}</b>\n"
        f"Games played: <b>{stats['totalGames']}</b>\n"
        f"Real wagered: <b>{money(Decimal(str(stats['totalWagered'])))}</b>\n"
        f"Real payouts: <b>{money(Decimal(str(stats['totalPayouts'])))}</b>\n"
        f"Coins in circulation: <b>{stats['coinBalance']}</b>\n"
        f"Real balance total: <b>{money(Decimal(str(stats['realBalance'])))}</b>\n"
        f"Pending deposits: <b>{stats['pendingDeposits']}</b>\n"
        f"Pending withdrawals: <b>{stats['pendingWithdrawals']}</b>",
        callback_keyboard(
            [
                [InlineKeyboardButton("🔄 Refresh", callback_data="admin|stats")],
                [InlineKeyboardButton("⬅ Admin panel", callback_data="admin|home")],
            ]
        ),
    )


async def admin_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    groups = WALLETS.approved_group_list()
    lines = ["👥 <b>Approved groups</b>", ""]
    rows: list[list[InlineKeyboardButton]] = []
    if not groups:
        lines.append("No groups approved yet.")
    else:
        for group in groups:
            title = html.escape(str(group.get("title") or group.get("_id")))
            username = (
                f"@{html.escape(group['username'])}"
                if group.get("username")
                else "private group"
            )
            lines.append(f"• <b>{title}</b> · {username}")
            lines.append(f"  ID: <code>{html.escape(str(group.get('_id')))}</code>")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"❌ Remove {str(group.get('title') or group.get('_id'))[:24]}",
                        callback_data=f"admin|group|remove|{group.get('_id')}",
                    )
                ]
            )
    rows.extend(
        [
            [InlineKeyboardButton("➕ Approve group", callback_data="admin|group|add")],
            [InlineKeyboardButton("⬅ Admin panel", callback_data="admin|home")],
        ]
    )
    await send_or_edit(update, "\n".join(lines), callback_keyboard(rows))


async def admin_group_add_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    ADMIN_ACTIONS[update.effective_user.id] = "group_add"
    await send_or_edit(
        update,
        "➕ <b>Approve a group</b>\n\n"
        "Send the public group link or @username.\n"
        "The bot must already be added to that group.\n\n"
        "Example: <code>https://t.me/your_group</code>\n"
        "Private groups can use their numeric chat ID.",
    )


async def admin_payment_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    configured = []
    for asset, label in PAYMENT_ASSETS.items():
        method = WALLETS.payment_method(asset)
        address_state = "✅" if method.get("address") else "⚠️"
        configured.append(f"{address_state} {label}")
    await send_or_edit(
        update,
        "💳 <b>Payment settings</b>\n\n"
        "Set the receiving address for each supported deposit asset.\n"
        "Users will see the address after entering their deposit amount.\n\n"
        + "\n".join(configured),
        admin_payment_settings_keyboard(),
    )


async def admin_payment_asset(update: Update, asset: str) -> None:
    if not is_admin(update.effective_user.id) or asset not in PAYMENT_ASSETS:
        return
    method = WALLETS.payment_method(asset)
    address = html.escape(str(method.get("address") or "Not set"))
    await send_or_edit(
        update,
        f"💳 <b>{html.escape(asset_label(asset))}</b>\n\n"
        f"Address: <code>{address}</code>\n"
        "Use the buttons below to update what users see during deposits.",
        admin_payment_asset_keyboard(asset),
    )


async def admin_users(
    update: Update, context: ContextTypes.DEFAULT_TYPE, search: str = ""
) -> None:
    if not is_admin(update.effective_user.id):
        return
    users = WALLETS.list_users(search=search, limit=10)
    title = "👥 <b>Users</b>" if not search else f"🔎 <b>Search: {html.escape(search)}</b>"
    if not users:
        text = f"{title}\n\nNo users found."
        rows = [[InlineKeyboardButton("🔎 Search", callback_data="admin|search")]]
    else:
        lines = [title, ""]
        rows = []
        for user in users:
            username = f"@{user['username']}" if user.get("username") else "no username"
            lines.append(
                f"• <b>{html.escape(user['displayName'])}</b> · {username}\n"
                f"  ID {user['telegramId']} · {user['coins']} {COIN_SYMBOL} · "
                f"{money(Decimal(str(user['realBalance'])))}"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{user['displayName'][:28]}",
                        callback_data=f"admin|user|{user['telegramId']}",
                    )
                ]
            )
        rows.append([InlineKeyboardButton("🔎 Search", callback_data="admin|search")])
        text = "\n".join(lines)
    rows.append([InlineKeyboardButton("⬅ Admin panel", callback_data="admin|home")])
    await send_or_edit(update, text, callback_keyboard(rows))


async def admin_user_detail(update: Update, user_id: str) -> None:
    if not is_admin(update.effective_user.id):
        return
    user = WALLETS.user_detail(user_id)
    if not user:
        await send_or_edit(
            update,
            "User not found.",
            callback_keyboard([[InlineKeyboardButton("⬅ Users", callback_data="admin|users")]]),
        )
        return
    recent_games = user.get("games", [])[:5]
    game_lines = "\n".join(
        f"• {game['game']} · {game['outcome']} · {game['wallet']} · "
        f"{game['createdAt'][:16].replace('T', ' ')}"
        for game in recent_games
    ) or "No games recorded."
    username = f"@{user['username']}" if user.get("username") else "no username"
    await send_or_edit(
        update,
        f"👤 <b>{html.escape(user['displayName'])}</b>\n\n"
        f"Telegram ID: <code>{user['telegramId']}</code>\n"
        f"Username: {html.escape(username)}\n"
        f"Language: {user.get('language') or 'unknown'}\n"
        f"Coins: <b>{user['coins']} {COIN_SYMBOL}</b>\n"
        f"Real balance: <b>{money(Decimal(str(user['realBalance'])))}</b>\n"
        f"Games: {user['gamesPlayed']} · Wins: {user['wins']}\n"
        f"Real wagered: {money(Decimal(str(user['totalWagered'])))}\n"
        f"Real won: {money(Decimal(str(user['totalWon'])))}\n"
        f"Real lost: {money(Decimal(str(user['totalLost'])))}\n\n"
        f"<b>Recent games</b>\n{game_lines}",
        callback_keyboard(
            [
                [
                    InlineKeyboardButton(
                        "➕ Coins", callback_data=f"admin|balance|{user_id}|coins"
                    ),
                    InlineKeyboardButton(
                        "➕ Real", callback_data=f"admin|balance|{user_id}|real"
                    ),
                ],
                [InlineKeyboardButton("👥 Users", callback_data="admin|users")],
                [InlineKeyboardButton("⬅ Admin panel", callback_data="admin|home")],
            ]
        ),
    )


async def admin_broadcast_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    await send_or_edit(
        update,
        "📣 <b>Broadcast audience</b>\n\nChoose who should receive the next message.",
        callback_keyboard(
            [
                [InlineKeyboardButton("All users", callback_data="admin|broadcast|all")],
                [InlineKeyboardButton("Active in 7 days", callback_data="admin|broadcast|active")],
                [InlineKeyboardButton("⬅ Admin panel", callback_data="admin|home")],
            ]
        ),
    )


async def admin_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not update.message or not update.message.text:
        return
    value = update.message.text.strip()
    custom_action = USER_ACTIONS.pop(user_id, "")
    if custom_action.startswith("custom:"):
        _, game_key, wallet = custom_action.split(":")
        try:
            bet = Decimal(value)
            minimum = Decimal(MIN_COIN_BET if wallet == "coins" else "0.50")
            if (
                not bet.is_finite()
                or bet < minimum
                or (wallet == "coins" and bet != bet.to_integral_value())
            ):
                raise ValueError
        except Exception:
            await update.message.reply_text(
                f"❌ Invalid bet. Minimum is "
                f"{MIN_COIN_BET}{COIN_SYMBOL} for coins or $0.50 for real balance."
            )
            USER_ACTIONS[user_id] = custom_action
            return
        if wallet == "coins" and WALLETS.coin_balance(user_id) < int(bet):
            await update.message.reply_text(
                f"⚠️ Not enough coins. Current balance: "
                f"{WALLETS.coin_balance(user_id)}{COIN_SYMBOL}"
            )
            return
        if wallet == "real" and WALLETS.real_balance(user_id) < bet:
            await show_wallet(update, game_key, wallet)
            return
        await show_points(update, game_key, wallet, bet)
        return

    if not is_admin(user_id):
        return
    action = ADMIN_ACTIONS.pop(user_id, "")
    if action.startswith("broadcast:"):
        audience = action.split(":", 1)[1]
        user_ids = WALLETS.user_ids(audience)
        sent = 0
        failed = 0
        for target_id in user_ids:
            try:
                await context.bot.send_message(chat_id=target_id, text=value)
                sent += 1
                await asyncio.sleep(0.05)
            except TelegramError:
                failed += 1
        WALLETS.save_broadcast(user_id, value, audience, sent, failed)
        await update.message.reply_text(
            f"✅ Broadcast complete.\nSent: {sent}\nFailed: {failed}\nTotal: {len(user_ids)}",
            reply_markup=admin_keyboard(),
        )
        return
    if action == "search":
        await admin_users(update, context, search=value)
        return
    if action.startswith("balance:"):
        _, target_id, wallet = action.split(":")
        try:
            amount = Decimal(value)
            if wallet == "coins" and amount != amount.to_integral_value():
                raise ValueError
            if amount == 0:
                raise ValueError
        except Exception:
            await update.message.reply_text(
                "❌ Invalid amount. Send a whole number for coins or a decimal for real balance."
            )
            ADMIN_ACTIONS[user_id] = action
            return
        detail = WALLETS.adjust_balance(target_id, wallet, amount, admin_id=user_id)
        status_text = (
            "✅ Balance updated.\n"
            if detail
            else "⚠️ Balance could not be updated; a negative change cannot exceed "
            "the current balance.\n"
        )
        await update.message.reply_text(
            status_text
            +
            f"User: {target_id}\n"
            f"Wallet: {wallet}\n"
            f"Change: {amount}",
            reply_markup=admin_keyboard() if detail else None,
        )


async def notify_admins(
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    for admin_id in ADMIN_TELEGRAM_IDS:
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        except TelegramError:
            LOGGER.exception("Could not notify admin %s", admin_id)


def review_keyboard(kind: str, request_id: str) -> InlineKeyboardMarkup:
    return callback_keyboard(
        [
            [
                InlineKeyboardButton(
                    "✅ Approve",
                    callback_data=f"admin|{kind}|approve|{request_id}",
                ),
                InlineKeyboardButton(
                    "❌ Reject",
                    callback_data=f"admin|{kind}|reject|{request_id}",
                ),
            ]
        ]
    )


async def admin_message_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle user prompts and admin messages, including photo broadcasts."""
    if not update.message:
        return
    user_id = update.effective_user.id
    value = (update.message.text or "").strip()
    user_action = USER_ACTIONS.pop(user_id, "")

    if user_action.startswith("custom:"):
        if not value:
            await update.message.reply_text("❌ Send a valid number.")
            USER_ACTIONS[user_id] = user_action
            return
        _, game_key, wallet = user_action.split(":")
        try:
            bet = Decimal(value)
            minimum = Decimal(MIN_COIN_BET if wallet == "coins" else "0.50")
            if (
                not bet.is_finite()
                or bet < minimum
                or (wallet == "coins" and bet != bet.to_integral_value())
            ):
                raise ValueError
        except Exception:
            await update.message.reply_text(
                f"❌ Invalid bet. Minimum is "
                f"{MIN_COIN_BET}{COIN_SYMBOL} for coins or $0.50 for real balance."
            )
            USER_ACTIONS[user_id] = user_action
            return
        if wallet == "coins" and WALLETS.coin_balance(user_id) < int(bet):
            await update.message.reply_text(
                f"⚠️ Not enough coins. Current balance: "
                f"{WALLETS.coin_balance(user_id)}{COIN_SYMBOL}"
            )
            return
        if wallet == "real" and WALLETS.real_balance(user_id) < bet:
            await show_wallet(update, game_key, wallet)
            return
        await show_points(update, game_key, wallet, bet)
        return

    if user_action.startswith("deposit_amount:"):
        asset = user_action.split(":", 1)[1]
        try:
            amount = Decimal(value)
            if not amount.is_finite() or amount < MIN_DEPOSIT:
                raise ValueError
        except Exception:
            await update.message.reply_text(
                f"❌ Minimum deposit is {money(MIN_DEPOSIT)}. "
                "Send a valid USD amount."
            )
            USER_ACTIONS[user_id] = user_action
            return
        method = WALLETS.payment_method(asset)
        if not method.get("address"):
            await update.message.reply_text(
                f"⚠️ {asset_label(asset)} is not configured yet. Please try again later.",
                reply_markup=payment_assets_keyboard(),
            )
            return
        deposit_id = WALLETS.create_deposit(update.effective_user, asset, amount)
        await send_payment_details(update, context, deposit_id)
        return

    if user_action == "withdraw_amount":
        try:
            amount = Decimal(value)
            if not amount.is_finite() or amount < MIN_WITHDRAWAL:
                raise ValueError
        except Exception:
            await update.message.reply_text(
                f"❌ Minimum withdrawal is {money(MIN_WITHDRAWAL)}. "
                "Send a valid USD amount."
            )
            USER_ACTIONS[user_id] = user_action
            return
        if WALLETS.real_balance(user_id) < amount:
            await update.message.reply_text(
                f"⚠️ Not enough real balance. Current balance: "
                f"{money(WALLETS.real_balance(user_id))}"
            )
            return
        USER_ACTIONS[user_id] = f"withdraw_asset:{amount}"
        await update.message.reply_text(
            "💸 Choose the crypto to receive your withdrawal in:",
            reply_markup=withdrawal_assets_keyboard(),
        )
        return

    if user_action.startswith("withdraw_address:"):
        if not value or len(value) > 180:
            await update.message.reply_text(
                "❌ Send a valid wallet address.",
            )
            USER_ACTIONS[user_id] = user_action
            return
        _, raw_amount, asset = user_action.split(":", 2)
        amount = Decimal(raw_amount)
        withdrawal_id = WALLETS.create_withdrawal(
            update.effective_user, amount, asset, value
        )
        if not withdrawal_id:
            await update.message.reply_text(
                "⚠️ Your real balance is no longer enough for this withdrawal."
            )
            return
        await update.message.reply_text(
            "⏳ <b>Your withdrawal is processing...</b>\n\n"
            "Please wait, it won't take longer.",
            parse_mode="HTML",
            reply_markup=main_keyboard(user_id),
        )
        username = (
            f"@{update.effective_user.username}"
            if update.effective_user.username
            else "no username"
        )
        await notify_admins(
            context,
            "💸 <b>New withdrawal request</b>\n\n"
            f"User: {html.escape(update.effective_user.full_name)}\n"
            f"Username: {html.escape(username)}\n"
            f"User ID: <code>{user_id}</code>\n"
            f"Amount: <b>{money(amount)}</b>\n"
            f"Crypto: <b>{asset_label(asset)}</b>\n"
            f"Address: <code>{html.escape(value)}</code>",
            review_keyboard("withdrawal", withdrawal_id),
        )
        return

    if not is_admin(user_id):
        return

    admin_action = ADMIN_ACTIONS.get(user_id, "")
    if admin_action == "group_add":
        try:
            reference = group_reference(value)
            chat = await context.bot.get_chat(reference)
            if chat.type not in {"group", "supergroup"}:
                raise ValueError("not_group")
        except ValueError:
            await update.message.reply_text(
                "❌ Send a public group link, @username, or numeric group chat ID."
            )
            return
        except TelegramError:
            await update.message.reply_text(
                "❌ I could not access that group. Add the bot to the group first, "
                "then send its public link or numeric chat ID."
            )
            return
        ADMIN_ACTIONS.pop(user_id, None)
        WALLETS.approve_group(chat, user_id, value)
        await update.message.reply_text(
            f"✅ Approved group: <b>{html.escape(chat.title or str(chat.id))}</b>\n"
            "Game commands and play buttons will work only in approved groups.",
            parse_mode="HTML",
            reply_markup=admin_keyboard(),
        )
        return

    if admin_action.startswith("payment_address:"):
        if not value:
            await update.message.reply_text("❌ Send a wallet address.")
            return
        asset = admin_action.split(":", 1)[1]
        ADMIN_ACTIONS.pop(user_id, None)
        WALLETS.set_payment_address(asset, value, user_id)
        await update.message.reply_text(
            f"✅ Address saved for {asset_label(asset)}.",
            reply_markup=admin_payment_asset_keyboard(asset),
        )
        return

    admin_action = ADMIN_ACTIONS.pop(user_id, "")
    if admin_action.startswith("broadcast:"):
        audience = admin_action.split(":", 1)[1]
        user_ids = WALLETS.user_ids(audience)
        sent = 0
        failed = 0
        for target_id in user_ids:
            try:
                await context.bot.copy_message(
                    chat_id=target_id,
                    from_chat_id=update.effective_chat.id,
                    message_id=update.message.message_id,
                )
                sent += 1
                await asyncio.sleep(0.05)
            except TelegramError:
                failed += 1
        content_type = "photo" if update.message.photo else "text"
        WALLETS.save_broadcast(
            user_id,
            value or "[image broadcast]",
            audience,
            sent,
            failed,
            content_type=content_type,
        )
        await update.message.reply_text(
            f"✅ Broadcast complete.\nSent: {sent}\nFailed: {failed}\nTotal: {len(user_ids)}",
            reply_markup=admin_keyboard(),
        )
        return
    if admin_action == "search":
        if value:
            await admin_users(update, context, search=value)
        return
    if admin_action.startswith("balance:"):
        if not value:
            await update.message.reply_text("❌ Send a valid balance amount.")
            ADMIN_ACTIONS[user_id] = admin_action
            return
        _, target_id, wallet = admin_action.split(":")
        try:
            amount = Decimal(value)
            if wallet == "coins" and amount != amount.to_integral_value():
                raise ValueError
            if not amount.is_finite() or amount == 0:
                raise ValueError
        except Exception:
            await update.message.reply_text(
                "❌ Invalid amount. Send a whole number for coins or a decimal for real balance."
            )
            ADMIN_ACTIONS[user_id] = admin_action
            return
        detail = WALLETS.adjust_balance(target_id, wallet, amount, admin_id=user_id)
        await update.message.reply_text(
            (
                "✅ Balance updated.\n"
                if detail
                else "⚠️ Balance could not be updated; a negative change cannot exceed "
                "the current balance.\n"
            )
            + f"User: {target_id}\nWallet: {wallet}\nChange: {amount}",
            reply_markup=admin_keyboard() if detail else None,
        )


async def handle_deposit_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, deposit_id: str
) -> None:
    user_id = update.effective_user.id
    request = WALLETS.confirm_deposit(deposit_id, user_id)
    if not request:
        await update.callback_query.answer(
            "This deposit is already processing or expired.", show_alert=True
        )
        return
    amount = WALLETS._as_decimal(request["amount"])
    asset = str(request["asset"])
    await update.callback_query.edit_message_text(
        "⏳ <b>Your deposit is processing...</b>\n\n"
        "Please wait, it won't take longer.",
        parse_mode="HTML",
        reply_markup=main_keyboard(user_id),
    )
    username = (
        f"@{update.effective_user.username}"
        if update.effective_user.username
        else "no username"
    )
    await notify_admins(
        context,
        "💰 <b>New deposit request</b>\n\n"
        f"User: {html.escape(update.effective_user.full_name)}\n"
        f"Username: {html.escape(username)}\n"
        f"User ID: <code>{user_id}</code>\n"
        f"Amount: <b>{money(amount)}</b>\n"
        f"Crypto: <b>{asset_label(asset)}</b>\n"
        "Please verify the payment and choose an action below.",
        review_keyboard("deposit", deposit_id),
    )


async def handle_review(
    update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str, action: str, request_id: str
) -> None:
    admin_id = update.effective_user.id
    if not is_admin(admin_id):
        return
    if kind == "deposit":
        result = (
            WALLETS.approve_deposit(request_id, admin_id)
            if action == "approve"
            else WALLETS.reject_deposit(request_id, admin_id)
        )
    else:
        result = (
            WALLETS.approve_withdrawal(request_id, admin_id)
            if action == "approve"
            else WALLETS.reject_withdrawal(request_id, admin_id)
        )
    if not result:
        await update.callback_query.answer(
            "This request has already been reviewed.", show_alert=True
        )
        return
    status = "✅ Approved" if action == "approve" else "❌ Rejected"
    await update.callback_query.edit_message_text(
        f"{status}\n\n"
        f"Request: <code>{request_id}</code>\n"
        f"User ID: <code>{result['telegramId']}</code>\n"
        f"Amount: <b>{money(result['amount'])}</b>\n"
        f"Crypto: <b>{asset_label(result['asset'])}</b>",
        parse_mode="HTML",
    )
    if kind == "deposit":
        user_text = (
            "✅ <b>Your deposit was successful!</b>\n\n"
            "Thank you for deposit. Keep playing and keep winning 👏🎉\n"
            "All the best."
            if action == "approve"
            else "❌ Your deposit could not be confirmed. Please contact support if you believe this is an error."
        )
    else:
        user_text = (
            "✅ <b>Your withdrawal was approved.</b>\n\n"
            "The payout will be sent to the wallet address you provided."
            if action == "approve"
            else "❌ <b>Your withdrawal was rejected.</b>\n\n"
            "The amount has been returned to your real balance."
        )
    try:
        await context.bot.send_message(
            chat_id=int(result["telegramId"]),
            text=user_text,
            parse_mode="HTML",
            reply_markup=main_keyboard(int(result["telegramId"])),
        )
    except TelegramError:
        LOGGER.exception("Could not notify user %s", result["telegramId"])


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user_id = update.effective_user.id
    WALLETS.ensure_user(update.effective_user)

    game_callback = (
        data == "play"
        or data == "start_game"
        or data.startswith(
            ("g|", "wallet|", "help|", "custom|", "b|", "p|", "m|", "cancel|")
        )
    )
    if game_callback and not can_play_in_chat(update):
        await send_play_access_message(update)
        return

    if data == "home":
        await send_or_edit(
            update,
            "🐱 <b>Raiyka Game</b>\n\nChoose an option:",
            main_keyboard(user_id),
        )
        return
    if data == "admin|home":
        await admin_panel(update, context)
        return
    if data == "admin|stats":
        await admin_stats(update, context)
        return
    if data == "admin|groups":
        await admin_groups(update, context)
        return
    if data == "admin|group|add":
        await admin_group_add_prompt(update, context)
        return
    if data.startswith("admin|group|remove|"):
        if not is_admin(user_id):
            return
        group_id = data.rsplit("|", 1)[1]
        WALLETS.remove_approved_group(group_id)
        await admin_groups(update, context)
        return
    if data == "admin|payments":
        await admin_payment_settings(update, context)
        return
    if data.startswith("admin|payment|address|"):
        if not is_admin(user_id):
            return
        asset = data.rsplit("|", 1)[1]
        ADMIN_ACTIONS[user_id] = f"payment_address:{asset}"
        await send_or_edit(
            update,
            f"✏️ Send the {asset_label(asset)} receiving address.",
        )
        return
    if data.startswith("admin|payment|"):
        asset = data.rsplit("|", 1)[1]
        await admin_payment_asset(update, asset)
        return
    if data.startswith("admin|deposit|") or data.startswith("admin|withdrawal|"):
        parts = data.split("|")
        if len(parts) == 4:
            await handle_review(update, context, parts[1], parts[2], parts[3])
        return
    if data == "admin|users":
        await admin_users(update, context)
        return
    if data == "admin|search":
        if not is_admin(user_id):
            return
        ADMIN_ACTIONS[user_id] = "search"
        await send_or_edit(update, "🔎 Send Telegram ID, username, or name to search.")
        return
    if data == "admin|broadcast":
        await admin_broadcast_start(update, context)
        return
    if data.startswith("admin|broadcast|"):
        if not is_admin(user_id):
            return
        audience = data.rsplit("|", 1)[1]
        ADMIN_ACTIONS[user_id] = f"broadcast:{audience}"
        await send_or_edit(update, "📣 Send the message you want to broadcast.")
        return
    if data.startswith("admin|user|"):
        await admin_user_detail(update, data.split("|", 2)[2])
        return
    if data.startswith("admin|balance|"):
        _, _, target_id, wallet = data.split("|")
        if not is_admin(user_id):
            return
        ADMIN_ACTIONS[user_id] = f"balance:{target_id}:{wallet}"
        await send_or_edit(
            update,
            f"Send the balance change for <code>{target_id}</code>.\n"
            f"Wallet: <b>{wallet}</b>\n"
            "Use a positive or negative number.",
        )
        return
    if data == "play":
        await send_or_edit(update, "🎮 <b>Choose a game:</b>", games_keyboard())
        return
    if data == "deposit":
        await deposit(update, context)
        return
    if data == "withdraw":
        await withdrawal(update, context)
        return
    if data == "profile":
        await profile(update, context)
        return
    if data == "bonuses":
        await bonuses(update, context)
        return
    if data.startswith("custom|"):
        _, game_key, wallet = data.split("|")
        USER_ACTIONS[user_id] = f"custom:{game_key}:{wallet}"
        minimum = f"{MIN_COIN_BET}{COIN_SYMBOL}" if wallet == "coins" else "$0.50"
        await send_or_edit(
            update,
            f"✏️ <b>Custom bet</b>\n\n"
            f"Send your bet amount in one message.\n"
            f"Minimum: <b>{minimum}</b>",
        )
        return
    if data.startswith("g|"):
        await show_game(update, data.split("|", 1)[1])
        return
    if data.startswith("wallet|"):
        _, game_key, wallet = data.split("|")
        await show_wallet(update, game_key, wallet)
        return
    if data.startswith("help|"):
        await help_text(update, data.split("|", 1)[1])
        return
    if data.startswith("b|"):
        _, game_key, wallet, raw_bet = data.split("|")
        bet = Decimal(raw_bet)
        if wallet == "coins" and WALLETS.coin_balance(user_id) < int(bet):
            await query.answer("Not enough coins", show_alert=True)
            return
        if wallet == "real" and WALLETS.real_balance(user_id) < bet:
            await show_wallet(update, game_key, wallet)
            return
        await show_points(update, game_key, wallet, bet)
        return
    if data.startswith("p|"):
        _, game_key, wallet, raw_bet, raw_target = data.split("|")
        await show_modes(update, game_key, wallet, Decimal(raw_bet), int(raw_target))
        return
    if data.startswith("m|"):
        _, game_key, wallet, raw_bet, raw_target, mode = data.split("|")
        session = GameSession(
            game_key=game_key,
            wallet=wallet,
            bet=Decimal(raw_bet),
            target=int(raw_target),
            mode=mode,
        )
        SESSIONS[user_id] = session
        await show_challenge(update, session)
        return
    if data == "start_game":
        session = SESSIONS.get(user_id)
        if not session:
            await query.answer("Game expired. Start again.", show_alert=True)
            return
        await play_match(update, context, session)
        return
    if data.startswith("cancel|"):
        SESSIONS.pop(user_id, None)
        await show_game(update, data.split("|", 1)[1])
        return
    if data.startswith("withdraw|asset|"):
        asset = data.rsplit("|", 1)[1]
        action = USER_ACTIONS.get(user_id, "")
        if not action.startswith("withdraw_asset:") or asset not in WITHDRAWAL_ASSETS:
            await query.answer("This withdrawal request expired.", show_alert=True)
            return
        amount = action.split(":", 1)[1]
        USER_ACTIONS[user_id] = f"withdraw_address:{amount}:{asset}"
        await send_or_edit(
            update,
            f"💸 <b>{asset_label(asset)} withdrawal</b>\n\n"
            "Send the wallet address where you want to receive the funds.",
        )
        return
    if data.startswith("deposit|confirm|"):
        await handle_deposit_confirmation(
            update, context, data.split("|", 2)[2]
        )
        return
    if data.startswith("dep|"):
        asset = data.split("|", 1)[1]
        if asset not in PAYMENT_ASSETS:
            await query.answer("Unsupported payment method.", show_alert=True)
            return
        await deposit_amount_prompt(update, asset, context)
        return


async def roll_scores(
    bot: Bot, chat_id: int, game: EmojiGame, count: int
) -> list[int]:
    scores: list[int] = []
    for _ in range(count):
        message = await bot.send_dice(chat_id=chat_id, emoji=game.emoji)
        if message.dice is None:
            raise RuntimeError("Telegram did not return a dice result")
        scores.append(normalize_score(game, message.dice.value))
        await asyncio.sleep(1)
    return scores


def player_mention(user: Any) -> str:
    display_name = html.escape(user.full_name or user.username or str(user.id))
    return f'<a href="tg://user?id={user.id}">{display_name}</a>'


async def start_bot_turn(
    context: ContextTypes.DEFAULT_TYPE, match: ActiveMatch
) -> None:
    game = game_for(match.session.game_key)
    match.round_number += 1
    match.user_rolls.clear()
    match.bot_rolls = await roll_scores(
        bot=context.bot,
        chat_id=match.chat_id,
        game=game,
        count=mode_rolls(match.session.mode),
    )
    bot_values = ", ".join(map(str, match.bot_rolls))
    await context.bot.send_message(
        chat_id=match.chat_id,
        text=(
            f"{game.emoji} <b>Round {match.round_number}</b>\n\n"
            f"🤖 Bot's result: <b>{bot_values}</b>\n"
            f"Now {match.mention}, your turn.\n\n"
            f"Send {game.emoji} "
            f"{mode_rolls(match.session.mode)} time"
            f"{'s' if mode_rolls(match.session.mode) != 1 else ''}."
        ),
        parse_mode="HTML",
    )


async def finish_match(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    match: ActiveMatch,
    won: bool,
) -> None:
    user_id = update.effective_user.id
    session = match.session
    payout = Decimal("0.00")
    if won:
        payout = (session.bet * session.multiplier).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        WALLETS.credit(user_id, session.wallet, payout)
    if session.wallet == "real" and match.house_reserved > 0:
        WALLETS.settle_house_game(
            won=won,
            bet=session.bet,
            payout=payout,
            reserved_payout=match.house_reserved,
        )
    WALLETS.record_game(user_id, session, won, payout)

    final_balance = (
        str(WALLETS.coin_balance(user_id))
        if session.wallet == "coins"
        else money(WALLETS.real_balance(user_id))
    )
    result = "YOU WIN!" if won else "YOU LOSE!"
    payout_line = (
        f"Won: <b>+{payout:.0f} {COIN_SYMBOL}</b>"
        if session.wallet == "coins" and won
        else f"Won: <b>+{money(payout)}</b>"
        if won
        else f"Lost: <b>-{bet_text(session)}</b>"
    )
    game = game_for(session.game_key)
    await update.message.reply_text(
        f"{game.emoji} <b>{result}</b>\n\n"
        f"Bet: {bet_text(session)}\n"
        f"Multiplier: ×{session.multiplier:.2f}\n"
        f"{payout_line}\n\n"
        f"Current balance: {final_balance}",
        reply_markup=callback_keyboard(
            [
                [InlineKeyboardButton("🎮 Play again", callback_data=f"g|{session.game_key}")],
                [InlineKeyboardButton("⬅ Main menu", callback_data="home")],
            ]
        ),
        parse_mode="HTML",
    )
    ACTIVE_MATCHES.pop(user_id, None)
    SESSIONS.pop(user_id, None)


async def user_dice_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.message or not update.message.dice:
        return
    user = update.effective_user
    user_id = user.id
    match = ACTIVE_MATCHES.get(user_id)
    if not match:
        return
    WALLETS.ensure_user(user)
    game = game_for(match.session.game_key)
    dice = update.message.dice

    if dice.emoji != game.emoji:
        await update.message.reply_text(
            f"⚠️ Your current game is {game.title}. Please send {game.emoji}."
        )
        return

    lock = WALLETS.lock_for(user_id)
    async with lock:
        match = ACTIVE_MATCHES.get(user_id)
        if not match:
            return
        match.user_rolls.append(normalize_score(game, dice.value))
        expected = mode_rolls(match.session.mode)
        received = len(match.user_rolls)
        if received < expected:
            await update.message.reply_text(
                f"✅ Received {received}/{expected}. Send {game.emoji} again."
            )
            return

        user_values = ", ".join(map(str, match.user_rolls))
        bot_values = ", ".join(map(str, match.bot_rolls))
        user_score = min(match.user_rolls) if is_crazy(match.session.mode) else max(match.user_rolls)
        bot_score = min(match.bot_rolls) if is_crazy(match.session.mode) else max(match.bot_rolls)
        if user_score > bot_score:
            match.user_points += 1
            round_result = "✅ You win this round."
        elif bot_score > user_score:
            match.bot_points += 1
            round_result = "🤖 Bot wins this round."
        else:
            round_result = "🤝 Draw — no point awarded."

        await update.message.reply_text(
            f"{game.emoji} <b>Round {match.round_number} result</b>\n\n"
            f"You: {user_values} → <b>{user_score}</b>\n"
            f"Bot: {bot_values} → <b>{bot_score}</b>\n\n"
            f"{round_result}\n"
            f"Score: You {match.user_points} - {match.bot_points} Bot",
            parse_mode="HTML",
        )

        if (
            match.user_points >= match.session.target
            or match.bot_points >= match.session.target
        ):
            await finish_match(
                update,
                context,
                match,
                won=match.user_points >= match.session.target,
            )
            return

        await start_bot_turn(context, match)


async def play_match(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: GameSession,
) -> None:
    user_id = update.effective_user.id
    query = update.callback_query
    chat_id = update.effective_chat.id
    game = game_for(session.game_key)
    lock = WALLETS.lock_for(user_id)

    if lock.locked() or user_id in ACTIVE_MATCHES:
        await query.answer("A game is already running.", show_alert=True)
        return

    reserved_payout = Decimal("0.00")
    async with lock:
        if session.wallet == "real":
            reserved_payout = (session.bet * session.multiplier).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            if not WALLETS.reserve_house_payout(reserved_payout):
                await query.edit_message_text(
                    "⚠️ <b>Game temporarily unavailable</b>\n\n"
                    "The house balance cannot cover this payout right now. "
                    "Please try again later.",
                    reply_markup=callback_keyboard(
                        [[InlineKeyboardButton("⬅ Back", callback_data=f"g|{session.game_key}")]]
                    ),
                    parse_mode="HTML",
                )
                return

        if not WALLETS.debit(user_id, session.wallet, session.bet):
            if reserved_payout > 0:
                WALLETS.release_house_payout(reserved_payout)
            await query.edit_message_text(
                "⚠️ <b>Not enough funds to play</b>\n\n"
                f"Coins: {WALLETS.coin_balance(user_id)}\n"
                f"Real balance: {money(WALLETS.real_balance(user_id))}",
                reply_markup=callback_keyboard(
                    [
                        [InlineKeyboardButton("💰 Deposit", callback_data="deposit")],
                        [InlineKeyboardButton("⬅ Back", callback_data=f"g|{session.game_key}")],
                    ]
                ),
                parse_mode="HTML",
            )
            return

        await query.edit_message_text(
            f"{game.emoji} <b>{game.title}</b>\n\n"
            f"Bet: {bet_text(session)}\n"
            f"Multiplier: ×{session.multiplier:.2f}\n\n"
            "🤖 Bot is taking the first turn…",
            parse_mode="HTML",
        )
        ACTIVE_MATCHES[user_id] = ActiveMatch(
            session=session,
            chat_id=chat_id,
            mention=player_mention(update.effective_user),
            house_reserved=reserved_payout,
        )
        SESSIONS.pop(user_id, None)

    await start_bot_turn(context, ACTIVE_MATCHES[user_id])


async def set_commands(app: Application) -> None:
    commands = [
        BotCommand("start", "Menu"),
        BotCommand("play", "Choose a game"),
        BotCommand("ball", "Play Football"),
        BotCommand("dice", "Play Dice"),
        BotCommand("dart", "Play Dart"),
        BotCommand("bowl", "Play Bowling"),
        BotCommand("bask", "Play Basketball"),
        BotCommand("slots", "Play Slots"),
        BotCommand("profile", "Profile"),
        BotCommand("bonuses", "Daily bonus"),
        BotCommand("hb", "Public house balance"),
        BotCommand("admin", "Admin panel"),
        BotCommand("deposit", "Top up real balance"),
        BotCommand("withdrawal", "Withdrawal"),
    ]
    await app.bot.set_my_commands(commands)


def build_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in the environment before starting the bot")
    WALLETS.ensure_indexes()

    app = Application.builder().token(BOT_TOKEN).post_init(set_commands).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("play", play))
    app.add_handler(CommandHandler("profile", profile))
    app.add_handler(CommandHandler("bonuses", bonuses))
    app.add_handler(CommandHandler("hb", house_balance_command))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("deposit", deposit))
    app.add_handler(CommandHandler("withdrawal", withdrawal))

    for game in EMOJI_GAMES.values():
        handler: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]] = game_command
        app.add_handler(CommandHandler(game.command, handler))

    app.add_handler(MessageHandler(filters.Dice.ALL, user_dice_handler))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, admin_message_handler))
    app.add_handler(CallbackQueryHandler(button_handler))
    return app


def main() -> None:
    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.INFO,
    )
    build_application().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()