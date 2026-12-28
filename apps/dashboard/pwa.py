"""
Progressive web app endpoints, mounted at the site root (config/urls.py):

    GET /manifest.webmanifest   web app manifest (name, icons, start URL)
    GET /sw.js                  service worker; at the root so its scope is the whole site
    GET /offline/               page the service worker shows without a connection

All three are public: they hold no invoice data, and the browser fetches them
before anyone signs in.
"""
import hashlib

from django.conf import settings
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET


@require_GET
@cache_control(max_age=3600, public=True)
def manifest(request):
    body = render_to_string("pwa/manifest.webmanifest", request=request)
    return HttpResponse(body, content_type="application/manifest+json")


@require_GET
@cache_control(no_cache=True, max_age=0)
def service_worker(request):
    # The version changes whenever a static URL in the worker changes (hashed file
    # names in production), so each deploy installs a fresh worker and cache.
    draft = render_to_string("pwa/sw.js", {"version": "", "static_prefix": settings.STATIC_URL})
    version = hashlib.sha256(draft.encode()).hexdigest()[:12]
    body = render_to_string("pwa/sw.js", {"version": version, "static_prefix": settings.STATIC_URL})
    response = HttpResponse(body, content_type="application/javascript")
    response["Service-Worker-Allowed"] = "/"
    return response


@require_GET
def offline(request):
    return HttpResponse(render_to_string("pwa/offline.html", request=request))
