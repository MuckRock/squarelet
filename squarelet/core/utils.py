# Django
from django.conf import settings
from django.http import HttpResponseRedirect
from django.utils import timezone

# Standard Library
import logging
import os.path
import sys
from datetime import timedelta
from hashlib import md5
from urllib.parse import quote

# Third Party
import actstream
import requests
import stripe
from inflection import pluralize as inflection_pluralize
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from zenpy import Zenpy
from zenpy.lib.api_objects import Ticket

logger = logging.getLogger(__name__)

MAX_RETRIES = 10

# pylint:disable=too-many-positional-arguments


def new_action(
    actor, verb, action_object=None, target=None, public=False, description=None
):
    """Wrapper to send a new action and return the generated Action object."""
    action_signal = actstream.action.send(
        actor,
        verb=verb,
        action_object=action_object,
        target=target,
        public=public,
        description=description,
    )
    # action_signal = ((action_handler, Action))
    return action_signal[0][1]


def is_production_env():
    """Check if we are in a production environment"""
    return settings.ENV == "prod"


def get_stripe_dashboard_url(resource_type, resource_id):
    """Generate a Stripe dashboard URL for a given resource."""
    env_prefix = "" if is_production_env() else "test/"
    return f"https://dashboard.stripe.com/{env_prefix}{resource_type}/{resource_id}"


def file_path(base, _instance, filename):
    """Create a file path that fits within the 100 character limit"""
    # 100 character is the default character limit, subtract 8 to allow for unique
    # suffixes if necessary
    path_limit = 100 - 8

    path = os.path.join(base, filename)
    if len(path) <= path_limit:
        return path
    else:
        file_base, file_ext = os.path.splitext(filename)
        # file base must be no longer then the limit, minus the length of the base
        # directory, the file extensions, plus one for the '/'
        file_base = file_base[: path_limit - (len(base) + len(file_ext) + 1)]
        return os.path.join(base, f"{file_base}{file_ext}")


def retry_on_error(errors, func, *args, **kwargs):
    """Retry a function on error"""
    times = kwargs.pop("times", 0) + 1
    try:
        return func(*args, **kwargs)
    except errors as exc:
        if times > MAX_RETRIES:
            raise exc
        logger.warning(
            "Error, retrying #%d:\n\n%s", times, exc, exc_info=sys.exc_info()
        )
        return retry_on_error(errors, func, times=times, *args, **kwargs)


def mailchimp_subscribe(emails, list_=settings.MAILCHIMP_LIST_DEFAULT):
    """Adds the email to the mailing list throught the MailChimp API.
    https://mailchimp.com/developer/marketing/api/lists/"""

    in_dev_env = settings.ENV in ("staging", "dev")
    missing_api_key = not settings.MAILCHIMP_API_KEY
    if in_dev_env or missing_api_key:
        return None

    api_url = f"{settings.MAILCHIMP_API_ROOT}/lists/{list_}/"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"apikey {settings.MAILCHIMP_API_KEY}",
    }
    data = {
        "members": [
            {
                "email_address": email,
                "status": "subscribed",
            }
            for email in emails
        ]
    }
    response = retry_on_error(
        requests.ConnectionError, requests.post, api_url, json=data, headers=headers
    )
    return response


def mailchimp_journey(email, journey):
    """Trigger a mailchimp journey for the given email address"""

    in_dev_env = settings.ENV in ("staging", "dev")
    missing_api_key = not settings.MAILCHIMP_API_KEY
    if in_dev_env or missing_api_key:
        return None

    # IDs for our journeys
    journey_map = {
        "keh": (12, 68, "64f4342878"),
        "verified": (45, 345, "20aa4a931d"),
        "welcome_sq": (24, 303, "20aa4a931d"),
        "welcome_mr": (37, 304, "20aa4a931d"),
        "verified_premium_org": (55, 442, "20aa4a931d"),
        "unverified_premium_org": (56, 441, "20aa4a931d"),
    }
    journey_id, step_id, list_id = journey_map[journey]

    subscriber_hash = md5(email.lower().encode()).hexdigest()

    # first ensure they are in the proper audience
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"apikey {settings.MAILCHIMP_API_KEY}",
    }
    api_url = f"{settings.MAILCHIMP_API_ROOT}/lists/{list_id}/members/{subscriber_hash}"
    data = {
        "email_address": email,
        "status": "subscribed",
    }
    response = None
    try:
        response = retry_on_error(
            requests.ConnectionError, requests.put, api_url, json=data, headers=headers
        )
        if response.status_code >= 400:
            raise ValueError(
                f"Error adding {email} to audience: "
                f"{response.status_code} {response.text}"
            )
    except (requests.ConnectionError, ValueError):
        logger.error("[JOURNEY] Error adding to audience", exc_info=sys.exc_info())

    api_url = (
        f"{settings.MAILCHIMP_API_ROOT}/customer-journeys/journeys/"
        f"{journey_id}/steps/{step_id}/actions/trigger"
    )
    data = {"email_address": email}
    try:
        response = retry_on_error(
            requests.ConnectionError, requests.post, api_url, json=data, headers=headers
        )
        if response.status_code >= 400:
            raise ValueError(
                f"Error starting journey for {email}: "
                f"{response.status_code} {response.text}"
            )
    except (requests.ConnectionError, ValueError):
        logger.error("[JOURNEY] Error starting journey", exc_info=sys.exc_info())
    return response


def create_zendesk_ticket(subject, description, priority="normal", tags=None):
    """
    Create a Zendesk ticket using the Zenpy library.

    This function creates a new ticket in Zendesk to track issues that require
    staff intervention, such as an organization updating its profile details.
    """
    missing_config = not all(
        getattr(settings, attr, None)
        for attr in ["ZENDESK_EMAIL", "ZENDESK_TOKEN", "ZENDESK_SUBDOMAIN"]
    )
    if not is_production_env() or missing_config:
        logger.info(
            "Skipping Zendesk ticket creation (dev_env=%s, missing_config=%s): %s",
            not is_production_env(),
            missing_config,
            subject,
        )
        return None
    try:
        # Initialize Zenpy client
        zenpy_client = Zenpy(
            email=settings.ZENDESK_EMAIL,
            token=settings.ZENDESK_TOKEN,
            subdomain=settings.ZENDESK_SUBDOMAIN,
        )

        # Create ticket object
        ticket = Ticket(
            subject=subject,
            description=description,
            priority=priority,
            tags=tags or [],
        )

        # Create the ticket
        created_ticket = zenpy_client.tickets.create(ticket)

        logger.info(
            "Created Zendesk ticket #%s: %s",
            created_ticket.ticket.id,
            subject,
        )

        return created_ticket

    except Exception as exc:
        logger.error(
            "Failed to create Zendesk ticket: %s",
            subject,
            exc_info=sys.exc_info(),
        )
        raise exc


def format_stripe_error(error):
    """
    Translate Stripe errors into human-readable messages.

    This function handles different types of Stripe errors and returns appropriate
    user-facing messages. All errors are logged for debugging and monitoring.
    """
    # CardErrors - show detailed user messages
    # These are user-facing errors where Stripe provides helpful messages
    if isinstance(error, stripe.CardError):
        # Stripe's user_message is already user-friendly for card errors
        user_message = str(error)
        # Except this one, which tells a developer how to retry the request.
        if error.code == "subscription_payment_intent_requires_action":
            user_message = (
                "Your bank asked to verify this payment, which we can't do here. "
                "Please try a different card, or contact info@muckrock.com."
            )
        logger.error("Stripe CardError: %s", error, exc_info=sys.exc_info())
        return user_message

    # Technical errors - show generic message
    # These require support intervention, so don't expose technical details
    error_type = type(error).__name__
    error_message = str(error)

    subject = quote("Payment Processing Error")
    body = quote(f"Error Type: {error_type}\nError Message: {error_message}")
    mailto_link = (
        f'<a href="mailto:info@muckrock.com?subject={subject}&body={body}">'
        f"contact support</a>"
    )

    generic_message = (
        "We're unable to process your payment at this time. "
        f"Please try again later or {mailto_link} for assistance."
    )

    # Log all technical errors for debugging
    logger.error("Stripe error: %s", error, exc_info=sys.exc_info())

    return generic_message


def pluralize(count: int, word: str) -> str:
    """
    Helper function for pluralization.
    Returns the singular form if count is 1, otherwise returns the plural form.

    Examples:
        f"{count} {pluralize(count, 'invitation')}" -> "1 invitation" or "2 invitations"
        f"{count} {pluralize(count, 'category')}" -> "1 category" or "2 categories"
    """
    return word if count == 1 else inflection_pluralize(word)


def get_redirect_url(request, fallback):
    """
    Try to get a redirect URL from HTTP_REFERER header first,
    falling back to the provided fallback if not available.
    This way, we can send users back to the page they came from.
    """
    referer = request.META.get("HTTP_REFERER")
    if referer:
        return HttpResponseRedirect(referer)

    # If fallback is already an HttpResponseRedirect, return it
    if isinstance(fallback, HttpResponseRedirect):
        return fallback

    # Otherwise, treat it as a URL string
    return HttpResponseRedirect(fallback)


def is_rate_limited(
    user,
    count_fn,
    limit,
    window_seconds,
    zendesk_subject=None,
    zendesk_description=None,
    extra_tags=None,
):
    """
    Generic rate-limiter.

    Args:
        user: The user performing the action
        count_fn: The function we use to count
        limit: Max allowed actions
        window_seconds: Duration of the window in seconds
        zendesk_subject: Optional subject for Zendesk ticket if rate limited
        zendesk_description: Optional description for Zendesk ticket
        extra_tags: Optional list of additional Zendesk tags

    Returns:
        True if rate limited, False otherwise.
    """
    window_start = timezone.now() - timedelta(seconds=window_seconds)
    recent_actions = count_fn(user, window_start)

    if recent_actions >= limit:
        if zendesk_subject and zendesk_description:
            # Always include "rate-limit", allow caller to add additional tags
            tags = ["rate-limit"]
            if extra_tags:
                tags.extend(extra_tags)
            create_zendesk_ticket(
                subject=zendesk_subject,
                description=zendesk_description,
                tags=tags,
            )
        return True

    return False


def requests_retry_session(
    retries=3,
    backoff_factor=0.3,
    status_forcelist=(429, 500, 502, 503, 504),
    session=None,
):
    """Automatic retries for HTTP requests.
    See: https://www.peterbe.com/plog/best-practice-with-retries-with-requests
    """
    session = session or requests.Session()
    retry = Retry(
        total=retries,
        read=retries,
        connect=retries,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session
