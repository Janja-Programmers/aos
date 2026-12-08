"""Owner/role-authorized discovery of Media upload policy; no storage access."""
from aos.api.media.validators import reject_unknown_fields
from aos.api.shared.auth import require_authenticated_user
from aos.api.shared.rate_limit import rate_limit, rate_limit_key
from aos.api.shared.responses import fail, ok
from aos.services.media.media_capabilities import describe_media_purpose
from aos.services.media.media_purposes import get_media_purpose
from aos.services.media.resource_authorization import ResourceAuthorizationError, assert_purpose_upload_allowed


def get_capabilities_impl(**kwargs):
    user, err = require_authenticated_user()
    if err:
        return err
    limited = rate_limit(key=rate_limit_key("media", "capabilities", "user", user), ttl_seconds=60,
                         limit=120, message="Too many media policy requests. Please try again shortly.")
    if limited:
        return limited
    invalid = reject_unknown_fields(kwargs, allowed={"purpose"})
    if invalid:
        return invalid
    policy = get_media_purpose(kwargs.get("purpose"))
    if policy is None or not policy.client_upload_allowed:
        return fail("Invalid media purpose.", error="INVALID_MEDIA_PURPOSE")
    try:
        assert_purpose_upload_allowed(user=user, policy=policy)
    except ResourceAuthorizationError:
        return fail("Media access denied.", error="MEDIA_ACCESS_DENIED")
    return ok("Media upload capabilities.", data=describe_media_purpose(policy))
