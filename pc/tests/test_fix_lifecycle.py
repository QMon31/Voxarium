"""Test delle correzioni su avvio/arresto, crash, PvP, memoria, RCON ed editor dei file (server_manager.py, platform_utils.py)."""
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import platform_utils as pu  # noqa: E402
import server_manager as sm  # noqa: E402

REAL_SLEEP = time.sleep


class FakeProc:
    """Processo Popen finto: si chiude con quit(codice) o kill()."""

    def __init__(self):
        self.done, self.code, self.killed = threading.Event(), None, False
        self.stdin = self.stdout = None

    def quit(self, code=0):
        self.code = code
        self.done.set()

    def poll(self):
        return self.code if self.done.is_set() else None

    def wait(self):
        self.done.wait()
        return self.code

    def kill(self):
        self.killed = True
        self.quit(1)


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="csm_test_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.srv = os.path.join(self.dir, "srvA")
        os.makedirs(self.srv)
        self.pushes = []
        for p in (mock.patch.object(sm.ServerManager, "_find_running_minecraft_proc", return_value=None),
                  mock.patch.object(sm.ServerManager, "send_push_notification",
                                    lambda s, **k: self.pushes.append(k.get("title")))):
            p.start()
            self.addCleanup(p.stop)
        self.m = self.manager({})

    def manager(self, extra):
        path = os.path.join(self.dir, f"config{len(os.listdir(self.dir))}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"server_dir": self.srv, "push_secret": "z" * 64, "push_topic": "mc_server_0011223344556677",
                       **extra}, f)
        m = sm.ServerManager(config_path=path)
        m.running = False
        return m


class StopWorkerTest(_Base):
    """Un arresto riguarda solo il server che stava spegnendo, mai quello riacceso subito dopo."""

    def _start(self):
        """start_server vero, con processo finto e porta libera."""
        with mock.patch.object(sm.subprocess, "Popen", return_value=FakeProc()), \
                mock.patch.object(sm.psutil, "Process", side_effect=RuntimeError), \
                mock.patch.object(sm, "query_server_status", return_value={"online": False}), \
                mock.patch.object(sm, "refresh_path_from_system"), \
                mock.patch.object(self.m, "_read_stdout"), \
                mock.patch.object(self.m, "get_launch_command", return_value=["java"]):
            self.assertEqual(self.m.start_server()["status"], "success")
        self.m.state = "ONLINE"
        return self.m.process

    def test_kill_and_start_during_stop_leaves_new_server_alone(self):
        m, sent, new = self.m, [], []
        self._start()

        def sleep(_s):
            if not new:   # subito dopo l'avviso in chat: Forza arresto e Avvia
                m.stop_server(force=True)
                new.append(self._start())
        with mock.patch.object(m, "send_command", side_effect=lambda c: sent.append(c) or {"status": "success"}), \
                mock.patch.object(sm.time, "sleep", sleep):
            m._graceful_stop_worker("Arresto")
        self.assertEqual(len(sent), 1)   # solo l'avviso al server di prima: né save-all né stop al nuovo
        self.assertIs(m.process, new[0])
        self.assertEqual((m.state, new[0].killed), ("ONLINE", False))
        new[0].quit()

    def _restart_when(self, trigger):
        """Arresto normale; il vecchio server si chiude e l'utente preme Avvia nel momento scelto da trigger."""
        m, new, old = self.m, [], self._start()
        m.intentional_stop = True

        def swap():
            old.quit(0)
            while m.process is old:   # _monitor_exit segna STOPPED
                REAL_SLEEP(0.01)
            new.append(self._start())
        trigger(m, swap)
        self.assertIs(m.process, new[0])
        self.assertEqual((m.state, new[0].killed), ("ONLINE", False))
        new[0].quit()

    def test_start_while_waiting_for_exit(self):
        def trigger(m, swap):
            m.STOP_TIMEOUT_SECONDS, calls = 3, []

            def sleep(_s):
                calls.append(1)
                if len(calls) == 3:   # primo giro di attesa dopo "stop"
                    swap()
            with mock.patch.object(m, "send_command", return_value={"status": "success"}), \
                    mock.patch.object(sm.time, "sleep", sleep):
                m._graceful_stop_worker("Arresto")
        self._restart_when(trigger)

    def test_start_right_after_stop_command(self):
        def trigger(m, swap):
            m.STOP_TIMEOUT_SECONDS = 0
            sent = []

            def send(cmd):
                sent.append(cmd)
                return {"status": "success"}
            with mock.patch.object(m, "send_command", side_effect=send), \
                    mock.patch.object(sm.time, "sleep"), \
                    mock.patch.object(sm, "range", lambda n: (swap(), iter(()))[1], create=True):
                m._graceful_stop_worker("Arresto")
            self.assertEqual(sent[-1], "stop")
        self._restart_when(trigger)

    def test_normal_stop_and_timeout_still_work(self):
        m = self.m
        p = self._start()
        with mock.patch.object(m, "send_command", side_effect=lambda c: (c == "stop" and p.quit(0)) or {"status": "success"}), \
                mock.patch.object(sm.time, "sleep", lambda s: REAL_SLEEP(0.01)):
            m._graceful_stop_worker("Arresto")
        self.assertEqual((m.state, m.process, p.killed), ("STOPPED", None, False))
        p, m.STOP_TIMEOUT_SECONDS = self._start(), 1
        m.intentional_stop = True
        with mock.patch.object(m, "send_command", return_value={"status": "success"}), \
                mock.patch.object(sm.time, "sleep", lambda s: None):
            m._graceful_stop_worker("Arresto")
        self.assertTrue(p.killed)   # non risponde allo stop: chiusura forzata come prima


class CrashExitZeroTest(_Base):
    CRASH = ["[12:00:00] [Server thread/ERROR]: Encountered an unexpected exception",
             "[12:00:00] [Server thread/ERROR]: This crash report has been saved to: C:/srv/crash-reports/x.txt",
             "[12:00:00] [Server thread/INFO]: Stopping server"]

    def _exit(self, lines, intentional=False, code=0):
        m = self.m
        m.crash_history.clear()
        m._mc_stop_seen = m._mc_crash_seen = m._mc_stop_asked = False
        m.state, m.intentional_stop, m.auto_restart_on_crash = "ONLINE", intentional, True
        m.process = p = FakeProc()
        # Il lettore della console finisce dopo la chiusura del processo, come può succedere davvero
        m.stdout_thread = threading.Thread(target=lambda: (REAL_SLEEP(0.1), [m._parse_log_line(x) for x in lines]))
        m.stdout_thread.start()
        p.quit(code)
        with mock.patch.object(m, "_crash_auto_restart_worker") as restart:
            m._monitor_exit()
            REAL_SLEEP(0.05)
        m.stdout_thread.join()
        return m.state, len(m.crash_history), restart.called

    def test_crash_with_exit_zero_is_a_crash(self):
        self.assertEqual(self._exit(self.CRASH), ("CRASHED", 1, True))
        self.assertIn("Server Minecraft Crashato!", self.pushes)

    def test_wanted_stops_are_not_crashes(self):
        stop = ["[12:00:00] [Server thread/INFO]: [M0n31: Stopping the server]",
                "[12:00:00] [Server thread/INFO]: Stopping server"]
        self.assertEqual(self._exit(stop), ("STOPPED", 0, False))
        self.assertEqual(self._exit(self.CRASH, intentional=True), ("STOPPED", 0, False))   # Arresta dal pannello
        self.assertEqual(self._exit(self.CRASH[:2] + stop), ("STOPPED", 0, False))          # /stop dopo un rapporto
        self.assertEqual(self._exit(["[12:00:00] [Server thread/INFO]: <Bob> Crash report saved to x"]), ("STOPPED", 0, False))


class PvpPerServerTest(_Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(sm.ServerManager, "pvp_is_gamerule", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        self.other = os.path.join(self.dir, "srvB")
        os.makedirs(self.other)

    def _apply(self, m):
        sent = []
        m.state = "ONLINE"
        with mock.patch.object(m, "send_command", side_effect=lambda c: sent.append(c) or {"status": "success"}), \
                mock.patch.object(sm.time, "sleep"):
            m._apply_pending_pvp()
        m.state = "STOPPED"
        return sent

    def test_choice_stays_with_its_server(self):
        m = self.m
        m.state = "STOPPED"
        self.assertEqual(m.set_pvp(False), "pending")
        m.config["server_dir"] = self.other
        self.assertEqual((self._apply(m), m.pvp_choice()), ([], {}))
        m.config["server_dir"] = self.srv
        self.assertEqual(self._apply(m), ["gamerule pvp false"])
        self.assertEqual(self._apply(m), [])   # una volta sola
        self.assertEqual(m.pvp_choice()["value"], "false")

    def test_old_global_keys_move_to_active_server(self):
        m = self.manager({"pvp_pending": "false", "pvp_gamerule": "false"})
        self.assertEqual(m.pvp_choice(), {"value": "false", "pending": True})
        with open(m.config_path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertNotIn("pvp_pending", saved)
        self.assertNotIn("pvp_gamerule", saved)
        self.assertEqual(len(saved["pvp_by_server"]), 1)


class RamAlertTest(_Base):
    def _run(self, values, step=10, total=4.0):
        """values: GB usati, una lettura ogni step secondi; restituisce gli avvisi partiti."""
        m = self.m
        self.pushes.clear()
        m.state, m._last_ram_alert_time, m._ram_high_since = "ONLINE", 0.0, None
        m.psutil_proc = mock.Mock(pid=1, is_running=lambda: True, cpu_percent=lambda interval=None: 0,
                                  memory_info=lambda: mock.Mock(rss=4 * 1024 ** 3))
        m._last_disk_alert_time = 9e12   # solo l'avviso della memoria
        now = [1e9]
        with mock.patch.object(m, "get_configured_max_ram_gb", return_value=4.0), \
                mock.patch.object(sm.time, "time", lambda: now[0]):
            for v in values:
                now[0] += step
                m._get_jvm_heap_usage = lambda pid, v=v: (v, total) if v else None
                m._record_metrics_snapshot()
        return [p for p in self.pushes if p == "Allarme Memoria Server"]

    def test_peaks_are_not_an_alarm_but_a_full_memory_is(self):
        self.assertEqual(self._run([2.0, 3.0, 3.8, 1.5, 3.0, 3.9, 1.4] * 5), [])     # server sano: sale e scende
        self.assertEqual(self._run([3.65 + i / 100 for i in range(20)]), [])          # nessuna pulizia ancora fatta
        self.assertEqual(self._run([None] * 30), [])                                  # senza jcmd (solo il processo)
        self.assertEqual(self._run([1.9, 1.95, 1.9] * 10, total=2.0), [])             # 2 GB presi su 4 permessi
        self.assertEqual(len(self._run([3.9, 3.8, 3.9, 3.75] * 10)), 1)               # piena anche dopo le pulizie


class RconSlowReplyTest(_Base):
    def _send(self, answer_auth):
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)
        got = []

        def server():
            conn, _ = srv.accept()
            conn.recv(1024)
            body = struct.pack("<ii", 99 if answer_auth else -1, 2) + b"\x00\x00"
            conn.sendall(struct.pack("<i", len(body)) + body)
            got.append(conn.recv(1024))
            REAL_SLEEP(0.4)
            conn.close()
        t = threading.Thread(target=server, daemon=True)
        t.start()
        m = self.m
        m.RCON_REPLY_TIMEOUT = 0.1
        m.psutil_proc = mock.Mock(is_running=lambda: True)
        with mock.patch.object(m, "_get_rcon_credentials", return_value=(srv.getsockname()[1], "x")):
            res = m.send_command("give Bob dirt")
        t.join(2)
        return res, got

    def test_slow_reply_is_not_reported_as_not_sent(self):
        res, got = self._send(True)
        self.assertIn(b"give Bob dirt", got[0])
        self.assertEqual(res, {"status": "success", "message": sm.RCON_NO_REPLY_MSG})

    def test_refused_password_is_still_an_error(self):
        res, _ = self._send(False)
        self.assertEqual(res["status"], "error")


class TextEncodingTest(_Base):
    def _file(self, data):
        with open(os.path.join(self.srv, "a.cfg"), "wb") as f:
            f.write(data)
        return os.path.join(self.srv, "a.cfg")

    def test_editor_keeps_file_encoding(self):
        nl = os.linesep.encode()
        for enc, bom in (("cp1252", b""), ("utf-8", b""), ("utf-8", b"\xef\xbb\xbf")):
            with self.subTest(enc=enc, bom=bom):
                p = self._file(bom + "città=1\r\nx=2\r\n".encode(enc))
                res = self.m.read_config_file("a.cfg")
                self.assertEqual(res["content"], "città=1\nx=2\n")
                self.assertEqual(self.m.save_config_file("a.cfg", res["content"] + "è=3\n")["status"], "success")
                with open(p, "rb") as f:
                    self.assertEqual(f.read(), bom + "città=1\nx=2\nè=3\n".encode(enc).replace(b"\n", nl))
        self._file("è".encode("cp1252"))
        self.assertEqual(pu.encode_like(os.path.join(self.srv, "a.cfg"), "日"), "日".encode("utf-8"))
        self.assertEqual(pu.encode_like(os.path.join(self.srv, "nuovo.cfg"), "è"), "è".encode("utf-8"))

    def test_binary_file_is_refused(self):
        for data in (b"PK\x03\x04\x00\x00", b"\x81\x8d\xff"):
            p = self._file(data)
            with self.assertRaises(ValueError):
                pu.read_text_keep_encoding(p)
            self.assertEqual(self.m.read_config_file("a.cfg"), {"status": "error", "message": pu.NOT_TEXT_MSG})


class SwitchedServerTest(unittest.TestCase):
    def test_properties_of_another_server_are_refused(self):
        import ast
        with open(os.path.join(ROOT, "routes", "properties_metrics.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_refuse_if_server_switched")

        class Refused(Exception):
            def __init__(self, status_code, detail):
                self.status_code, self.detail = status_code, detail
        from typing import Optional
        ns = {"HTTPException": Refused, "Optional": Optional, "SERVER_SWITCHED_MSG": "msg",
              "instance_manager": mock.Mock(get_active_instance=lambda: {"id": "inst_b"})}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "x", "exec"), ns)
        ns["_refuse_if_server_switched"](None)
        ns["_refuse_if_server_switched"]("inst_b")
        with self.assertRaises(Refused) as e:
            ns["_refuse_if_server_switched"]("inst_a")
        self.assertEqual(e.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
