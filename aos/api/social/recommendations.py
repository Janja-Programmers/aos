"""Authenticated, bounded suggestion and dismissal API boundaries."""

from __future__ import annotations

from aos.api.shared.auth import require_login
from aos.api.shared.rate_limit import rate_limit
from aos.api.shared.responses import ok
from aos.services.social.api import run_social_api
from aos.services.social.observability import social_log
from aos.services.social.recommendations import SocialRecommendationService

from .constants import DISMISS_SUGGESTION_LIMIT_PER_MINUTE_PER_USER, GET_SUGGESTIONS_LIMIT_PER_MINUTE_PER_USER


def _run(*, action: str, limit: int, kwargs: dict, operation):
    actor, err = require_login()
    if err:
        return err
    limited = rate_limit(
        key=f"aos:social:{action}:user:{actor}",
        ttl_seconds=60, limit=limit,
        message="Too many suggestion requests. Please try again shortly.",
    )
    if limited:
        social_log(action, outcome="rejected", reason="rate_limit")
        return limited
    return run_social_api(
        lambda: ok("Suggestions loaded." if action == "suggestions" else "Suggestion dismissed.", data=operation(actor, kwargs)),
        fallback="Failed to process suggested accounts.",
        log_title="AOS Suggested Accounts Failed",
        operation_name=action,
    )


def get_suggested_accounts_impl(**kwargs):
    return _run(
        action="suggestions", limit=GET_SUGGESTIONS_LIMIT_PER_MINUTE_PER_USER,
        kwargs=kwargs,
        operation=lambda actor, payload: SocialRecommendationService().get(actor=actor, payload=payload),
    )


def dismiss_suggested_account_impl(**kwargs):
    return _run(
        action="suggestion_dismiss", limit=DISMISS_SUGGESTION_LIMIT_PER_MINUTE_PER_USER,
        kwargs=kwargs,
        operation=lambda actor, payload: SocialRecommendationService().dismiss(actor=actor, payload=payload),
    )
