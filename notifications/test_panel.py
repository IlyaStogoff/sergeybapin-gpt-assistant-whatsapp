import base64, io, json, os, tempfile, unittest, time
from unittest.mock import patch
from pathlib import Path
from panel import Store, PanelError, make_app, worker

class PanelTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Store(Path(self.tmp.name)/"db.sqlite")
        self.s.import_csv("phone,name,language\n70000000001,Test RU,ru\n70000000002,Test KZ,kk\n")
    def tearDown(self): self.tmp.cleanup()
    def test_selection_language_dedup_and_stop(self):
        self.s.start(["70000000001","70000000002","70000000001"],"рус","қаз","demo")
        items=self.s.state()["jobs"]
        self.assertEqual([i["message"] for i in items],["рус","қаз"])
        self.assertTrue(worker(self.s))
        self.assertFalse(worker(self.s))
        self.s.stop()
        self.assertEqual([i["status"] for i in self.s.state()["jobs"]],["simulated","cancelled"])
        self.assertIsNone(self.s.claim(10**12))
    def test_start_validation(self):
        with self.assertRaises(PanelError): self.s.start(["70000000002"],"ru","","demo")
        with self.assertRaises(PanelError): self.s.start(["70000000009"],"ru","kk","demo")
        self.s.start(["70000000002"],"","kk","demo")
        with self.assertRaises(PanelError): self.s.start(["70000000002"],"","kk","demo")
    def test_consent_persistence(self):
        self.s.update("70000000001","kk",True)
        self.s.import_csv("phone,name,language\n70000000001,Renamed,ru\n")
        self.assertEqual(next(x for x in self.s.state()["contacts"] if x["phone"]=="70000000001")["consent"],1)
    def test_http_auth_and_csrf(self):
        os.environ["NOTIFY_ADMIN_PASSWORD"]="local-test-password"
        app=make_app(self.s)
        def call(path,method="GET",auth=True,csrf=True,body=None):
            blob=json.dumps(body or {}).encode();out=[]
            env={"PATH_INFO":path,"REQUEST_METHOD":method,"CONTENT_LENGTH":str(len(blob)),"wsgi.input":io.BytesIO(blob)}
            if auth: env["HTTP_AUTHORIZATION"]="Basic "+base64.b64encode(b"admin:local-test-password").decode()
            if csrf: env["HTTP_X_NOTIFY"]="1"
            resp=b"".join(app(env,lambda status,headers:out.append(status)))
            return out[0],resp
        self.assertTrue(call("/api/state",auth=False)[0].startswith("401"))
        self.assertTrue(call("/")[0].startswith("200"))
        self.assertTrue(call("/api/stop","POST",csrf=False)[0].startswith("404"))
        self.assertEqual(len(json.loads(call("/api/state")[1])["contacts"]),2)
    def test_error_stops_queue(self):
        self.s.start(["70000000001","70000000002"],"ru","kk","demo")
        job=self.s.claim()
        self.s.finish(job,"unknown","uncertain")
        self.assertEqual([x["status"] for x in self.s.state()["jobs"]],["unknown","cancelled"])
        self.assertIsNone(self.s.claim(10**12))
    def test_add_contact_and_duplicate(self):
        self.assertEqual(self.s.add_contact("+7 (777) 123-45-67","New","kk",False),"77771234567")
        with self.assertRaises(PanelError): self.s.add_contact("8 777 123 45 67","Duplicate","ru",False)
        with self.assertRaises(PanelError): self.s.add_contact("invalid","Bad","ru",False)
        self.assertEqual(len(self.s.state()["contacts"]),3)
    @patch.dict(os.environ, {"NOTIFY_DEVICE_TOKEN":"x"*40,"NOTIFY_AUTOREMOTE_URL":"https://autoremotejoaomgcd.appspot.com/sendmessage?key=fake&message=nt"})
    def test_device_lifecycle(self):
        with self.assertRaises(PanelError): self.s.start(["70000000001"],"ru","kk","live")
        self.s.update("70000000001","ru",True)
        self.s.update("70000000002","kk",True)
        self.s.start(["70000000001","70000000002"],"Здравствуйте!","Сәлем!","live")
        self.assertFalse(self.s.device_claim()["has_job"])
        with patch("panel.wake_device",return_value=True) as wake:
            self.assertTrue(worker(self.s))
            self.assertFalse(worker(self.s))
            wake.assert_called_once()
        j=self.s.device_claim()
        self.assertEqual((j["phone"],j["message"]),("70000000001","Здравствуйте!"))
        self.assertFalse(self.s.device_claim()["has_job"])
        self.assertTrue(self.s.device_result(j["id"],"clicked"))
        self.assertTrue(self.s.device_result(j["id"],"clicked"))
        with self.s.tx() as q:
            events=q("SELECT * FROM notify_history_events").fetchall()
            self.assertEqual(len(events),1)
            self.assertEqual(events[0]["job_id"],j["id"])
            self.assertIsNone(events[0]["linked_conversation"])
        self.assertFalse(worker(self.s))
        self.s.stop()
        self.assertEqual([i["status"] for i in self.s.state()["jobs"]],["clicked","cancelled"])
    @patch.dict(os.environ, {"NOTIFY_DEVICE_TOKEN":"x"*40,"NOTIFY_AUTOREMOTE_URL":"https://autoremotejoaomgcd.appspot.com/sendmessage?key=fake&message=nt"})
    def test_stop_before_phone_and_timeout(self):
        self.s.update("70000000001","ru",True)
        self.s.start(["70000000001"],"ru","kk","live")
        self.s.claim()
        self.s.stop()
        self.assertFalse(self.s.device_claim()["has_job"])
        self.assertEqual(self.s.state()["jobs"][0]["status"],"cancelled")
        self.s.start(["70000000001"],"ru","kk","live")
        after=self.s.state()["next_at"]+1
        self.s.claim(after)
        self.s.expire(after+121)
        self.assertEqual(self.s.state()["jobs"][0]["status"],"unknown")
        self.assertFalse(self.s.device_claim()["has_job"])
    @patch.dict(os.environ, {"NOTIFY_DEVICE_TOKEN":"x"*40})
    def test_device_auth(self):
        app=make_app(self.s)
        def call(token):
            statuses=[];env={"PATH_INFO":"/api/device/claim","REQUEST_METHOD":"POST","CONTENT_LENGTH":"2","wsgi.input":io.BytesIO(b"{}"),"HTTP_AUTHORIZATION":"Bearer "+token}
            body=b"".join(app(env,lambda status,headers:statuses.append(status)))
            return statuses[0],json.loads(body)
        self.assertTrue(call("bad")[0].startswith("401"))
        self.assertEqual(call("x"*40)[1],{"has_job":False})
if __name__=="__main__":unittest.main()
