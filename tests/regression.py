"""在 VideoParser 根目录用 .venv/bin/python 运行。仅复制源文件，使用本机测试数据和临时数据库。"""
import base64
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import requests

BLUE = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAACXBIWXMAAAABAAAAAQBPJcTWAAAAFElEQVR4nGNkYPjLgA2wYBUdtBIAzzEBGxVmohQAAAAASUVORK5CYII=')
RED = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAACXBIWXMAAAABAAAAAQBPJcTWAAAAEklEQVR4nGP8w4AdsOAQH6QSANBkARqrv8JBAAAAAElFTkSuQmCC')


class LocalSource(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/api/health':
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(self.server.health).encode())
            return
        if self.path == '/partial.mp4' and self.headers.get('Range'):
            self.server.range_seen = self.headers['Range']
            self.send_response(416)
            self.send_header('Content-Range', 'bytes */10')
            self.end_headers()
            return
        if self.path.startswith('/match'):
            # 两个请求都开始后，错开返回。若新版本串行写入，也允许继续。
            try:
                self.server.barrier.wait(3)
            except threading.BrokenBarrierError:
                pass
            if self.path == '/matchB.png':
                time.sleep(0.25)
        mime, data = 'image/png', RED if self.path == '/matchB.png' else BLUE
        if self.path.endswith('.wav'):
            with io.BytesIO() as buf:
                with wave.open(buf, 'wb') as audio:
                    audio.setparams((1, 2, 8000, 0, 'NONE', ''))
                    audio.writeframes(b'\0\0' * 800)
                mime, data = 'audio/wav', buf.getvalue()
        if self.path == '/gallery.html':
            mime = 'text/html'
            data = b'<html><head><title>Album</title><meta property="og:image" content="/one.png"></head><body><img src="/one.png"></body></html>'
        if self.path == '/partial.mp4':
            mime, data = 'video/mp4', b'0123456789'
        if self.path == '/online.mp4':
            mime, data = 'video/mp4', (out / 'online.mp4').read_bytes()
        if self.path == '/bad.mp4':
            mime, data = 'application/json', b'{"error":true}'
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Review(unittest.TestCase):
    def setUp(self):
        self.cfg = {**config.DEFAULTS, 'download_dir': str(out / self._testMethodName),
                    'safe_mode': False, 'concurrency': 2, 'use_browser_cookies': False}

    def parse(self, *names):
        return parse.parse_text('\n'.join(base + name for name in names), self.cfg)

    def download(self, *tokens):
        job = Job('link', '本机测试')
        pipeline.run_downloads(job, self.cfg, list(tokens))
        return job.snapshot()

    def test_select_gallery_preserves_numbering_and_full_download(self):
        page = dict(id="album", title="海岸线", url=base+"set", ext=".png",
                    images=[base+f"img{i}.png" for i in range(32)])
        token = parse.parsed.put(dict(type="gallery", url=page["url"], page=page,
                                      label="图集", code="generic"))
        job = Job("link", "选图")
        job.options = dict(action="gallery", indices=[2, 30])
        pipeline.run_downloads(job, self.cfg, [token])
        self.assertEqual(job.ok, 1, job.items)
        self.assertEqual(sorted(p.name for p in Path(job.items[0]["path"]).iterdir()), ["03.png", "31.png"])
        self.assertFalse(store.saved_file("generic:album"))
        full = self.download(token)
        self.assertEqual(full["ok"], 1)
        self.assertEqual(len(list(Path(full['items'][0]['path']).iterdir())), 32)
        with self.assertRaises(downloader.DownloadFailed):
            app.media.selected_gallery(parse.parsed.get(token), [32])

    def test_douyin_subset_keeps_live_photo(self):
        aweme = dict(id="album2", title="散步", images=[
            {"url":base+"still.png"}, {"url":base+"live.png","video":base+"partial.mp4"}])
        token = parse.parsed.put(dict(type="douyin",url=base+"album2",code="douyin",aweme=aweme))
        job = Job("link", "动图")
        job.options = dict(action="gallery", indices=[1])
        pipeline.run_downloads(job, self.cfg, [token])
        self.assertEqual(job.ok, 1, job.items)
        self.assertFalse(store.saved_file("album2"))
        path = Path(job.items[0]["path"])
        self.assertTrue(path.with_name(path.stem+"_live.mp4").exists())

    def test_recover_only_unfinished(self):
        from core.jobs import JobManager
        first = JobManager()
        job = first.create("link","下载")
        job.add_item(title="已完成", source=base+"a.png",state="done")
        job.add_item(title="未完成", source=base+"restore.png",state="downloading",token="private-token")
        job.checkpoint()
        self.assertNotIn("private-token", str(store.pending_jobs()))
        second = JobManager()
        second.restore()
        recovered = second.get(job.id)
        self.assertEqual(recovered.state, "interrupted")
        self.assertEqual(recovered.total, 1)
        pipeline.run_retry(recovered,self.cfg,recovered.prepare_retry())
        self.assertEqual(recovered.ok, 1)
        self.assertFalse(any(row["id"] == job.id for row in store.pending_jobs()))

    def test_pause_resume_and_cancel(self):
        for cancel in (False,True):
            job = Job("link","暂停")
            job.cancel.pause(True)
            thread = threading.Thread(target=pipeline.run_downloads,
                args=(job,self.cfg,[self.parse("pausetest.png")["items"][0]["token"]]))
            thread.start()
            thread.join(.15)
            self.assertTrue(thread.is_alive())
            self.assertTrue(job.snapshot()["paused"])
            if cancel:
                job.cancel.set()
            else:
                job.cancel.pause(False)
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(job.items[0]["state"], "canceled" if cancel else "done")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
    def test_local_exports(self):
        import subprocess
        path = out/"source.mp4"
        subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i","testsrc2=size=320x180",
            "-f","lavfi","-i","sine","-t","3","-c:v","libx264","-c:a","aac",str(path)],check=True)
        store.mark("generic:test-film","视频","雨夜","",str(path),path.stat().st_size)
        info = dict(id="test-film", title="雨夜",kind="video")
        token = parse.parsed.put(dict(type="ytdlp",url=base+"test-film.mp4",info=info,
                                      label="视频",code="generic"))
        for options,ext,seconds in [({"action":"clip","start":.6,"end":1.9},".mp4",1.3),
                                    ({"action":"audio"},".m4a",3)]:
            job = Job("link","导出")
            job.options = options
            pipeline.run_downloads(job,self.cfg,[token])
            self.assertEqual(job.ok,1,job.items)
            result = Path(job.items[0]["path"])
            self.assertEqual(result.suffix,ext)
            duration = subprocess.check_output(["ffprobe","-v","error","-show_entries",
                "format=duration","-of","csv=p=0",str(result)])
            self.assertAlmostEqual(float(duration),seconds,delta=.09)
            self.assertEqual(app.media.original(parse.parsed.get(token)),path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要 FFmpeg")
    def test_exports_without_original(self):
        import subprocess
        source = out / "online.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90",
                        "-f", "lavfi", "-i", "sine", "-t", "2", "-c:v", "libx264", "-c:a", "aac",
                        str(source)], check=True)
        item = self.parse("online.mp4")["items"][0]
        self.assertTrue(item["playable"])
        for action in ({"action":"audio"}, {"action":"clip", "start":.2, "end":1.3}):
            job = Job("link","单独导出")
            job.options = action
            pipeline.run_downloads(job, self.cfg, [item["token"]])
            self.assertEqual(job.ok, 1, job.items)
            self.assertGreater(Path(job.items[0]["path"]).stat().st_size, 100)
        self.assertFalse(store.saved_file("generic:" + item["id"]))
        self.assertFalse(list(config.DATA_DIR.glob("export-*")))

    def test_inline_subtitles(self):
        data = "1\n00:00:00,000 --> 00:00:02,000\n春雨\n"
        tracks = app.ytdlp_engine.subtitle_tracks({"subtitles":{"zh-CN":[{"ext":"srt","data":data}],
                  "danmaku":[{"ext":"xml","url":"https://example.org/test.xml"}]}})
        self.assertEqual(list(tracks),["zh-CN"])
        token = parse.parsed.put({"info":{"tracks":tracks,"title":"雨天"}})
        self.assertEqual(app.subtitle(token,"zh-CN").body.decode(),data)
        if shutil.which("ffmpeg"):
            vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n春雨\n"
            self.assertIn("春雨",app.media.subtitle_srt(vtt.encode(),"vtt").decode())

    def test_split_preview_sources(self):
        video = dict(url="https://example.org/movie.mp4",acodec="none",vcodec="avc1",ext="mp4")
        sound = dict(url="https://example.org/track.m4a",acodec="aac",vcodec="none",ext="m4a")
        info = dict(formats=[video, sound], http_headers={"Referer":"https://example.org/","Cookie":"private"})
        streams = app.ytdlp_engine.progressive(info)
        card = parse._video_item("https://example.org/movie","generic","视频",
                                 {"id":"test","streams":streams},None)
        self.assertTrue(card["split"])
        self.assertNotIn("private", str(card))
        payload = parse.parsed.get(card["token"])
        self.assertEqual(app.media.video_streams(payload)[0][0],video["url"])
        self.assertEqual(app.media.video_streams(payload,True),[(sound["url"],{"Referer":"https://example.org/"})])
        info["formats"].append(dict(video,url="https://example.org/both.mp4",acodec="aac"))
        self.assertNotIn("sound",app.ytdlp_engine.progressive(info)[0])

    def test_restore_queued_selection(self):
        from core.jobs import JobManager
        queue = JobManager()
        job = queue.create("link","图片")
        job.options = {"action":"gallery","indices":[0,3]}
        page = dict(id="qgallery", title="学校",url=base+"album",ext=".png",images=[base+"still.png"]*4)
        token = parse.parsed.put(dict(type="gallery", url=page["url"], page=page,
                                      label="图片", code="generic"))
        pipeline.prepare_downloads(job, [token])
        queue.shutdown()
        later = JobManager()
        later.restore()
        self.assertEqual(later.get(job.id).options,job.options)
        later.dismiss(job.id)
        self.assertIsNone(later.get(job.id))
        self.assertNotIn(job.id, str(store.pending_jobs()))

    def test_batch_expansion(self):
        page = "https://www.youtube.com/@creator"
        playlist = "https://www.youtube.com/playlist?list=PLexample"
        child = "https://www.youtube.com/watch?v=abcdefghijk"
        normal = child+"&list=PLexample"
        self.assertIsNone(parse._list_url(normal,"youtube"))
        self.assertEqual(parse._list_url(page,"youtube"),page+"/videos")
        self.assertIsNone(parse._list_url("https://www.bilibili.com/video/BV1GJ411x7h7?p=2","bilibili"))
        def probe(url,cfg,expand=0):
            if expand:
                return {"entries":[{"url":child},{"url":child},{"url":"https://invalid.org/unexpected"},
                                   {"url":"https://www.youtube.com/watch?v=abcdefghijl"}]}
            return dict(id=url[-11:],title="视频",duration=60)
        with patch.object(app.ytdlp_engine,"probe",side_effect=probe):
            result = parse.parse_text(page+" "+playlist,self.cfg)
            self.assertTrue(result["expanded"])
            self.assertEqual(len(result["items"]),2)
            self.assertFalse(result["errors"])
        with patch.object(app.ytdlp_engine,"probe",return_value={"entries":[
                {"url":child+str(i)} for i in range(121)]}):
            links,_,_,expanded,truncated = parse._expand(app.sites.parse_links(playlist),self.cfg)
            self.assertTrue(expanded and truncated)
            self.assertEqual(len(links),120)

    def test_normal_download(self):
        result = self.download(self.parse('normal.png')['items'][0]['token'])
        self.assertEqual(result['ok'], 1)
        self.assertEqual(Path(result['items'][0]['path']).read_bytes(), BLUE)

    def test_identical_link_once(self):
        self.assertEqual(len(self.parse('identical.png', 'identical.png')['items']), 1)

    def test_shares_and_bilibili_ids(self):
        links = app.sites.parse_links(
            '分享【b23.tv/aB2】https://b23.tv/aB2。BV1GJ411x7h7 av12345\n'
            'https://www.bilibili.com/video/BV1GJ411x7h7 '
            'qishui.douyin.com/s/abcd/，v.douyin.com/xyz/ '
            'youtu.be/Ab_C-D?x=%2F%2B&y=2。\u200bxhslink.cn/o/qwer')
        self.assertEqual([x[1] for x in links],
                         ['bilibili']*3 + ['qishui', 'douyin', 'youtube', 'xhs'])
        self.assertEqual(links[2][0], 'https://www.bilibili.com/video/av12345')
        self.assertEqual(links[-2][0], 'https://youtu.be/Ab_C-D?x=%2F%2B&y=2')
        for text in ('abc@youtu.be/X', 'fakeb23.tv/X', 'xhslink.com.example.com/X',
                     'wordBV1GJ411x7h7', 'example.com/BV1GJ411x7h7'):
            self.assertFalse(app.sites.parse_links(text), text)

    def test_catalog_routes(self):
        for site in app.sources()['sites']:
            for domain in site['domains']:
                with self.subTest(domain=domain):
                    self.assertEqual(app.sites.parse_links(domain + '/foo')[0][1], site['code'])
        self.assertEqual(app.sites.detect('https://fake.tiktok.com.example.com/foo')[0], 'generic')

    def test_link_delimiters_and_filenames(self):
        links = app.sites.parse_links('https://cdn.example/我的旅行(1).mp4?key=x%2Fy,'
                                      'https://cdn.example/地球.gif。youtu.be/example;b23.tv/foo')
        self.assertEqual([item[0] for item in links], [
            'https://cdn.example/我的旅行(1).mp4?key=x%2Fy', 'https://cdn.example/地球.gif',
            'https://youtu.be/example', 'https://b23.tv/foo'])

    def test_music_files_are_not_video(self):
        result = self.parse('show/a.wav', 'sample/a.wav')
        self.assertFalse(result['errors'])
        items = result['items']
        self.assertEqual(len(set(it['id'] for it in items)), 2)
        self.assertTrue(all(it['kind']=='audio' and it['audio'] for it in items))
        job = self.download(*(it['token'] for it in items))
        self.assertEqual(job['ok'], 2, job['items'])
        paths = {Path(it['path']) for it in job['items']}
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(p.parent == config.audio_root(self.cfg) and p.suffix=='.wav' for p in paths))
        self.assertEqual(len(app.history(kind='audio', q='.wav')['items']), 2)

    def test_picture_suffix_follows_bytes(self):
        picture = self.parse('actually-png.gif')['items'][0]
        saved = self.download(picture['token'])['items'][0]
        self.assertEqual(Path(saved['path']).suffix, '.png')
        self.assertEqual(imagefetch.ext_for('https://pbs.twimg.com/media/abc?format=webp'), '.webp')
        self.assertEqual(imagefetch.display_name('https://example.com/a%28b%29.gif?key=%2F'), 'a(b).gif')

    def test_cover_separate_from_work(self):
        body = app.CoverBody(title='测试封面', url='https://example.com/img')
        with patch.object(app, 'thumb', return_value=app.Response(BLUE)):
            first = app.save_cover(body)
            again = app.save_cover(body)
        self.assertEqual(first, again)
        self.assertEqual(Path(first['path']).read_bytes(), BLUE)
        self.assertTrue(first['path'].endswith('_封面.png'))
        self.assertEqual(len(app.history(kind='image', q='测试封面')['items']), 1)
        with patch.object(app, 'thumb', return_value=app.Response(b'<html>error</html>')):
            with self.assertRaises(app.HTTPException):
                app.save_cover(body)

    def test_parallel_same_prefix(self):
        items = self.parse('matchA.png', 'matchB.png')['items']
        job = self.download(*(item['token'] for item in items))
        self.assertEqual(job['ok'], 2)
        paths = {Path(item['path']) for item in job['items']}
        self.assertEqual(len(paths), 2, '两个不同作品必须有两个独立的文件')
        self.assertEqual({path.read_bytes() for path in paths}, {BLUE, RED})

    def test_removed_file(self):
        token = self.parse('removed.png')['items'][0]['token']
        saved = Path(self.download(token)['items'][0]['path'])
        store.counts()
        saved.rename(saved.with_name('moved.png'))
        job = self.download(self.parse('removed.png')['items'][0]['token'])
        self.assertEqual(job['ok'], 1, '路径已失效，不能继续跳过下载')

    def test_expired_token(self):
        item = self.parse('fresh.png')['items'][0]
        job = self.download(item['token'], 'expired-token')
        self.assertEqual(job['total'], 2, '过期项也要有明确结果')
        self.assertEqual(job['failed'], 1)

    def test_gallery_preview(self):
        result = self.parse('gallery.html')
        self.assertTrue(result['items'], result['errors'])
        self.assertIn(result['items'][0]['kind'], ('image', 'images'))

    def xhs(self, note, dest=None):
        note_id = '1234567890abcdef12345678'
        state = {'note': {'noteDetailMap': {note_id: {'note': note}}}}
        r = requests.Response()
        r.status_code = 200
        r.url = 'https://www.xiaohongshu.com' + (dest or '/discovery/item/' + note_id)
        r.headers['Content-Type'] = 'text/html'
        r.encoding = 'utf-8'
        r._content = ('<meta property="og:image" content="/site.png">'
                      '<script>window.__INITIAL_STATE__=' + json.dumps(state) + '</script>').encode()
        r._content_consumed = True
        with patch.object(remote, 'get', return_value=r):
            return parse.parse_text('https://xhslink.cn/o/mockShare', self.cfg)

    def test_xhs_rejects_non_note_pages(self):
        for path in ('/404', '/login', '/explore', '/explore/aaaaaaaaaaaaaaaaaaaaaaaa'):
            with self.subTest(path=path):
                result = self.xhs({'imageList': [{'urlDefault': 'https://i.xhscdn.com/a.jpg'}]}, path)
                self.assertFalse(result['items'])
                self.assertEqual(len(result['errors']), 1)

    def test_xhs_gallery_only_uses_note_images(self):
        images = [{'urlDefault': f'http://i.xhscdn.com/{i}.jpg',
                   'urlPre': f'http://i.xhscdn.com/{i}-small.jpg'} for i in range(3)]
        result = self.xhs({'type': 'normal', 'imageList': images, 'user': {'nickname': '作者'}})
        item = result['items'][0]
        self.assertEqual((item['platform'], item['author'], item['count']), ('小红书', '作者', 3))
        self.assertEqual(item['cover'], 'https://i.xhscdn.com/0-small.jpg')
        payload = parse.parsed.get(item['token'])
        self.assertEqual(payload['page']['images'][0], 'https://i.xhscdn.com/0.jpg')
        self.assertEqual(pipeline._payload_summary(payload)['id'], item['id'])

    def test_xhs_video_without_stream_is_not_a_gallery(self):
        result = self.xhs({'type': 'video', 'imageList': [{'urlDefault': 'https://i.xhscdn.com/a.jpg'}]})
        self.assertFalse(result['items'])
        self.assertIn('视频流', result['errors'][0]['message'])

    def test_xhs_video_uses_prepared_formats(self):
        stream = {'h264': [{'masterUrl': 'http://v.xhscdn.com/demo.mp4', 'duration': 27008}]}
        result = self.xhs({'type': 'video', 'title': '演示', 'video': {'media': {'stream': stream}}})
        item = result['items'][0]
        self.assertEqual((item['kind'], item['duration']), ('video', 27))
        self.assertNotIn('formats', item)
        # 用本机夹具检查保存路径，测试期间不连接外部站点。
        prepared = parse.parsed.get(item['token'])['prepared']
        self.assertEqual(prepared['formats'][0]['url'], 'https://v.xhscdn.com/demo.mp4')
        prepared['formats'][0]['url'] = base + 'partial.mp4'
        job = self.download(item['token'])
        self.assertEqual(job['ok'], 1, job['items'])
        self.assertEqual(Path(job['items'][0]['path']).read_bytes(), b'0123456789')

    def test_thumbnail_retries_interrupted_stream(self):
        def response():
            r = requests.Response()
            r.status_code = 200
            r.headers['Content-Type'] = 'image/png'
            r._content = BLUE
            r._content_consumed = True
            return r
        interrupted = response()
        def fail(_size):
            raise requests.exceptions.ChunkedEncodingError('interrupted')
        interrupted.iter_content = fail
        with patch.object(remote, 'get', side_effect=[interrupted, response()]) as get, \
             patch.object(app, '_preview_url', return_value='https://i.xhscdn.com/test.png'):
            self.assertEqual(app.thumb('https://i.xhscdn.com/test.png').body, BLUE)
            self.assertEqual(get.call_count, 2)

    def test_audio_precedes_metadata(self):
        from core import qishui
        browser = Mock()
        page = browser.context.return_value.new_page.return_value
        src = 'https://example.org/music.m4a'
        metadata = {'id': '123', 'title': '单曲', 'author': '歌手', 'cover': 'cover.jpg', 'duration': 159}
        page.evaluate.side_effect = [{'audio_url': src}, None, metadata]
        track = qishui._scrape(browser, 'https://music.douyin.com/?track_id=123')
        self.assertEqual(track['audio_url'], src)
        self.assertEqual({k: track[k] for k in metadata}, metadata)
        page.close.assert_called_once()

    def test_remote_address_policy(self):
        for url in ("file:///ignored", "http://localhost", "http://127.0.0.1",
                    "http://[::1]", "https://[::ffff:10.0.0.1]", "https://192.168.0.1",
                    "http://169.254.169.254", "https://name@example.org"):
            with self.subTest(url=url), self.assertRaises(remote.Blocked):
                resolve_public(url)
        rows = [(0, 0, 0, "", (ip, 443)) for ip in ("93.184.216.34", "10.0.0.1")]
        with patch.object(remote.socket, "getaddrinfo", return_value=rows):
            with self.assertRaises(remote.Blocked):
                resolve_public("https://mock.example")

    def test_redirect_policy(self):
        redirect = requests.Response()
        redirect.status_code = 302
        redirect.headers["Location"] = "http://127.0.0.1/private"
        redirect._content_consumed = True
        with patch.object(remote._PinnedAdapter, "send", autospec=True,
                          side_effect=[redirect, remote.Blocked("blocked")]) as send:
            with self.assertRaises(remote.Blocked):
                remote.get("https://www.douyin.com/", headers={"Cookie":"fixture"}, timeout=1)
            self.assertNotIn("Cookie", send.call_args.args[1].headers)
        with self.assertRaises(remote.Blocked):
            remote.get("http://127.0.0.1/private", headers={}, timeout=1)

    def test_media_refs_are_scoped(self):
        token = parse.parsed.put({"type":"image"})
        item = app._preview_item(dict(token=token, cover=base+"one", audio=base+"two"))
        self.assertEqual(app._preview_url(item["cover"]), base+"one")
        with self.assertRaises(app.HTTPException):
            app._preview_url(item["audio"])
        with self.assertRaises(app.HTTPException):
            app._preview_url(base+"one")
        parse.parsed.drop(token)
        with self.assertRaises(app.HTTPException):
            app._preview_url(item["cover"])

    def test_restricted_open(self):
        with patch.object(app.subprocess, "Popen") as proc:
            with self.assertRaises(app.HTTPException) as ctx:
                app.open_folder({"path": str(tmp / "data")})
            self.assertEqual(ctx.exception.status_code, 403)
            proc.assert_not_called()
            app.open_folder({"path": str(out)})
            proc.assert_called_once()

    def test_audio_rejects_html(self):
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/html"
        response._content_consumed = True
        with patch.object(app, "_preview_url", return_value=base), patch.object(remote, "get", return_value=response):
            with self.assertRaises(app.HTTPException) as ctx:
                app.audio_proxy("test", Mock(headers={}))
            self.assertEqual(ctx.exception.status_code, 502)

    def test_local_access(self):
        import uvicorn
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
        srv = uvicorn.Server(uvicorn.Config(app.app, lifespan="off", log_level="error",
                                           access_log=False, proxy_headers=False, loop="asyncio"))
        thread = threading.Thread(target=srv.run, kwargs={"sockets":[sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if srv.started:
                    break
                time.sleep(.04)
            self.assertTrue(srv.started)
            with requests.Session() as client:
                client.trust_env = False
                def call(path, method="GET", **kwargs):
                    return client.request(method, origin + path, timeout=4, **kwargs)
                home = call("/")
                self.assertEqual(home.status_code, 200)
                self.assertIn("frame-ancestors 'none'", home.headers["Content-Security-Policy"])
                self.assertNotIn(app.security.ACCESS_KEY, home.text)
                self.assertEqual(call("/api/status").status_code, 401)
                self.assertEqual(call("/api/health").status_code, 200)
                client.headers.update({"X-VideoParser-Key":app.security.ACCESS_KEY})
                for header in ({"Origin":"https://example.org"}, {"Host":"example.org"},
                               {"Sec-Fetch-Site":"cross-site"}, {"X-Forwarded-For":"127.0.0.1"}):
                    self.assertEqual(call("/api/config", headers=header).status_code, 403)
                self.assertEqual(call("/api/config").status_code, 200)
                self.assertEqual(call("/openapi.json").status_code, 404)
                self.assertEqual(call("/api/thumb?u=test").status_code, 401)
                self.assertEqual(call("/api/session", "POST", json={}).status_code, 204)
                self.assertEqual(call("/api/thumb?u=test").status_code, 410)
                self.assertEqual(call("/api/config", "POST", data="{}").status_code, 415)
                with patch.object(app.security, "MAX_BODY", 80):
                    for body in (b"x"*81, iter([b"x"*40, b"y"*41])):
                        self.assertEqual(call("/api/config", "POST", data=body,
                            headers={"Content-Type":"application/json"}).status_code, 413)
                r = call("/api/parse/stream", "POST", json={"text":base+"thumb.png"})
                self.assertEqual(r.status_code, 200)
                item = json.loads(r.text.splitlines()[-1])["item"]
                self.assertEqual(call("/api/thumb?u="+item["cover"]).content, BLUE)
                for _ in range(29):
                    self.assertEqual(call("/api/parse", "POST", json={}).status_code, 400)
                self.assertEqual(call("/api/parse/stream", "POST", json={}).status_code, 429)
                client.headers.clear()
                self.assertEqual(call("/api/config").status_code, 401)
        finally:
            srv.should_exit = True
            thread.join(5)
            sock.close()

    def test_preserve_template(self):
        before = config.DEFAULTS['filename_template']
        app.set_config(app.ConfigBody(filename_template=before))
        self.assertEqual(config.load()['filename_template'], before)

    def test_resume_size_mismatch(self):
        dst = out / 'partial.mp4'
        url = base + 'partial.mp4'
        fingerprint = hashlib.sha256(url.encode()).hexdigest()[:14]
        part = dst.with_name(f'.{dst.name}.{fingerprint}.part')
        part.write_bytes(b'This is a stale file.')
        downloader.download_file(url, dst, {})
        self.assertEqual(server.range_seen, 'bytes=21-')
        self.assertFalse(part.exists())
        self.assertEqual(dst.read_bytes(), b'0123456789', '不能把长度不符的残片当作成功')

    def test_json_is_not_image(self):
        dst = out / 'bad.png'
        dst.write_bytes(b'{"error":"temporary error"}')
        self.assertFalse(imagefetch.looks_like_media(dst))

    def test_json_is_not_video(self):
        dst = out / 'bad.mp4'
        with self.assertRaises(downloader.DownloadFailed):
            downloader.download_file(base + 'bad.mp4', dst, {})
        self.assertFalse(dst.exists())

    def test_retry_preserves_success(self):
        job = Job('link', '仅重试失败项')
        token = self.parse('good.png')['items'][0]['token']
        pipeline.run_downloads(job, self.cfg, [token, 'old1', 'old2'],
                               {'old1': base + 'fix1.png', 'old2': base + 'fix2.png'})
        job.touch(state='done')
        self.assertEqual((job.ok, job.failed, job.total), (1, 2, 3))
        original = dict(job.items[0])
        with self.assertRaises(ValueError):
            job.prepare_retry(0)
        one = job.prepare_retry(1)
        with self.assertRaises(ValueError):
            job.prepare_retry(1)
        pipeline.run_retry(job, self.cfg, one)
        self.assertEqual((job.ok, job.failed, job.done), (2, 1, 3))
        job.touch(state='done')
        pipeline.run_retry(job, self.cfg, job.prepare_retry())
        self.assertEqual((job.ok, job.failed, job.done), (3, 0, 3))
        self.assertEqual(job.items[0], original)
        self.assertNotIn('source', job.snapshot()['items'][1])

    def test_cancel_then_continue(self):
        job = Job('link', '中断后恢复')
        job.cancel.set()
        pipeline.run_downloads(job, self.cfg, [self.parse('continue.png')['items'][0]['token']])
        job.finish_cancel()
        self.assertEqual(job.items[0]['state'], 'canceled')
        pipeline.run_retry(job, self.cfg, job.prepare_retry())
        self.assertEqual((job.ok, job.done, job.total), (1, 1, 1))

    def test_library_filters_and_missing_files(self):
        tokens = [item['token'] for item in self.parse('search1.png','search2.png')['items']]
        self.download(*tokens)
        first = app.history(limit=1, q='SEARCH', kind='image')
        self.assertTrue(first['has_more'])
        last = app.history(limit=1, offset=1, q='search', kind='image')
        self.assertFalse(last['has_more'])
        self.assertNotEqual(first['items'][0]['path'], last['items'][0]['path'])
        self.assertEqual(app.history(q='search', kind='video')['items'], [])
        Path(last['items'][0]['path']).unlink()
        self.assertEqual(len(app.history(q='search')['items']), 1)
        self.assertEqual(app.history_thumb(last['items'][0]['aweme_id']).status_code, 204)

    @unittest.skipUnless(shutil.which('ffmpeg'), '需要 ffmpeg')
    def test_local_thumbnail(self):
        self.download(self.parse('thumbnail.png')['items'][0]['token'])
        item = app.history(q='thumbnail')['items'][0]
        preview = app.history_thumb(item['aweme_id'])
        self.assertEqual(preview.media_type, 'image/jpeg')
        self.assertTrue(preview.body.startswith(b'\xff\xd8'))
        self.assertEqual(app.history_thumb(item['path']).status_code, 204)

    def test_cookie_never_echoed(self):
        cfg = app.public_config({'cookie': 'test-value'})
        self.assertTrue(cfg['cookie_set'])
        self.assertNotIn('cookie', cfg)

    def test_launcher_checks_own_instance(self):
        port = server.server_port
        app.launcher.PORT_FILE.write_text(str(port))
        server.health = dict(app.health(), instance='elsewhere')
        self.assertIsNone(app.launcher.ready_port(port))
        server.health = dict(app.health(), ready=False)
        self.assertIsNone(app.launcher.ready_port(port))
        server.health = app.health()
        self.assertEqual(app.launcher.ready_port(port), port)
        with app.launcher.bind_server(port) as sock:
            self.assertNotEqual(sock.getsockname()[1], port)


if __name__ == '__main__':
    source = Path(__file__).resolve().parents[1]
    if not (source / 'core/pipeline.py').is_file():
        raise SystemExit('请在 VideoParser 根目录运行')
    with tempfile.TemporaryDirectory(prefix='videoparser-check-') as work:
        tmp = Path(work).resolve()
        out = tmp / 'output'
        out.mkdir()
        for folder in ['web', 'core', 'data']:
            (tmp / folder).mkdir()
        for path in [source / 'app.py', *(source / 'core').glob('*.py'), *(source / 'web').glob('*')]:
            if path.is_file():
                shutil.copyfile(path, tmp / path.relative_to(source))
        os.environ['NO_PROXY'] = os.environ['no_proxy'] = '127.0.0.1,localhost'
        os.environ['HOME'] = str(tmp)
        os.chdir(tmp)
        sys.path.insert(0, str(tmp))
        import app
        from core import config, downloader, imagefetch, parse, pipeline, store, remote
        from core.jobs import Job
        assert config.DATA_DIR == tmp / 'data'
        config.CONFIG_PATH.write_text(json.dumps(dict(config_version=config.CONFIG_VERSION,
            download_dir=str(out), use_browser_cookies=False)), encoding='utf-8')
        with ThreadingHTTPServer(('127.0.0.1', 0), LocalSource) as server:
            base = f'http://127.0.0.1:{server.server_port}/'
            # 只在测试进程内允许这个随机端口的临时数据源。
            resolve_public = remote.resolve
            def fixture_address(url):
                return "127.0.0.1" if url.startswith(base) else resolve_public(url)
            remote.resolve = fixture_address
            server.barrier = threading.Barrier(2)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                result = unittest.main(verbosity=2, exit=False).result
            finally:
                server.shutdown()
                if store._conn is not None:
                    store._conn.close()
                os.chdir(source)
        sys.exit(0 if result.wasSuccessful() else 1)
