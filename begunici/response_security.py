"""Keep private pages out of shared caches and restrict script origins."""
from django.utils.cache import add_never_cache_headers


class BrowserSecurityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.get("Content-Type", "").startswith("text/html"):
            # Existing templates still rely on inline handlers. No remote scripts.
            response.setdefault("Content-Security-Policy",
                                "script-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'self'")
        if request.path_info in ("/login/", "/logout/") or getattr(getattr(request, "user", None), "is_authenticated", False):
            if "no-store" not in response.get("Cache-Control", "").lower():
                add_never_cache_headers(response)
        return response
