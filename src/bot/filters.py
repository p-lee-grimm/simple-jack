"""Custom Telegram filters."""

from telegram.ext import filters
from src.bot.users import is_allowed, is_owner


class AllowedUserFilter(filters.MessageFilter):
    """Owner and configured guests."""

    def filter(self, message):
        return bool(message.from_user) and is_allowed(message.from_user.username, message.from_user.id)


class OwnerFilter(filters.MessageFilter):
    """Only the owner (e.g. /login re-authorizes the CLI for everyone)."""

    def filter(self, message):
        return bool(message.from_user) and is_owner(message.from_user.username)


allowed_user_filter = AllowedUserFilter()
owner_filter = OwnerFilter()
