"""The phone side: every page can be added to the home screen."""

import json
import pathlib
import re
import struct

from fastapi.testclient import TestClient

import main

FRONTEND = pathlib.Path(__file__).resolve().parent.parent / "frontend"
# The public status page (status.html) is not the app: it links no manifest,
# which behind a sign-in proxy would ask for a sign-in.
PAGES = sorted(p for p in FRONTEND.glob("*.html") if p.name != "status.html")


def png_size(path):
    head = path.read_bytes()[:24]
    assert head[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", head[16:24])


def test_the_manifest_is_served_as_one():
    r = TestClient(main.app).get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    manifest = r.json()
    assert manifest["display"] == "standalone" and manifest["start_url"].endswith("index.html")


def test_its_icons_exist_at_the_sizes_it_names():
    manifest = json.loads((FRONTEND / "manifest.webmanifest").read_text())
    sizes = set()
    for icon in manifest["icons"]:
        w, h = png_size(FRONTEND / icon["src"])
        assert f"{w}x{h}" == icon["sizes"]
        sizes.add((icon["sizes"], icon.get("purpose", "any")))
    # What Android asks for before it offers to install.
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= sizes


def test_every_page_links_it_and_fits_a_phone():
    assert PAGES
    for page in PAGES:
        html = page.read_text()
        # With the cookie of a sign-in proxy (Authelia) in front, as the page itself.
        assert re.search(r'<link rel="manifest" href="manifest.webmanifest" crossorigin="use-credentials">', html), page.name
        assert 'content="width=device-width, initial-scale=1, viewport-fit=cover"' in html, page.name
