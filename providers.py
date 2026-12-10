"""Sağlayıcı yönlendirmesi. Ağ izni ayrıca tam alan adı listesinden gelir."""
from dataclasses import dataclass
import re
from urllib.parse import parse_qs, unquote, urlsplit


@dataclass(frozen=True)
class Provider:
    key: str
    name: str
    hosts: tuple[str, ...]
    extractors: tuple[str, ...] = ()
    assets: tuple[str, ...] = ()
    page_pattern: str = ""
    policy: str = "public"

    def is_page(self, url):
        page = urlsplit(url)
        if self.key == "youtube" and page.path == "/watch":
            return bool(re.fullmatch(r"[A-Za-z0-9_-]{11}", parse_qs(page.query).get("v", [""])[0]))
        if page.hostname in ("vm.tiktok.com", "vt.tiktok.com", "fb.watch"):
            return bool(re.fullmatch(r"/[A-Za-z0-9_-]{3,30}/?", page.path))
        return not self.page_pattern or bool(re.search(self.page_pattern, page.path, re.I))


PROVIDERS = (
    Provider("now", "NOW TV", ("nowtv.com.tr", "www.nowtv.com.tr")),
    Provider("kanald", "Kanal D", ("kanald.com.tr", "www.kanald.com.tr")),
    Provider("star", "Star TV", ("startv.com.tr", "www.startv.com.tr")),
    Provider("tv8", "TV8", ("tv8.com.tr", "www.tv8.com.tr")),
    Provider("show", "Show TV", ("showtv.com.tr", "www.showtv.com.tr")),
    Provider("atv", "ATV", ("atv.com.tr", "www.atv.com.tr")),
    Provider("trt", "TRT", ("trt1.com.tr", "www.trt1.com.tr", "trtizle.com", "www.trtizle.com",
                             "trtcocuk.net.tr", "www.trtcocuk.net.tr"), ("TrtCocukVideo",)),
    Provider("tabii", "tabii", ("tabii.com", "www.tabii.com"), policy="subscription"),
    Provider("exxen", "Exxen", ("exxen.com", "www.exxen.com"), policy="subscription"),
    Provider("youtube", "YouTube", ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"),
             ("Youtube",), ("www.youtube-nocookie.com",),
             r"^/(?:shorts/|embed/)?[A-Za-z0-9_-]{11}/?$"),
    Provider("instagram", "Instagram", ("instagram.com", "www.instagram.com"), ("Instagram",),
             page_pattern=r"^/(?:p|reel|tv)/[^/]+/?$"),
    Provider("x", "X", ("x.com", "www.x.com", "twitter.com", "www.twitter.com"), ("Twitter",),
             ("api.x.com", "api.twitter.com", "video.twimg.com"),
             r"/status(?:es)?/[0-9]+(?:/video/[0-9]+)?/?$"),
    Provider("tiktok", "TikTok", ("tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"),
             ("TikTok", "TikTokVM"),
             page_pattern=r"^/@[^/]+/video/[0-9]+/?$"),
    Provider("facebook", "Facebook", ("facebook.com", "www.facebook.com", "m.facebook.com", "fb.watch"),
             ("Facebook", "FacebookRedirectURL"),
             ("web.facebook.com",),
             page_pattern=r"(?:^/watch(?:/|$)|/videos/[0-9]+|^/reel/[0-9]+|^/video\.php$)"),
    Provider("vimeo", "Vimeo", ("vimeo.com", "www.vimeo.com", "player.vimeo.com"), ("Vimeo",),
             ("player.vimeo.com",), r"/[0-9]+/?$", "explicit_download"),
    Provider("dailymotion", "Dailymotion", ("dailymotion.com", "www.dailymotion.com", "dai.ly"), ("Dailymotion",),
             ("geo.dailymotion.com", "www.dailymotion.com"), r"^/(?:embed/video/|video/)?[a-z0-9]+/?$"),
    Provider("wikimedia", "Wikimedia Commons", ("commons.wikimedia.org",), ("Wikimedia",),
             ("upload.wikimedia.org",), r"^/wiki/File(?::|%3A)"),
    Provider("archive", "Internet Archive", ("archive.org", "www.archive.org"), ("ArchiveOrg",),
             page_pattern=r"^/details/[a-z0-9_.-]+/?$"),
)
GENERAL = Provider("general", "Genel web sayfası", ())
BY_HOST = {host: provider for provider in PROVIDERS for host in provider.hosts}


def provider_for(url):
    return BY_HOST.get(urlsplit(url).hostname, GENERAL)


def blocked_page_path(url):
    # Sıradan bölüm adlarındaki sözcükler yerine açık giriş/izin rotaları.
    return bool(re.search(
        r"(?:^|/)(?:accounts/login|login|signin|sign-in|consent|captcha|challenge|checkpoint|subscribe)(?:/|$)",
        unquote(urlsplit(url).path), re.I,
    ))
