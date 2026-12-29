"""Offline acceptance and isolation tests. Only writes a per-run temporary DB."""
import os
import json
import threading
import socket
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
import uvicorn

os.environ.update(ORIGIN="https://vp.example.org", TURNSTILE_SITE="test-site-never-used",
                  TURNSTILE_SECRET="test-secret-never-used", EDGE_TOKEN="test-edge-never-used"*3,
                  LOCAL_PREVIEW="0", REGISTRATION="open", MEDIA_HOSTS="", MAX_MIB="512", DAILY_LIMIT="3")
import accounts
import gateway
import rules
import server
import worker

SAMPLE = "https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4"
PASS = "not-a-real-account-password"


class PublicTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        accounts.ROOT = Path(t.name)
        accounts.init()

    def test_client_links(self):
        import local_client as c
        for bad in ("https://youtu.be.evil.org/ayf1sYiNLhQ",
                    "https://u@www.youtube.com/watch?v=ayf1sYiNLhQ",
                    "https://youtube.com/playlist?list=private", "https://127.0.0.1/x"):
            with self.assertRaises(c.Stop):
                c.source(bad)
        self.assertEqual(c.source("分享 http://youtu.be/ayf1sYiNLhQ?t=2。")[1],
                         "https://www.youtube.com/watch?v=ayf1sYiNLhQ")
        with patch.object(c,"page",return_value=("",'{"data":{"rights":{"download":0}}}')):
            with self.assertRaises(c.Stop):
                c.source("BV1tp4y1v7yV")

    def test_local_xhs_backup(self):
        import local_client as c
        ident="a"*24
        url="https://www.xiaohongshu.com/explore/"+ident
        row={"masterUrl":"http://bad.xhscdn.com/main.mp4",
             "backupUrls":["https://invalid.test/file.mp4","https://ok.xhscdn.com/backup.mp4"]}
        note={"noteId":ident,"video":{"media":{"stream":{"h264":[row]}}}}
        def html():
            data={"note":{"noteDetailMap":{ident:{"note":note}}}}
            return "<script>window.__INITIAL_STATE__="+json.dumps(data)+";</script>"
        path=accounts.ROOT/"video.mp4"
        def fetch(src,dest):
            self.assertFalse(dest.exists())
            dest.write_bytes(b"fixture")
            if "bad." in src:
                raise c.Stop("denied")
        with patch.object(c,"save_note_file",side_effect=fetch) as saves, patch.object(c,"verify"):
            self.assertEqual(c.xhs_video(url,path,html()),ident)
            self.assertEqual([call.args[0] for call in saves.call_args_list],
                             ["https://bad.xhscdn.com/main.mp4","https://ok.xhscdn.com/backup.mp4"])
        note["allowDownload"]=False
        with self.assertRaises(c.Stop):
            c.note_data(url,html())
        note["allowDownload"]=True
        note["noteId"]="b"*24
        with self.assertRaises(c.Stop):
            c.note_data(url,html())

    def test_client_rejects_partial(self):
        import local_client as c
        def write(kind,url,path,duration):
            path.write_bytes(b"incomplete")
            return "fixture"
        with patch.object(c.shutil,"which",return_value="ok"), patch.object(c,"download_video",side_effect=write), patch.object(c,"verify",return_value=False):
            with self.assertRaises(c.Stop):
                c.save("https://youtu.be/ayf1sYiNLhQ",accounts.ROOT/"out")
        self.assertEqual(list((accounts.ROOT/"out").iterdir()),[])

    def test_xhs_blocked(self):
        url="https://www.xiaohongshu.com/404?error_code=300031"
        with patch.object(worker,"gateway",return_value=self.reply(b"",url)):
            with self.assertRaisesRegex(worker.Unavailable,"xhs_blocked"):
                worker.resolve("https://xhslink.com/o/example")

    def test_compressed_metadata(self):
        import gzip
        from unittest.mock import Mock
        r=Mock(headers={"Content-Encoding":"gzip"})
        r.stream.return_value=[gzip.compress(b"abc")]
        self.assertEqual(gateway.read_metadata(r,time.monotonic()+1),b"abc")
        for bad in (gzip.compress(b"abc")[:-2],gzip.compress(b"x"*4097)):
            r.stream.return_value=[bad]
            with patch.object(gateway,"MAX_PAGE",4096), self.assertRaises(ValueError):
                gateway.read_metadata(r,time.monotonic()+1)

    @staticmethod
    def reply(data, final="", status=200):
        r=requests.Response()
        r.status_code=status
        r.headers["X-Final-URL"]=final
        r._content=data if isinstance(data,bytes) else json.dumps(data).encode()
        return r

    def test_bili_single_part_only(self):
        url="https://www.bilibili.com/video/BV1tp4y1v7yV/?p=2"
        view=self.reply({"code":0,"data":{"rights":{"download":1},"title":"Film",
                          "pages":[{"cid":1},{"cid":2}]}})
        play=self.reply({"code":0,"data":{"format":"mp4","durl":[{"url":SAMPLE}]}})
        with patch.object(worker,"gateway",side_effect=[view,play]) as g:
            self.assertEqual(worker.bilibili(url),("Film · 2",[SAMPLE]))
            self.assertIn("&cid=2&",g.call_args.args[0])
        with patch.object(worker,"gateway",side_effect=[view,self.reply({"code":0,"data":{"dash":{}}})]):
            with self.assertRaisesRegex(worker.Unavailable,"split"):
                worker.bilibili(url)
        with patch.object(worker,"gateway",return_value=self.reply({"code":0,"data":{"rights":{"download":0}}})):
            with self.assertRaisesRegex(worker.Unavailable,"permission"):
                worker.bilibili(url)

    def test_bili_rejects_restricted_renditions(self):
        view=self.reply({"code":0,"data":{"rights":{"download":1},"cid":1,"title":"Film"}})
        for flag in ("is_preview","has_drm","drm"):
            data={flag:True,"format":"mp4","durl":[{"url":SAMPLE}]}
            with patch.object(worker,"gateway",side_effect=[view,self.reply({"code":0,"data":data})]):
                with self.assertRaisesRegex(worker.Unavailable,"permission"):
                    worker.bilibili("https://www.bilibili.com/video/BV1tp4y1v7yV/")

    def test_xhs_matches_requested_note(self):
        note_id="a"*24
        url="https://www.xiaohongshu.com/explore/"+note_id
        link="https://cdn.xhscdn.com/file.mp4"
        note={"noteId":note_id,"title":"sample","video":{"media":{"stream":{
            "h264":[{"masterUrl":link}]}}}}
        notes={note_id:{"note":note}}
        for expected in (True,False):
            body="<script>window.__INITIAL_STATE__="+json.dumps({"note":{"noteDetailMap":notes}})+";</script>"
            with patch.object(worker,"gateway",return_value=self.reply(body.encode(),url)):
                if expected:
                    self.assertEqual(worker.xhs(url),("sample",[link]))
                else:
                    with self.assertRaisesRegex(worker.Unavailable,"xhs"):
                        worker.xhs(url)
            note["noteId"]="b"*24

    def test_xhs_unavailable(self):
        with patch.object(worker,"gateway",return_value=self.reply(b"","https://www.xiaohongshu.com/404")):
            with self.assertRaisesRegex(worker.Unavailable,"xhs"):
                worker.resolve("https://xhslink.com/o/example")

    def test_douyin_verifies_alternatives(self):
        a="https://cdn.douyinvod.com/first"
        b="https://cdn.douyinvod.com/next"
        result=self.reply({"links":[a,b],"title":"sample"})
        denied=self.reply({"detail":"media_denied"},status=422)
        ok=self.reply({"url":b,"mime":"video/mp4","size":512})
        with patch.object(worker.requests,"post",return_value=result) as post, patch.object(
                worker,"gateway",side_effect=[denied,ok]):
            item=worker.resolve("https://www.douyin.com/video/7581466939457883450")
            self.assertEqual(item["url"],b)
            self.assertEqual(post.call_args.kwargs["json"],{"id":"7581466939457883450"})

    def test_auth_is_not_retried_as_generic_metadata(self):
        with patch.object(worker,"extract",side_effect=ValueError("Sign in to confirm")), patch.object(
                worker,"gateway") as request:
            with self.assertRaisesRegex(worker.Unavailable,"login"):
                worker.resolve("https://www.youtube.com/watch?v=example")
            request.assert_not_called()

    def test_allowlist(self):
        for bad in ("http://b23.tv/1","https://b23.tv:8443/x","https://127.0.0.1",
                    "file:///ignored","https://b23.tv.invalid/","https://user@b23.tv/"):
            with self.assertRaises(ValueError):
                rules.target(bad)
        self.assertEqual(rules.target(SAMPLE),"interactive-examples.mdn.mozilla.net")
        with self.assertRaises(ValueError):
            rules.target(SAMPLE, page=True)

    def test_address_filter(self):
        for value in ("127.0.0.1","10.0.0.2","169.254.169.254","::1","::ffff:10.0.0.2"):
            rows = [(0,0,0,"",(ip,443)) for ip in ("1.1.1.1",value)]
            with patch("socket.getaddrinfo",return_value=rows), self.assertRaises(ValueError):
                gateway.address("fixture.example")

    def test_direct_head_only(self):
        with patch.object(worker,"gateway") as g:
            g.return_value.json.return_value={"url":SAMPLE,"mime":"video/mp4","size":128}
            self.assertEqual(worker.resolve(SAMPLE)["ext"],"mp4")
            g.assert_called_once_with(SAMPLE)

    def test_redirect_and_limits(self):
        with patch.object(gateway,"address",return_value="1.1.1.1"), patch.object(gateway.urllib3,"HTTPSConnectionPool") as p:
            req = p.return_value.__enter__.return_value.urlopen
            r = req.return_value
            r.status=302
            r.headers={"Location":"https://127.0.0.1"}
            with self.assertRaises(ValueError):
                gateway.fetch({"method":"HEAD","url":SAMPLE})
            self.assertEqual(req.call_count,1)
            r.status=200
            for mime,n in (("text/html",1),("video/mp4",rules.MAX_SIZE+1),("image/png",0)):
                r.headers={"Content-Type":mime,"Content-Length":str(n)}
                with self.assertRaises(ValueError):
                    gateway.fetch({"method":"HEAD","url":SAMPLE})
            r.stream.assert_not_called()

    def test_public_page_metadata(self):
        # 不访问真实账号。验证公开页面和候选文件使用不同的请求方法。
        page = "https://vimeo.com/123456"
        html = requests.Response()
        html.status_code = 200
        html.headers["X-Final-URL"] = page
        html._content = ('<meta property="og:title" content="Example">'
                         '<meta property="og:video" content="'+SAMPLE+'">').encode()
        headers = requests.Response()
        headers.status_code = 200
        headers._content = json.dumps(dict(url=SAMPLE,mime="video/mp4",size=132)).encode()
        with patch.object(worker,"extract",return_value=None), patch.object(worker,"gateway",
                side_effect=[html,headers]) as calls:
            result = worker.resolve(page)
            self.assertEqual(result["title"],"Example")
            self.assertEqual(result["url"], SAMPLE)
            self.assertEqual([call.args for call in calls.call_args_list],[(page,"GET"),(SAMPLE,)])

    def test_rate_limits(self):
        for _ in range(2):
            accounts.take("fixture",2,60)
        with self.assertRaises(server.HTTPException) as e:
            accounts.take("fixture",2,60)
        self.assertEqual(e.exception.status_code,429)
        accounts.take("other-user",2,60)
        with patch.object(server.time, "monotonic", return_value=100):
            for _ in range(40):
                server.burst("test")
            with self.assertRaises(server.HTTPException):
                server.burst("test")

    def test_split_streams_and_drm(self):
        self.assertFalse(worker.candidates({"formats":[{"url":SAMPLE,"acodec":"none"},
                                                     {"url":SAMPLE,"vcodec":"none"}]}))
        for extra in ({"is_live":True},{"has_drm":True},{"availability":"private"},
                      {"fragments":["x"]},{"http_headers":{"Cookie":"sample"}}):
            self.assertFalse(worker.candidates({"url":SAMPLE,**extra}))
        self.assertEqual(worker.candidates({"formats":[{"url":SAMPLE,"acodec":"aac"}]}),[SAMPLE])

    def test_atomic_quota(self):
        uid=accounts.credentials("tester",PASS,True)
        def hit(i):
            try:
                return accounts.charge(uid)
            except server.HTTPException:
                return 0
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sorted(v for v in pool.map(hit,range(10)) if v), [1,2,3])
        self.assertEqual(accounts.dashboard(0)["events"]["quota"],7)

    def test_turnstile_policy(self):
        req=SimpleNamespace(state=SimpleNamespace(ip="127.0.0.1"))
        with patch.object(server.requests,"post") as post:
            for i,data in enumerate(({"success":False},{"success":True,"action":"login","hostname":"other"},
                                     {"success":True,"action":"register","hostname":server.DOMAIN})):
                post.return_value.json.return_value=data
                with self.assertRaises(server.HTTPException):
                    server.challenge(req,str(i),"login")
            post.return_value.json.return_value={"success":True,"action":"login","hostname":server.DOMAIN}
            server.challenge(req,"once","login")
            with self.assertRaises(server.HTTPException):
                server.challenge(req,"once","login")
            self.assertEqual(post.call_count,4)

    def test_accounts(self):
        a=accounts.credentials("alice",PASS,True)
        b=accounts.credentials("benny",PASS,True)
        self.assertEqual(accounts.credentials("alice",PASS),a)
        with self.assertRaises(server.HTTPException):
            accounts.credentials("alice",PASS+"!")
        session=accounts.issue(a)
        other=accounts.issue(b)
        accounts.charge(a)
        self.assertEqual(accounts.user(session)["used"],1)
        self.assertEqual(accounts.user(other)["used"],0)
        accounts.block(a,True)
        self.assertIsNone(accounts.user(session))
        self.assertIsNotNone(accounts.user(other))
        accounts.block(a,False)
        self.assertIsNone(accounts.user(session))
        with accounts.db() as c:
            self.assertNotEqual(c.execute("SELECT password FROM users WHERE id=?",(a,)).fetchone()[0],PASS.encode())

    def test_production_routes(self):
        sock=socket.socket()
        sock.bind(("127.0.0.1",0))
        srv=uvicorn.Server(uvicorn.Config(server.app,proxy_headers=False,access_log=False,log_level="error"))
        t=threading.Thread(target=srv.run,kwargs={"sockets":[sock]},daemon=True)
        t.start()
        self.addCleanup(lambda: t.join(5))
        self.addCleanup(setattr,srv,"should_exit",True)
        for _ in range(150):
            if srv.started:break
            time.sleep(.05)
        self.assertTrue(srv.started)
        client=requests.Session()
        self.addCleanup(client.close)
        client.trust_env=False
        def api(path,body=None,headers=None):
            return client.request("POST" if body is not None else "GET",
                                f"http://127.0.0.1:{sock.getsockname()[1]}/api/"+path,json=body,headers=headers,timeout=6)
        client.headers.update({"Host":server.DOMAIN,"Origin":server.ORIGIN,"X-Client-IP":"127.0.0.1"})
        self.assertEqual(api("me").status_code,403)
        client.headers["X-Edge-Key"]=server.EDGE
        self.assertEqual(api("me").status_code,200)
        self.assertEqual(api("admin").status_code,401)
        self.assertEqual(api("config").status_code,404)
        self.assertEqual(api("resolve",{"url":SAMPLE}).status_code,401)
        self.assertEqual(api("logout",{},{"Origin":"https://other.example.org"}).status_code,403)
        self.assertEqual(api("logout",{"x":"x"*18000}).status_code,413)
        body=dict(name="marble",password=PASS)
        self.assertEqual(api("auth/register",body).status_code,403)
        with patch.object(server,"challenge"):
            r=api("auth/register",body)
        self.assertEqual(r.status_code,200)
        for flag in ("Secure","HttpOnly","SameSite=strict","__Host-vp="):
            self.assertIn(flag,r.headers["Set-Cookie"])
        client.headers["Cookie"]=r.headers["Set-Cookie"].split(";")[0]
        self.assertEqual(api("admin").status_code,403)
        self.assertEqual(api("admin/ban",{"uid":1,"banned":True}).status_code,403)
        self.assertEqual(api("logout",{}).status_code,200)
        self.assertIsNone(api("me").json()["user"])
        owner=accounts.credentials("owner",PASS,True,True)
        client.headers["Cookie"]=server.COOKIE+"="+accounts.issue(owner)
        self.assertEqual(api("admin").status_code,200)
        self.assertEqual(api("admin/ban",{"uid":1,"banned":True}).status_code,200)
        self.assertEqual(api("admin/ban",{"uid":owner,"banned":True}).status_code,404)


if __name__=="__main__":
    unittest.main(verbosity=2)
