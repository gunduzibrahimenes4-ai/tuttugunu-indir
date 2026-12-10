"""Doğrudan medya, manifest ve ağ politikasının denetimli testleri."""
import socket
import threading

import pytest

import media
from test_app import FakeConnection, FakeResponse, fake, sample


def test_normalized_https_address():
    parsed = media.Fetcher.validate_url('https://BÜCHER.example:443/çiçek?q=örnek#başlık')
    assert parsed.geturl() == 'https://xn--bcher-kva.example/%C3%A7i%C3%A7ek?q=%C3%B6rnek'
    for url in ('https://[::1]/x', 'https://0x7f.0.0.1/x', 'https://example.org:/x', 'https://example.org./x'):
        with pytest.raises(media.MediaError) as error:
            media.Fetcher.validate_url(url)
        assert error.value.code == 'INVALID_URL'


def test_mixed_dns_answers_are_rejected_before_socket(monkeypatch):
    def fake_dns(*args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.1.1.1', 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('::ffff:127.0.0.1', 443, 0, 0)),
        ]

    def unexpected_socket(*args):
        pytest.fail('DNS yanıtları denetlenmeden soket oluşturuldu.')

    monkeypatch.setattr(media.socket, 'getaddrinfo', fake_dns)
    monkeypatch.setattr(media.socket, 'socket', unexpected_socket)
    with pytest.raises(media.MediaError) as error:
        media.PinnedHTTPS('example.org', timeout=1).connect()
    assert error.value.code == 'HOST_NOT_ALLOWED'


def test_html_base_nested_embed_and_opaque_choice(fake, sample, tmp_path):
    html = b"""<!doctype html><html><head><base href="/media/"></head>
                <body><video title="Ana kayit" src="main?signature=one"></video>
                <iframe src="embed"></iframe></body></html>"""
    FakeConnection.routes.update({
        (fake, '/index'): (html, 'text/html'),
        (fake, '/media/main?signature=one'): (sample.read_bytes(), 'application/octet-stream'),
        (fake, '/media/embed'): (b'<video title="Ek kayit" src="other?signature=two"></video>', 'text/html'),
        (fake, '/media/other?signature=two'): (sample.read_bytes(), 'application/octet-stream'),
    })
    url = f'https://{fake}/index'
    with pytest.raises(media.SelectionRequired) as error:
        media.resolve(media.Fetcher({fake}, 2**20), url, tmp_path)
    candidates = error.value.candidates
    assert [candidate['title'] for candidate in candidates] == ['Ana kayit', 'Ek kayit']
    assert len({candidate['source_id'] for candidate in candidates}) == 2
    assert 'signature' not in repr(candidates)
    fetch = media.Fetcher({fake}, 2**20)
    inputs = media.resolve(fetch, url, tmp_path, source_id=candidates[1]['source_id'])
    assert media.probe(inputs[0])['video'] == 'h264'
    assert 'signature' not in repr(fetch.diagnostics)


@pytest.mark.parametrize('body,mime', [
    (b'{"message":"yetki yok"}', 'video/mp4'),
    (b'<html><body>Kayit yok</body></html>', 'video/mp4'),
])
def test_error_body_and_mime_do_not_become_media(fake, tmp_path, body, mime):
    FakeConnection.routes[(fake, '/wrong')] = (body, mime)
    with pytest.raises(media.MediaError) as error:
        media.resolve(media.Fetcher({fake}, 2**20), f'https://{fake}/wrong', tmp_path)
    assert error.value.code in ('SOURCE_NOT_FOUND', 'FORMAT_UNSUPPORTED')


def test_private_hls_segment_is_rejected(fake, tmp_path):
    FakeConnection.routes[(fake, '/index.m3u8')] = (
        b'#EXTM3U\n#EXTINF:2,\nhttps://127.0.0.1/local.ts\n#EXT-X-ENDLIST\n',
        'application/vnd.apple.mpegurl',
    )
    with pytest.raises(media.MediaError) as error:
        media.resolve(media.Fetcher({fake}, 2**20), f'https://{fake}/index.m3u8', tmp_path)
    assert error.value.code == 'INVALID_URL'


def test_malformed_dash_reports_media_invalid(fake, tmp_path):
    FakeConnection.routes[(fake, '/bad.mpd')] = (b'<MPD><Period>', 'application/dash+xml')
    with pytest.raises(media.MediaError) as error:
        media.resolve(media.Fetcher({fake}, 2**20), f'https://{fake}/bad.mpd', tmp_path)
    assert error.value.code == 'MEDIA_INVALID'


def test_dash_short_finite_repetition():
    root, period = media.dash_root('''<MPD mediaPresentationDuration="PT5S"><Period>
        <AdaptationSet contentType="video"><Representation id="test">
            <SegmentTemplate media="$Time$.m4s" initialization="init.mp4">
                <SegmentTimeline><S t="0" d="2" r="-1"/></SegmentTimeline>
            </SegmentTemplate>
        </Representation></AdaptationSet>
        </Period></MPD>''')
    _, _, adaptation, representation = media.dash_choices(period, 'video')[0]
    assert media.dash_refs(root, period, adaptation, representation, 'https://example.org/') == [
        'init.mp4', '0.m4s', '2.m4s', '4.m4s',
    ]


def test_bmff_protection_marker_is_rejected(sample, tmp_path):
    protected = tmp_path / 'protected.mp4'
    protected.write_bytes(sample.read_bytes() + b'\x00\x00\x00\x08pssh')
    with pytest.raises(media.MediaError) as error:
        media.probe(protected)
    assert error.value.code == 'DRM_DETECTED'


def test_cancellation_during_transfer(fake, sample, tmp_path):
    cancelled = threading.Event()

    def update(**data):
        if data.get('state') == 'fetching':
            cancelled.set()

    fetch = media.Fetcher({fake}, 2**20, update, cancelled=cancelled.is_set)
    with pytest.raises(media.MediaError) as error:
        media.resolve(fetch, f'https://{fake}/sample.mp4', tmp_path)
    assert error.value.code == 'CANCELLED'


def test_loading_and_conversion_events_come_from_real_work(fake, sample, tmp_path):
    updates = []
    fetch = media.Fetcher({fake}, 2**20, lambda **event: updates.append(event))
    inputs = media.resolve(fetch, f'https://{fake}/sample.mp4', tmp_path)
    output, measured = media.convert(inputs, tmp_path, 'mp4', 2**20, 1080,
                                     update=lambda **event: updates.append(event))
    assert output.stat().st_size == measured['size'] > 0
    assert measured['width'] == 320 and measured['height'] == 180
    assert {'fetching', 'processing', 'verifying'} <= {event.get('state') for event in updates}
    assert any(event.get('bytes_total') == sample.stat().st_size for event in updates)
    assert all(event.get('progress') != 100 for event in updates)


def test_access_restriction_is_not_retried(fake, tmp_path):
    FakeConnection.routes[(fake, '/denied')] = (b'', 'text/html', 403)
    fetch = media.Fetcher({fake}, 2**20)
    with pytest.raises(media.MediaError) as error:
        media.resolve(fetch, f'https://{fake}/denied', tmp_path)
    assert error.value.code == 'ACCESS_RESTRICTED'
    assert [event['event'] for event in fetch.diagnostics] == ['http']


def test_ambiguous_content_length_is_rejected_before_body(fake, tmp_path, monkeypatch):
    original_header = FakeResponse.getheader

    def header(self, name, default=None):
        return '12, 20' if name == 'Content-Length' else original_header(self, name, default)

    def unexpected_read(self, count):
        pytest.fail('Aktarım başlığı doğrulanmadan gövde okundu.')

    monkeypatch.setattr(FakeResponse, 'getheader', header)
    monkeypatch.setattr(FakeResponse, 'read1', unexpected_read)
    with pytest.raises(media.MediaError) as error:
        media.resolve(media.Fetcher({fake}, 2**20), f'https://{fake}/sample.mp4', tmp_path)
    assert error.value.code == 'HTTP_ERROR'
