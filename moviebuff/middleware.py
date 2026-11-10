import secrets
import uuid

from django.conf import settings

from moviebuff.logs import log_evt, request_id_var


class CorrelationIdMiddleware:
    """Propagate a correlation id for each request and response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.request_id = request_id
        token = request_id_var.set(request_id)
        try:
            response = self.get_response(request)
        finally:
            request_id_var.reset(token)
        response["X-Request-ID"] = request_id
        return response


class RequestLoggingMiddleware:
    """Log incoming HTTP requests when enabled."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(settings, "LOG_REQUESTS", False):
            log_evt(
                "incoming_request",
                method=request.method,
                path=request.get_full_path(),
                body=request.body,
            )
        return self.get_response(request)


def content_security_policy(nonce: str) -> str:
    """Return the policy for a page whose own inline scripts and styles carry ``nonce``."""
    nonced = f"'self' 'nonce-{nonce}'"
    directives = {
        "default-src": "'self'",
        "script-src": nonced,
        "style-src": nonced,
        # Posters and avatars come from TMDB and from any peer, and Bootstrap
        # draws its form controls with data: images.
        "img-src": "'self' https: data:",
        "font-src": "'self'",
        "connect-src": "'self'",
        "object-src": "'none'",
        "base-uri": "'self'",
        "form-action": "'self'",
        "frame-ancestors": "'none'",
        "worker-src": "'self'",
        "manifest-src": "'self'",
    }
    return "; ".join(f"{name} {value}" for name, value in directives.items())


class ContentSecurityPolicyMiddleware:
    """Send every page a Content-Security-Policy keyed to a nonce of its own.

    Only what the server wrote into the page carries the nonce, so a script or a
    handler that reached the markup any other way — a peer's post, a member's
    profile — does not run. JSON and ActivityPub answers are not documents a
    browser runs anything in, and go without.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.csp_nonce = secrets.token_urlsafe(18)
        response = self.get_response(request)
        if _is_page(response) and not _is_debug_page(response):
            header = (
                "Content-Security-Policy-Report-Only"
                if settings.CSP_REPORT_ONLY
                else "Content-Security-Policy"
            )
            response.setdefault(header, content_security_policy(request.csp_nonce))
        return response


def _is_page(response) -> bool:
    return response.get("Content-Type", "").split(";")[0].strip() == "text/html"


def _is_debug_page(response) -> bool:
    # Django's own error pages under DEBUG carry inline script and style with no
    # nonce, and are useless unstyled.
    return settings.DEBUG and response.status_code >= 400
