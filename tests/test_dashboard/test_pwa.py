"""Progressive web app: manifest, service worker and offline page."""
import json

import pytest
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_manifest_is_public_and_installable(client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200 and r["Content-Type"] == "application/manifest+json"
    m = json.loads(r.content)
    assert m["start_url"] == "/dashboard/" and m["display"] == "standalone" and m["scope"] == "/"
    sizes = {(i["sizes"], i.get("purpose", "any")) for i in m["icons"]}
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= sizes


def test_service_worker_is_served_from_root_and_never_cached(client):
    r = client.get("/sw.js")
    assert r.status_code == 200 and r["Content-Type"] == "application/javascript"
    assert "no-cache" in r["Cache-Control"] and r["Service-Worker-Allowed"] == "/"
    body = r.content.decode()
    # live invoice data and the admin must never be served from the cache
    for path in (r"/^\/api\//", r"/^\/dashboard\/api\//", r"/^\/admin\//"):
        assert path in body
    assert '"/offline/"' in body and "{%" not in body


def test_service_worker_version_is_stable(client):
    first = client.get("/sw.js").content
    assert first == client.get("/sw.js").content


def test_offline_page_needs_no_login(client):
    r = client.get(reverse("pwa-offline"))
    assert r.status_code == 200 and b"You are offline" in r.content


def test_dashboard_links_the_manifest_and_registers_the_worker(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("staff", is_staff=True))
    html = client.get(reverse("dashboard:index")).content.decode()
    assert 'rel="manifest" href="/manifest.webmanifest"' in html
    assert "apple-touch-icon" in html and "pwa.js" in html and 'id="install-app"' in html
