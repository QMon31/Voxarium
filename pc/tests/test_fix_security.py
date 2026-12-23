"""Correzioni di sicurezza di app.py: limite del corpo delle richieste, elenco dei PIN errati, WebSocket, scaricamento
dei backup, stato pubblico del backup, avviso di fine backup. Le funzioni si leggono da app.py senza avviarlo."""
import ast
import asyncio
import json
import os
import re
import tempfile
import threading
import time
import types
import typing
import unittest

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as _f:
    SRC = _f.read()
TREE = ast.parse(SRC)


def _load(ns, *names):
    """Esegue in ns le funzioni, classi e costanti di app.py con questi nomi (senza @app...)."""
    base = {n: getattr(typing, n) for n in ("Any", "Dict", "List", "Optional")}
    base.update(asyncio=asyncio, json=json, os=os, re=re, threading=threading, time=time, HTTPException=HTTPException,
                Request=Request, FileResponse=FileResponse, JSONResponse=JSONResponse, BaseModel=BaseModel)
    for k, v in base.items():
        ns.setdefault(k, v)
    nodes = []
    for n in TREE.body:
        name = getattr(n, "name", None)
        if isinstance(n, ast.Assign):
            name = n.targets[0].id if isinstance(n.targets[0], ast.Name) else None
        elif isinstance(n, ast.AnnAssign):
            name = n.target.id
        if name in names:
            if hasattr(n, "decorator_list"):
                n.decorator_list = []
            nodes.append(n)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "app.py", "exec"), ns)
    missing = [n for n in names if n not in ns]
    assert not missing, missing
    return ns


def _call(app, method, path, chunks=(b"",), headers=None, query=b""):
    """Una richiesta ASGI: restituisce (stato, intestazioni, corpo, pezzi del corpo letti)."""
    sent, read = [], [0]
    chunks = list(chunks)

    async def receive():
        if read[0] < len(chunks):
            read[0] += 1
            return {"type": "http.request", "body": chunks[read[0] - 1], "more_body": read[0] < len(chunks)}
        await asyncio.sleep(3600)

    async def send(m):
        sent.append(m)
    hdrs = {"host": "192.168.1.10:8080", "content-type": "application/json", **(headers or {})}
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
             "raw_path": path.encode(), "root_path": "", "scheme": "http", "query_string": query,
             "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()],
             "client": ("81.0.0.9", 5000), "server": ("0.0.0.0", 8443)}
    asyncio.run(asyncio.wait_for(app(scope, receive, send), 20))
    start = sent[0]
    return (start["status"], {k.decode(): v.decode() for k, v in start["headers"]},
            b"".join(m.get("body", b"") for m in sent[1:]), read[0])


class BodySizeLimitTest(unittest.TestCase):
    MB = b"a" * (1024 * 1024)

    def setUp(self):
        def verify(request):
            if request.headers.get("x-admin-token") != "tok":
                raise HTTPException(status_code=401, detail="Inserisci il PIN.")
        self.ns = _load({"verify_admin_access": verify}, "MAX_BODY_WITHOUT_PIN", "MAX_BODY_WITH_PIN", "UPLOAD_PATHS",
                        "BODY_TOO_LARGE_MSG", "_HALF_EMOJI", "clean_text", "BodySizeLimitMiddleware")
        app = self.app = FastAPI()
        self.uploaded = []

        @app.post("/api/auth/verify")
        async def _verify(request: Request):
            return {"n": len(await request.body())}

        @app.post("/api/files/save")
        async def _save(request: Request):
            verify(request)
            return {"n": len((await request.json())["content"])}

        @app.post("/api/files/upload")
        async def _upload(request: Request):
            verify(request)
            async for c in request.stream():
                self.uploaded.append(len(c))
            return {}
        app.add_middleware(self.ns["BodySizeLimitMiddleware"])

    def test_huge_login_refused_without_reading_it_all(self):
        # Senza Content-Length, o con uno falso: contano i byte arrivati
        for headers in ({}, {"content-length": "10"}):
            code, _, _, read = _call(self.app, "POST", "/api/auth/verify", [self.MB] * 50, headers)
            self.assertEqual((code, read), (413, 1))
        code, _, _, read = _call(self.app, "POST", "/api/auth/verify", [self.MB] * 50, {"content-length": "52428800"})
        self.assertEqual((code, read), (413, 0))
        self.assertEqual(_call(self.app, "POST", "/api/auth/verify", [b'{"pin":', b'"123456"}'])[2], b'{"n":16}')

    def test_expired_access_still_answers_401(self):
        # Pannello e app con 401 chiedono il PIN: con 413 chi salva un file con l'accesso scaduto non lo farebbe
        code, _, body, read = _call(self.app, "POST", "/api/files/save", [self.MB] * 10)
        self.assertEqual((code, read), (401, 1))
        self.assertIn(b"PIN", body)

    def test_largest_editable_file_can_be_saved(self):
        tok = {"x-admin-token": "tok"}
        body = b'{"content": "' + b"\\u0001" * (5 * 1024 * 1024) + b'"}'
        code, _, out, _ = _call(self.app, "POST", "/api/files/save", [body[i:i + 65536] for i in range(0, len(body), 65536)], tok)
        self.assertEqual((code, out), (200, b'{"n":5242880}'))
        self.assertEqual(_call(self.app, "POST", "/api/files/save", [self.MB] * 40, tok)[0], 413)

    def test_uploads_unlimited_only_with_access(self):
        self.assertEqual(_call(self.app, "POST", "/api/files/upload", [self.MB] * 40, {"x-admin-token": "tok"})[0], 200)
        self.assertEqual(sum(self.uploaded), 40 * len(self.MB))
        self.assertEqual(_call(self.app, "POST", "/api/files/upload", [self.MB] * 40)[::3], (401, 0))

    def test_upload_routes_check_access_before_reading(self):
        self.assertIn("app.add_middleware(BodySizeLimitMiddleware)", SRC)
        for fname, func in (("files.py", "api_files_upload"), ("mods.py", "api_upload_mod_file")):
            with open(os.path.join(ROOT, "routes", fname), encoding="utf-8") as f:
                node = next(n for n in ast.parse(f.read()).body if getattr(n, "name", "") == func)
            self.assertEqual(ast.unparse(node.body[0]), "verify_admin_access(request)")
            self.assertIn(re.search(r"/api/[\w/]+", ast.unparse(node.decorator_list[0])).group(), self.ns["UPLOAD_PATHS"])


class NoFramingTest(unittest.TestCase):
    def test_header_on_every_answer(self):
        ns = _load({}, "no_framing_middleware")
        app = FastAPI()
        app.middleware("http")(ns["no_framing_middleware"])
        for path, code in (("/docs", 200), ("/non-esiste", 404)):
            res = _call(app, "GET", path)
            self.assertEqual(res[0], code)
            self.assertEqual(res[1]["x-frame-options"], "DENY")
            self.assertIn("frame-ancestors 'none'", res[1]["content-security-policy"])


class WrongPinListTest(unittest.TestCase):
    def test_repeated_pin_does_not_grow_the_lists(self):
        import hashlib
        clock = [1000.0]
        ns = _load({"hashlib": hashlib, "time": types.SimpleNamespace(time=lambda: clock[0]), "VerifyPinRequest": object,
                    "manager": types.SimpleNamespace(config={"admin_pin": "583921"}),
                    "is_internet_request": lambda r: True, "pin_is_default": lambda: False,
                    "_alert_internet_pin_lock": lambda: None},
                   "verify_pin", "_wait_text", "_too_many_pins", "_auth_failed_attempts", "_internet_failed_attempts",
                   "_auth_lock", "AUTH_LOCK_SECONDS", "AUTH_MAX_WRONG_PINS", "AUTH_INTERNET_WINDOW_SECONDS",
                   "AUTH_INTERNET_MAX_WRONG_PINS")

        def attempt(pin, ip="81.0.0.9"):
            try:
                return ns["verify_pin"](types.SimpleNamespace(pin=pin),
                                        types.SimpleNamespace(client=types.SimpleNamespace(host=ip))).status_code
            except HTTPException as e:
                return e.status_code
        for _ in range(500):
            self.assertEqual(attempt("000111"), 403)
        self.assertEqual(len(ns["_auth_failed_attempts"]["81.0.0.9"]), 1)
        self.assertEqual(len(ns["_internet_failed_attempts"]), 1)
        # Lo stesso PIN riprovato resta "recente": il blocco scatta come prima al quinto PIN diverso
        clock[0] += 500
        attempt("000111")
        clock[0] += 200
        self.assertEqual([attempt(p) for p in ("1", "2", "3", "4", "5")], [403] * 4 + [429])
        # Indirizzi con i tentativi scaduti: tolti
        ns["_auth_failed_attempts"].update({f"x{i}": [(0.0, "a")] for i in range(1500)})
        attempt("9", ip="192.168.1.3")
        self.assertLess(len(ns["_auth_failed_attempts"]), 5)


class WebSocketTest(unittest.TestCase):
    def test_nothing_slow_on_the_event_loop(self):
        """Ricerca del router, RCON, lettura degli ZIP: nel ciclo principale fermavano pannello, app e internet."""
        slow = {"build_network_payload", "get_status", "postpone_scheduled_restart", "start_backup", "cancel_backup",
                "send_command", "talk_to_server", "get_full_status", "server_fully_stopped"}

        def calls(node):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    continue
                if isinstance(child, ast.Call):
                    name = getattr(child.func, "attr", getattr(child.func, "id", ""))
                    if name in slow:
                        yield name, child.lineno
                yield from calls(child)
        self.assertEqual([(f.name, c) for f in ast.walk(TREE) if isinstance(f, ast.AsyncFunctionDef) for c in calls(f)], [])

    def _closed(self, require_pin, **state):
        closed = []

        class WS:
            def __init__(self):
                self.state = types.SimpleNamespace(**state)

            async def close(self, code):
                closed.append(code)
        sockets = [WS()]
        ns = {"active_websockets": sockets, "valid_auth_tokens": {"buono"},
              "remote_access": types.SimpleNamespace(user_closed=False),
              "manager": types.SimpleNamespace(config={"require_pin_for_remote": require_pin})}
        lp = asyncio.new_event_loop()
        t = threading.Thread(target=lp.run_forever)
        t.start()
        try:
            ns["loop"] = lp
            _load(ns, "_close_revoked_websockets")["_close_revoked_websockets"]()
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0), lp).result(5)
        finally:
            lp.call_soon_threadsafe(lp.stop)
            t.join(5)
            lp.close()
        self.assertEqual(len(sockets), 0 if closed else 1)
        return closed

    def test_devices_without_pin_closed_when_pin_is_required_again(self):
        self.assertEqual(self._closed(True, lan_without_pin=True, auth_token=""), [4401])
        self.assertEqual(self._closed(True, lan_without_pin=True, auth_token="buono"), [])    # il PIN l'aveva dato
        self.assertEqual(self._closed(False, lan_without_pin=True, auth_token="vecchio"), [])
        self.assertEqual(self._closed(True, lan_without_pin=False, auth_token=None), [])      # il PC Host
        self.assertEqual(self._closed(True, lan_without_pin=False, auth_token="vecchio"), [4401])
        body = SRC[SRC.index("def update_config("):SRC.index("# Windows Auto-Start Management")]
        # A ogni salvataggio, non solo se cambia il PIN, e dopo aver scritto il valore nuovo
        self.assertIn("\n        _close_revoked_websockets()", body)
        self.assertLess(body.index("current[k] = v"), body.index("\n        _close_revoked_websockets()"))


class BackupRoutesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.items = []
        self.access = True

        def verify(request):
            if not self.access:
                raise HTTPException(status_code=401, detail="PIN")
        main = os.path.join(self.dir.name, "Backup_Main.zip")
        self.mgr = types.SimpleNamespace(list_available_backups=lambda: self.items, target_path=main,
                                         target_filename="Backup_Main.zip")
        import secrets
        self.ns = _load({"backup_mgr": self.mgr, "verify_admin_access": verify, "secrets": secrets,
                         "has_admin_access": lambda r: self.access, "app": None},
                        "_zip_response", "_backup_path_by_id", "create_download_ticket", "download_backup_item",
                        "DOWNLOAD_TICKET_SECONDS", "_download_tickets", "_download_tickets_lock", "DownloadTicketRequest",
                        "get_backup_status", "PUBLIC_BACKUP_KEYS")

    def _zip(self, name, bid, sub=""):
        path = os.path.join(self.dir.name, sub, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"PK")
        self.items.append({"id": bid, "filename": name, "path": path})
        return path

    def _code(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except HTTPException as e:
            return e.status_code

    def test_non_latin_names(self):
        for i, name in enumerate(("Backup_Supraviețuire.zip", "Backup_Сервер.zip", "Backup_日本.zip", "Backup_Città.zip")):
            self._zip(name, f"b{i}")
            res = self.ns["download_backup_item"](None, id=f"b{i}")
            self.assertIn("attachment", res.headers["content-disposition"])

    def test_same_name_in_two_folders(self):
        a, b = self._zip("Backup_X.zip", "cloud_a/Backup_X.zip", "a"), self._zip("Backup_X.zip", "cloud_b/Backup_X.zip", "b")
        get = self.ns["download_backup_item"]
        self.assertEqual(get(None, id="cloud_b/Backup_X.zip").path, b)
        self.assertEqual(self._code(get, None, id="Backup_X.zip"), 404)   # non si sa quale
        self.items.pop()
        self.assertEqual(get(None, id="Backup_X.zip").path, a)

    def test_ticket(self):
        path = self._zip("Backup_X.zip", "cloud_X")
        self._zip("Backup_Y.zip", "cloud_Y")
        make, get = self.ns["create_download_ticket"], self.ns["download_backup_item"]
        req = self.ns["DownloadTicketRequest"](id="cloud_X")
        t1, t2 = make(req, None)["ticket"], make(req, None)["ticket"]
        self.assertEqual(self._code(make, self.ns["DownloadTicketRequest"](id="sparito"), None), 404)
        self.access = False
        self.assertEqual(self._code(make, req, None), 401)
        self.assertEqual(self._code(get, None, id="cloud_X"), 401)
        self.assertEqual(get(None, id="cloud_Y", ticket=t1).path, path)        # vale solo per il suo backup
        self.assertEqual(self._code(get, None, ticket=t1), 403)                # una volta sola
        self.assertEqual(self._code(get, None, ticket="inventato"), 403)
        expires, bid = self.ns["_download_tickets"][t2]
        self.assertLessEqual(expires - time.time(), 60)
        self.ns["_download_tickets"][t2] = (time.time() - 1, bid)
        self.assertEqual(self._code(get, None, ticket=t2), 403)

    def test_public_status(self):
        full = {"active": False, "percent": 0, "operation": "backup", "error": r"[WinError 3] C:\Users\Nome\x",
                "status": r"Errore: C:\Users\Nome", "cloud_error": r"G:\x", "current_file": "world/a.dat",
                "skipped_files": ["world/b.dat"], "target_path": "x", "existing_backup_exists": True}
        self.mgr.get_status = lambda: dict(full)
        self.assertEqual(self.ns["get_backup_status"](None), full)
        self.access = False
        self.assertEqual(self.ns["get_backup_status"](None),
                         {"active": False, "percent": 0, "operation": "backup", "existing_backup_exists": True})


class BackupDoneMessageTest(unittest.TestCase):
    def _done(self, **item):
        pushes, logs = [], []
        mgr = types.SimpleNamespace(add_log=logs.append, send_push_notification=lambda **kw: pushes.append(kw))
        ns = _load({"loop": None, "active_websockets": [], "manager": mgr}, "broadcast_backup_to_ws", "RESTORE_DONE_MSG",
                   "CLOUD_COPY_FAILED_NOTE", "_last_backup_notified_timestamp")
        ns["broadcast_backup_to_ws"]({"active": False, "percent": 100, "completed_at": "23/12/2026 10:00:00",
                                      "processed_mb": 12.5, "elapsed_seconds": 9, **item})
        return pushes, logs

    def test_cloud_failure_is_told(self):
        pushes, logs = self._done(operation="backup", cloud_error=r"[WinError 3] G:\Il mio Drive")
        self.assertEqual(pushes[0]["title"], "Backup Server Completato!")
        # Il modello che l'app pubblicata riconosce ("...{0} MB è terminato con successo{1}!{2}") vale ancora
        self.assertEqual(pushes[0]["message"], "Il backup del server Minecraft da 12.5 MB è terminato con successo in 9s! "
                                               "Attenzione: la copia su Google Drive non è riuscita.")
        self.assertTrue(any("WinError 3" in line for line in logs))      # il motivo solo nella console
        self.assertTrue(self._done(cloud_synced=True)[0][0]["message"].endswith("(Sincronizzato su Cloud)"))
        self.assertTrue(self._done(cloud_error=None)[0][0]["message"].endswith("in 9s!"))

    def test_restore_done_only_when_it_worked(self):
        self.assertEqual(self._done(operation="restore")[0][0]["title"], "Ripristino Completato!")
        self.assertEqual(self._done(operation="restore", error="3 file non scritti")[0], [])
        self.assertEqual(self._done(operation="restore", completed_at=None)[0], [])


class ConfigFileInstanceTest(unittest.TestCase):
    def test_save_refused_after_switching_server(self):
        im = types.SimpleNamespace(get_active_instance=lambda: {"id": "b"})
        ns = _load({"instance_manager": im}, "INSTANCE_CHANGED_MSG", "_require_same_instance")
        ns["_require_same_instance"](None)     # pannelli e app che non mandano l'id: come prima
        ns["_require_same_instance"]("b")
        with self.assertRaises(HTTPException) as ctx:
            ns["_require_same_instance"]("a")
        self.assertEqual((ctx.exception.status_code, ctx.exception.detail),
                         (409, "Il server attivo è cambiato: ricarica la pagina prima di salvare."))
        for name in ("api_save_config_file", "api_restore_config_file"):
            fn = next(n for n in TREE.body if getattr(n, "name", "") == name)
            self.assertEqual([ast.unparse(x) for x in fn.body[:2]],
                             ["verify_admin_access(request)", "_require_same_instance(req.instance_id)"])


class HalfEmojiTest(unittest.TestCase):
    """Mezza emoji in un messaggio: finita nella chat, /api/status rispondeva 500 e i pannelli si scollegavano."""

    def setUp(self):
        def verify(request):
            return True
        self.ns = _load({"verify_admin_access": verify}, "MAX_BODY_WITHOUT_PIN", "MAX_BODY_WITH_PIN", "UPLOAD_PATHS",
                        "BODY_TOO_LARGE_MSG", "_HALF_EMOJI", "clean_text", "SafeJSONResponse", "BodySizeLimitMiddleware")

    def _echo(self, body):
        got = []

        async def app(scope, receive, send):
            got.append((await receive())["body"])
            await JSONResponse({})(scope, receive, send)
        _call(self.ns["BodySizeLimitMiddleware"](app), "POST", "/api/chat/talk", [body])
        return got[0]

    def test_request_is_cleaned(self):
        self.assertEqual(json.loads(self._echo(b'{"m": "ciao \\ud83d", "l": ["\\udc00"]}')), {"m": "ciao \ufffd", "l": ["\ufffd"]})

    def test_whole_emoji_and_other_bodies_unchanged(self):
        self.assertEqual(json.loads(self._echo(b'{"m": "\\ud83d\\ude00 \\\\ud800"}')), {"m": "\U0001f600 \\ud800"})
        for raw in (b'{"m": "x"}', b'{rotto \\ud83d', b"[" * 50000 + b"\\ud83d"):
            self.assertEqual(self._echo(raw), raw)

    def test_response_never_fails(self):
        self.assertEqual(json.loads(self.ns["SafeJSONResponse"]({"f": "a\ud800"}).body), {"f": "a\ufffd"})
        self.assertIn("app.router.default_response_class = SafeJSONResponse", SRC)
        self.assertIn("clean_text(await websocket.receive_json())", SRC)

    def test_disconnect_gets_a_response(self):
        sent = []

        async def receive():
            return {"type": "http.disconnect"}

        async def send(m):
            sent.append(m["type"])
        scope = {"type": "http", "method": "POST", "path": "/api/x", "headers": [], "query_string": b""}
        asyncio.run(self.ns["BodySizeLimitMiddleware"](None)(scope, receive, send))
        self.assertIn("http.response.start", sent)


if __name__ == "__main__":
    unittest.main()
