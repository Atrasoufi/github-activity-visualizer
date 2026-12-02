import logging
import math
import os
import time
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from .exceptions import (
    GitHubAPIException,
    GitHubAuthException,
    GitHubConnectionException,
    GitHubRateLimitException,
    GitHubServerErrorException,
    GitHubTimeoutException,
    GitHubUserNotFoundException,
)
from .models import ContributionDay, GitHubProfile

logger = logging.getLogger(__name__)

GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
DEFAULT_TIMEOUT = (3.05, 10)

GRAPHQL_QUERY = """
query($username: String!) {
  user(login: $username) {
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
            contributionLevel
          }
        }
      }
    }
  }
}
"""


def _parse_retry_after_header(value: Any) -> int | None:
    """Parse a Retry-After header expressed as seconds or an HTTP date."""
    if value is None:
        return None

    value = str(value).strip()
    if not value:
        return None

    if value.isdigit():
        return int(value)

    try:
        retry_at = parsedate_to_datetime(value)
    except TypeError, ValueError, OverflowError:
        return None

    if retry_at is None:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)

    seconds = (retry_at - datetime.now(UTC)).total_seconds()
    return max(0, math.ceil(seconds))


def _extract_retry_after(response: requests.Response) -> int | None:
    """Return retry seconds from Retry-After or X-RateLimit-Reset headers."""
    headers = getattr(response, "headers", None) or {}

    retry_after = _parse_retry_after_header(headers.get("Retry-After"))
    if retry_after is not None:
        return retry_after

    reset = headers.get("X-RateLimit-Reset")
    if not reset:
        return None

    try:
        seconds = float(reset) - time.time()
    except TypeError, ValueError:
        return None

    return max(0, math.ceil(seconds))


class GitHubService:
    cache_key_template = "github:contributions:{username}"
    stale_cache_key_template = "github:contributions:{username}:stale"

    def __init__(self, token: str | None = None):
        self.token = (
            token
            or os.getenv("GITHUB_TOKEN")
            or getattr(settings, "GITHUB_TOKEN", None)
        )
        self.timeout = getattr(settings, "GITHUB_API_TIMEOUT", DEFAULT_TIMEOUT)
        self.cache_ttl = getattr(settings, "GITHUB_CACHE_TTL", 300)
        self.stale_cache_ttl = getattr(settings, "GITHUB_STALE_CACHE_TTL", 86400)

    @classmethod
    def cache_key(cls, username: str) -> str:
        return cls.cache_key_template.format(username=username)

    @classmethod
    def stale_cache_key(cls, username: str) -> str:
        return cls.stale_cache_key_template.format(username=username)

    @staticmethod
    def _safe_cache_get(key: str):
        try:
            return cache.get(key)
        except Exception:
            logger.warning("Cache read failed for key %s", key, exc_info=True)
            return None

    @staticmethod
    def _safe_cache_set(key: str, value: Any, timeout: int) -> None:
        try:
            cache.set(key, value, timeout)
        except Exception:
            logger.warning("Cache write failed for key %s", key, exc_info=True)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "github-activity-visualizer",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _request(self, username: str) -> requests.Response:
        try:
            return requests.post(
                GITHUB_GRAPHQL_URL,
                json={"query": GRAPHQL_QUERY, "variables": {"username": username}},
                headers=self._headers(),
                timeout=self.timeout,
            )
        except requests.exceptions.Timeout as exc:
            raise GitHubTimeoutException() from exc
        except requests.exceptions.ConnectionError as exc:
            raise GitHubConnectionException() from exc
        except requests.exceptions.RequestException as exc:
            raise GitHubAPIException("Connection to GitHub failed.") from exc

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        status_code = response.status_code

        if status_code == 401:
            raise GitHubAuthException(upstream_status_code=status_code)

        if status_code in (403, 429):
            raise GitHubRateLimitException(
                retry_after=_extract_retry_after(response),
                upstream_status_code=status_code,
            )

        if 500 <= status_code < 600:
            raise GitHubServerErrorException(
                f"GitHub returned server error {status_code}.",
                upstream_status_code=status_code,
            )

        if status_code != 200:
            raise GitHubAPIException(
                f"GitHub returned unexpected status {status_code}.",
                upstream_status_code=status_code,
            )

    @staticmethod
    def _parse_response(response: requests.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise GitHubAPIException(
                "GitHub returned an invalid JSON response.",
                upstream_status_code=response.status_code,
            ) from exc

        if not isinstance(payload, dict):
            raise GitHubAPIException("GitHub returned an unexpected response payload.")

        errors = payload.get("errors") or []
        if isinstance(errors, list) and errors:
            error = errors[0] if isinstance(errors[0], dict) else {}
            error_msg = str(error.get("message", ""))

            if error.get("type") == "RATE_LIMITED" or "rate limit" in error_msg.lower():
                raise GitHubRateLimitException(
                    retry_after=_extract_retry_after(response),
                    upstream_status_code=response.status_code,
                )

            if "Could not resolve to a User" in error_msg:
                raise GitHubUserNotFoundException()

            raise GitHubAPIException("Error in GraphQL query evaluation.")

        data = payload.get("data") or {}
        user_data = data.get("user") if isinstance(data, dict) else None
        if not user_data:
            raise GitHubUserNotFoundException()

        calendar = user_data.get("contributionsCollection", {}).get(
            "contributionCalendar"
        )
        if not calendar:
            raise GitHubAPIException(
                "GitHub response did not include contribution calendar data."
            )

        return calendar

    def fetch_user_contributions(self, username: str) -> dict[str, Any]:
        fresh_key = self.cache_key(username)
        cached = self._safe_cache_get(fresh_key)
        if cached is not None:
            return cached

        try:
            response = self._request(username)
            self._raise_for_status(response)
            calendar = self._parse_response(response)
        except GitHubAPIException as exc:
            if exc.allow_stale_cache:
                stale = self._safe_cache_get(self.stale_cache_key(username))
                if stale is not None:
                    logger.warning(
                        "GitHub API failure (%s) for %s; serving stale cached contributions.",
                        exc.__class__.__name__,
                        username,
                    )
                    return stale

            logger.warning(
                "GitHub API request failed for %s: %s",
                username,
                exc.__class__.__name__,
            )
            raise

        self._safe_cache_set(fresh_key, calendar, self.cache_ttl)
        self._safe_cache_set(
            self.stale_cache_key(username), calendar, self.stale_cache_ttl
        )
        return calendar

    def sync_profile(self, username: str) -> GitHubProfile:
        """
        دریافت داده از گیت‌هاب و ذخیره/بروزرسانی در دیتابیس با تراکنش امن
        """
        calendar = self.fetch_user_contributions(username)
        if calendar is None:
            return None

        # استفاده از Atomic Transaction: یا همه ذخیره می‌شوند یا هیچ‌چیز ناقص ذخیره نمی‌شود
        with transaction.atomic():
            profile, _ = GitHubProfile.objects.get_or_create(username=username)
            profile.total_contributions = calendar["totalContributions"]

            # پیمایش هفته‌ها و روزها و ثبت بدون رکورد تکراری
            for week in calendar["weeks"]:
                for day in week["contributionDays"]:
                    ContributionDay.objects.update_or_create(
                        profile=profile,
                        date=day["date"],
                        defaults={
                            "contribution_count": day["contributionCount"],
                            "contribution_level": day["contributionLevel"],
                        },
                    )

            # بروزرسانی زمان سینک فقط در صورت موفقیت کامل
            profile.last_synced_at = timezone.now()
            profile.save()

        return profile


class AnalyticsService:
    @staticmethod
    def calculate_streaks(contribution_days):
        days = list(contribution_days.order_by("date"))
        if not days:
            return {"current_streak": 0, "longest_streak": 0}

        longest_streak = 0
        temp_streak = 0
        prev_date = None

        for day in days:
            if day.count > 0:
                if prev_date is None or day.date == prev_date + timedelta(days=1):
                    temp_streak += 1
                else:
                    temp_streak = 1
                prev_date = day.date
                longest_streak = max(longest_streak, temp_streak)
            else:
                temp_streak = 0
                prev_date = day.date

        today = date.today()
        yesterday = today - timedelta(days=1)
        active_days = {d.date: d.count for d in days if d.count > 0}

        current_streak = 0
        check_date = (
            today
            if today in active_days
            else (yesterday if yesterday in active_days else None)
        )

        if check_date:
            while check_date in active_days:
                current_streak += 1
                check_date -= timedelta(days=1)

        return {"current_streak": current_streak, "longest_streak": longest_streak}
