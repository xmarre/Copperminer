"""Temporary live markup probe; no image downloads."""
import unittest
from urllib.parse import urlsplit
from collections import Counter
import requests
from bs4 import BeautifulSoup
import avpgalaxy
import gallery_ripper as gr

URL = "https://www.avpgalaxy.net/alien-movies/prometheus/gallery/behind-the-scenes/"

class LiveProbe(unittest.TestCase):
    def test_live_metadata(self):
        try:
            response = requests.get(URL, headers={"User-Agent": gr.DEFAULT_USER_AGENT},
                                    timeout=12, allow_redirects=True)
            print("AVP_PROBE", response.status_code, response.url, len(response.content))
            if response.status_code != 200:
                return
            soup = BeautifulSoup(response.text, "html.parser")
            content, title = avpgalaxy._content(response.text)
            print("AVP_CONTENT", title, content.name, content.get("class"), len(content.find_all("img")))
            print("AVP_ANCHORS", Counter(urlsplit(a.get("href", "")).path.rsplit(".", 1)[-1].lower()
                    for a in content.select("a[href]") if a.find("img")).most_common(10))
            for a in content.select("a[href]"):
                if a.find("img"):
                    print("AVP_SAMPLE", str(a)[:1000])
                    if getattr(self, "_samples", 0) >= 3:
                        break
                    self._samples = getattr(self, "_samples", 0) + 1
            images = list(avpgalaxy._direct_images(content, response.url))
            print("AVP_DIRECT", len(images), images[:3])
            print("AVP_PAGINATION", list(avpgalaxy._pagination(content, response.url, URL))[:10])
        except requests.RequestException as exc:
            print("AVP_PROBE_ERROR", type(exc).__name__, str(exc)[:300])
