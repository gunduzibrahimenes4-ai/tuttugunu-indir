import os,sys,time,subprocess,base64,importlib
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import media
import app as server

@pytest.fixture(scope='session')
def sample(tmp_path_factory):
    p=tmp_path_factory.mktemp('media')/'source.mp4'
    subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','testsrc2=size=320x180:rate=15','-f','lavfi','-i','sine=frequency=440:sample_rate=44100','-t','2','-c:v','libx264','-c:a','aac','-movflags','+faststart',str(p)],check=True)
    return p

class FakeResponse:
    def __init__(self,body,mime='video/mp4',status=200,location=None):self.body=body;self.mime=mime;self.status=status;self.location=location;self.pos=0
    def getheader(self,key,default=None):return {'Content-Type':self.mime,'Content-Length':str(len(self.body)),'Location':self.location}.get(key,default)
    def read1(self,n):chunk=self.body[self.pos:self.pos+n];self.pos+=len(chunk);return chunk
class FakeConnection:
    routes={}
    def __init__(self,host,**kw):self.host=host
    def request(self,method,path,headers):self.path=path
    def getresponse(self):return FakeResponse(*self.routes[(self.host,self.path)])
    def close(self):pass

@pytest.fixture
def fake(monkeypatch,sample):
    host='interactive-examples.mdn.mozilla.net'; FakeConnection.routes={(host,'/sample.mp4'):(sample.read_bytes(),),(host,'/page'): (b'<html><video src="/sample.mp4"></video></html>','text/html')}; monkeypatch.setattr(media,'PinnedHTTPS',FakeConnection);return host

@pytest.mark.parametrize('fmt',['mp4','webm','mkv','mp3','m4a'])
def test_formats(sample,tmp_path,fmt):
    output,meta=media.convert([sample],tmp_path,fmt,16*1024*1024)
    assert output.stat().st_size>1000 and meta['duration']>=1.9
    assert meta['audio']; assert bool(meta['video'])==(fmt not in ('mp3','m4a'))

def test_network_guards(fake,tmp_path):
    f=media.Fetcher({fake},1024*1024)
    for u in ('http://'+fake+'/sample.mp4','https://127.0.0.1/a','https://'+fake+'@other.com/a','https://'+fake+':444/a'):
        with pytest.raises(media.MediaError):f.check(u)
    FakeConnection.routes[(fake,'/redirect')]=(b'','text/plain',302,'https://other.com/file.mp4')
    with pytest.raises(media.MediaError,match='izin listesinde'):f.read('https://'+fake+'/redirect')
    with pytest.raises(media.MediaError,match='boyutu'):media.Fetcher({fake},10).read('https://'+fake+'/sample.mp4',tmp_path/'input')

def test_html(fake,tmp_path):
    paths=media.resolve(media.Fetcher({fake},1024*1024),'https://'+fake+'/page',tmp_path)
    assert media.probe(paths[0])['height']==180

def test_hls(fake,sample,tmp_path):
    subprocess.run(['ffmpeg','-v','error','-y','-i',str(sample),'-c','copy','-hls_time','1','-hls_playlist_type','vod',str(tmp_path/'index.m3u8')],check=True)
    for p in tmp_path.glob('*.ts'):FakeConnection.routes[(fake,'/'+p.name)]=(p.read_bytes(),'video/mp2t')
    FakeConnection.routes[(fake,'/index.m3u8')]=((tmp_path/'index.m3u8').read_bytes(),'application/vnd.apple.mpegurl')
    FakeConnection.routes[(fake,'/master.m3u8')]=(b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000,RESOLUTION=320x180\nindex.m3u8\n','application/vnd.apple.mpegurl')
    dest=tmp_path/'job';dest.mkdir();paths=media.resolve(media.Fetcher({fake},4*1024*1024),'https://'+fake+'/master.m3u8',dest,480)
    out,meta=media.convert(paths,dest,'mp4',4*1024*1024)
    assert meta['audio'] and meta['video'] and meta['duration']>=1.9

def test_dash(fake,sample,tmp_path):
    # ISO BMFF full file referenced as single SegmentURL in a static SegmentList.
    FakeConnection.routes[(fake,'/static.mpd')]=(b'<MPD type="static"><Period><AdaptationSet mimeType="video/mp4"><Representation height="180" bandwidth="100000"><SegmentList><SegmentURL media="sample.mp4"/></SegmentList></Representation></AdaptationSet></Period></MPD>','application/dash+xml')
    paths=media.resolve(media.Fetcher({fake},4*1024*1024),'https://'+fake+'/static.mpd',tmp_path)
    out,meta=media.convert(paths,tmp_path,'mp4',4*1024*1024)
    assert meta['duration']>=1.9

def test_protection(fake,tmp_path):
    FakeConnection.routes[(fake,'/encrypted.m3u8')]=(b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\n#EXTINF:2,\nseg.ts\n#EXT-X-ENDLIST','application/vnd.apple.mpegurl')
    with pytest.raises(media.MediaError,match='Şifreli'):media.resolve(media.Fetcher({fake},1024*1024),'https://'+fake+'/encrypted.m3u8',tmp_path)
    FakeConnection.routes[(fake,'/drm.mpd')]=(b'<MPD><Period><ContentProtection/></Period></MPD>','application/dash+xml')
    with pytest.raises(media.MediaError,match='DRM'):media.resolve(media.Fetcher({fake},1024*1024),'https://'+fake+'/drm.mpd',tmp_path)

def test_api_end_to_end(fake):
    c=TestClient(server.app); assert c.get('/').status_code==200
    headers={'Origin':'http://testserver'}; payload={'url':'https://'+fake+'/sample.mp4','format':'mp4','permitted':True}
    assert c.post('/api/jobs',json=payload).status_code==403
    assert c.post('/api/jobs',json={**payload,'permitted':False},headers=headers).status_code==400
    r=c.post('/api/jobs',json=payload,headers=headers);assert r.status_code==202,r.text
    jid=r.json()['id']; end=time.monotonic()+20
    while time.monotonic()<end:
        j=next(j for j in c.get('/api/jobs').json() if j['id']==jid)
        if j['state'] in ('ready','failed'):break
        time.sleep(.1)
    assert j['state']=='ready',j
    r=c.get('/api/jobs/'+jid+'/file'); assert r.status_code==200 and 'attachment;' in r.headers['content-disposition'] and len(r.content)>1000
    assert c.get('/api/jobs/'+jid+'/play',headers={'Range':'bytes=0-31'}).status_code==206
    other=TestClient(server.app);assert other.get('/api/jobs/'+jid+'/file').status_code==404
    assert c.post('/api/jobs/'+jid+'/delete',json={},headers=headers).status_code==200
    assert c.get('/api/jobs/'+jid+'/file').status_code==404

def test_web_auth(monkeypatch):
    monkeypatch.setattr(server,'WEB',True); monkeypatch.setattr(server,'ORIGIN','https://testserver'); monkeypatch.setattr(server,'PASSWORD','a'*32)
    c=TestClient(server.app,base_url='https://testserver');assert c.get('/health').status_code==200
    assert c.get('/').status_code==401
    r=c.get('/',auth=('videoal','a'*32)); assert r.status_code==200 and 'Secure' in r.headers['set-cookie']

def test_real_dash_template(fake,sample,tmp_path):
    d=tmp_path/'dash';d.mkdir()
    subprocess.run(['ffmpeg','-v','error','-y','-i',str(sample),'-c','copy','-seg_duration','1','-use_template','1','-use_timeline','1','-f','dash','index.mpd'],cwd=d,check=True)
    for p in d.iterdir():FakeConnection.routes[(fake,'/dash/'+p.name)]=(p.read_bytes(),'application/dash+xml' if p.suffix=='.mpd' else 'application/octet-stream')
    dest=tmp_path/'job';dest.mkdir();inputs=media.resolve(media.Fetcher({fake},4*1024*1024),'https://'+fake+'/dash/index.mpd',dest)
    assert len(inputs)==2
    _,meta=media.convert(inputs,dest,'mp4',4*1024*1024)
    assert meta['audio'] and meta['video'] and meta['duration']>=1.9

def test_real_hls_separate_fmp4(fake,sample,tmp_path):
    for kind,map_ in [('video','0:v:0'),('audio','0:a:0')]:
        d=tmp_path/kind;d.mkdir()
        subprocess.run(['ffmpeg','-v','error','-y','-i',str(sample),'-map',map_,'-c','copy','-hls_segment_type','fmp4','-hls_time','1','-hls_playlist_type','vod','index.m3u8'],cwd=d,check=True)
        for p in d.iterdir():FakeConnection.routes[(fake,'/'+kind+'/'+p.name)]=(p.read_bytes(),'application/vnd.apple.mpegurl' if p.suffix=='.m3u8' else 'application/octet-stream')
    FakeConnection.routes[(fake,'/master.m3u8')]=(b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="default",DEFAULT=YES,URI="audio/index.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=100000,RESOLUTION=320x180,AUDIO="a"\nvideo/index.m3u8\n','application/vnd.apple.mpegurl')
    dest=tmp_path/'job';dest.mkdir();inputs=media.resolve(media.Fetcher({fake},4*1024*1024),'https://'+fake+'/master.m3u8',dest)
    assert len(inputs)==2
    _,meta=media.convert(inputs,dest,'mp4',4*1024*1024)
    assert meta['audio'] and meta['video'] and meta['duration']>=1.9

def test_ld(fake,tmp_path):
    FakeConnection.routes[(fake,'/ld')]=(b'<html><script type="application/ld+json">{"@type":"VideoObject","contentUrl":"/sample.mp4"}</script></html>','text/html')
    inputs=media.resolve(media.Fetcher({fake},1024*1024),'https://'+fake+'/ld',tmp_path)
    assert media.probe(inputs[0])['height']==180

def test_authenticated_web_download(fake,monkeypatch):
    monkeypatch.setattr(server,'WEB',True); monkeypatch.setattr(server,'ORIGIN','https://testserver'); monkeypatch.setattr(server,'PASSWORD','b'*32)
    c=TestClient(server.app,base_url='https://testserver',headers={'Authorization':'Basic '+__import__('base64').b64encode(('videoal:'+'b'*32).encode()).decode()});assert c.get('/').status_code==200
    headers={'Origin':'https://testserver'}
    r=c.post('/api/jobs',json={'url':'https://'+fake+'/page','format':'mp4','permitted':True},headers=headers)
    assert r.status_code==202,r.text
    jid=r.json()['id']; end=time.monotonic()+20
    while time.monotonic()<end:
        j=next(x for x in c.get('/api/jobs').json() if x['id']==jid)
        if j['state'] in ('ready','failed'):break
        time.sleep(.1)
    assert j['state']=='ready',j
    r=c.get('/api/jobs/'+jid+'/file'); assert r.status_code==200 and r.headers['content-type']=='video/mp4' and 'attachment;' in r.headers['content-disposition'] and len(r.content)==j['meta']['size']
    assert c.post('/api/jobs/'+jid+'/delete',json={},headers=headers).status_code==200

def test_brand_assets_and_csp():
    from html.parser import HTMLParser
    class Markup(HTMLParser):
        def __init__(self):super().__init__();self.ids=[];self.refs=[];self.inline=[]
        def handle_starttag(self,tag,attrs):
            a=dict(attrs)
            if 'id' in a:self.ids.append(a['id'])
            for v in a.values():
                if v and v.startswith('url(#') and v.endswith(')'):self.refs.append(v[5:-1])
            if 'style' in a or any(k.startswith('on') for k in a):self.inline.append(tag)
    c=TestClient(server.app);r=c.get('/');assert r.status_code==200
    parser=Markup();parser.feed(r.text)
    assert len(parser.ids)==len(set(parser.ids)) and set(parser.refs)<=set(parser.ids)
    assert not parser.inline and {'boat-stage','active-voyage','theme'}<=set(parser.ids)
    assert 'script-src \'self\'' in r.headers['content-security-policy']
    for name in ('app.js','style.css','brand.css','favicon.svg'):
        assert c.get('/static/'+name).status_code==200
    assert 'prefers-reduced-motion' in c.get('/static/brand.css').text
