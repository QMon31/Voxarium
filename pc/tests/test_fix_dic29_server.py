"""Test delle correzioni del 29/12 su server_manager.py e upnp_manager.py (memoria Java, run.bat, PvP, crash, timer, UPnP)."""
import io
import json
import os
import shutil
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
import upnp_manager  # noqa: E402

REAL_SLEEP = time.sleep
REAL_LOOP = sm.ServerManager._ticker_loop


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="csm_test_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.srv = os.path.join(self.dir, "srvA")
        os.makedirs(self.srv)
        self.pushes = []
        for p in (mock.patch.object(sm.ServerManager, "_find_running_minecraft_proc", return_value=None),
                  mock.patch.object(sm.ServerManager, "_remember_active_instance"),
                  mock.patch.object(sm.ServerManager, "_ticker_loop"),
                  mock.patch.object(sm.ServerManager, "send_push_notification",
                                    lambda s, **k: self.pushes.append(k.get("title")))):
            p.start()
            self.addCleanup(p.stop)
        path = os.path.join(self.dir, "config.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"server_dir": self.srv, "push_secret": "z" * 64, "push_topic": "mc_server_0011223344556677"}, f)
        self.m = sm.ServerManager(config_path=path)
        self.m.running = False

    def write(self, name, data):
        path = os.path.join(self.srv, name)
        with open(path, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def read(self, name):
        with open(os.path.join(self.srv, name), "rb") as f:
            return f.read()


def fake_psproc(alive=True):
    return mock.Mock(pid=4321, is_running=mock.Mock(return_value=alive), children=lambda recursive=True: [],
                     create_time=lambda: time.time())


class HeapInfoTest(_Base):
    def _heap(self, out):
        self.m._forget_heap()
        with mock.patch.object(self.m, "_find_jcmd", return_value="jcmd"), \
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=out)):
            return self.m._get_jvm_heap_usage(1)

    def test_all_java_formats(self):
        self.assertEqual(self._heap("1:\n garbage-first heap   total 4194304K, used 1048576K [0x0, 0x1)\n"), (1.0, 4.0))
        self.assertEqual(self._heap("1:\n garbage-first heap   total reserved 4194304K, committed 2097152K, used 1048576K"
                                    " [0x0, 0x1)\n"), (1.0, 2.0))
        self.assertEqual(self._heap("1:\n ZHeap           used 1024M, capacity 2048M, max capacity 4096M\n"), (1.0, 2.0))


class LaunchScriptTest(_Base):
    def command(self, text, name="run.bat"):
        path = self.write(name, text)
        self.m.config["server_run_bat"] = path
        with mock.patch.object(self.m, "_find_run_bat", return_value=path):
            return self.m.get_launch_command()

    def test_variable_inside_variable(self):
        self.assertEqual(self.command("set RAM=6G\r\nset OPTS=-Xms%RAM% -Xmx%RAM%\r\njava %OPTS% -jar server.jar nogui\r\n"),
                         ["java", "-Xms6G", "-Xmx6G", "-jar", "server.jar", "nogui"])

    def test_unknown_variable_matters_only_if_used(self):
        bad = "set OPTS=-Xmx%MEM_SCONOSCIUTA%\r\n"
        self.assertEqual(self.command(bad + "java %OPTS% -jar server.jar nogui\r\n"),
                         pu.script_fallback_command(os.path.join(self.srv, "run.bat")))
        self.assertEqual(self.command(bad + "java -Xmx2G -jar server.jar nogui\r\n"),
                         ["java", "-Xmx2G", "-jar", "server.jar", "nogui"])

    def test_command_on_more_lines(self):
        want = ["java", "-Xms6G", "-Xmx6G", "-XX:+UseG1GC", "-jar", "server.jar", "nogui"]
        self.assertEqual(self.command("@echo off\r\nrem nota ^\r\njava -Xms6G -Xmx6G ^\r\n  -XX:+UseG1GC ^\r\n"
                                      "-jar server.jar nogui\r\npause\r\n"), want)
        self.assertEqual(self.command("#!/bin/sh\n# nota \\\njava -Xms6G -Xmx6G \\\n  -XX:+UseG1GC \\\n"
                                      "  -jar server.jar nogui\n", "run.sh"), want)

    def _set_ram(self, text, gb, aikar=False):
        path = self.write("run.bat", text)
        self.m.config.update({"server_run_bat": path, "server_command": ""})
        self.m._host_ram_gb = lambda: 32
        p = mock.patch.object(self.m, "_find_run_bat", return_value=path)
        p.start()
        self.addCleanup(p.stop)
        self.assertEqual(self.m.save_jvm_tuning(gb, aikar)["status"], "success")
        cmd = self.m.get_launch_command()
        self.assertEqual([a for a in cmd if a.startswith("-Xmx")][-1], f"-Xmx{gb}G")
        self.assertLess(max(i for i, a in enumerate(cmd) if a.startswith("-Xmx")), cmd.index("-jar"))
        self.assertEqual(self.m.get_jvm_tuning()["ram_gb"], gb)
        return cmd

    def test_ram_wins_over_variable(self):
        bat = "set OPTS=-Xms2G -Xmx2G\r\njava %OPTS% -jar server.jar nogui\r\n"
        self._set_ram(bat, 5)
        self._set_ram(bat, 5, aikar=True)
        self.assertEqual(self._set_ram(self.read("run.bat"), 7).count("-Xmx5G"), 0)   # due volte: niente doppioni

    def test_panel_shows_the_xmx_java_uses(self):
        self.write("run.bat", "x")
        with mock.patch.object(self.m, "get_launch_command", return_value=["java", "-Xmx5G", "-Xmx2G", "-jar", "s.jar"]):
            self.assertEqual(self.m._read_xmx_gb(), 2.0)

    def test_ram_with_command_on_more_lines(self):
        cmd = self._set_ram("@echo off\r\njava ^\r\n -Xms2G -Xmx2G ^\r\n -jar server.jar nogui\r\npause\r\n", 5)
        self.assertEqual(cmd, ["java", "-Xms5G", "-Xmx5G", "-jar", "server.jar", "nogui"])
        self.assertTrue(self.read("run.bat").rstrip().endswith(b"pause"))


class PendingPvpTest(_Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        for p in (mock.patch.object(sm.ServerManager, "_start_log_tailing"),
                  mock.patch.object(sm.ServerManager, "_monitor_attached_proc"),
                  mock.patch.object(sm.ServerManager, "_mc_version_tuple",
                                    lambda s: (1, 21, 10) if s.server_info.get("version") else None),
                  mock.patch.object(sm.ServerManager, "send_command",
                                    lambda s, c: self.sent.append(c) or {"status": "success"}),
                  mock.patch.object(sm.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)
        self.m.config["pvp_by_server"] = {self.m._pvp_key(): {"value": "false", "pending": True}}

    def ping(self, proc=None, version="1.21.10"):
        with mock.patch.object(sm, "query_server_status",
                               return_value={"online": True, "version": version, "players_online": 0}), \
                mock.patch.object(self.m, "_find_running_minecraft_proc", return_value=proc):
            self.m._background_slp_query(25565)
        REAL_SLEEP(0.05)

    def test_applied_to_server_started_outside(self):
        self.m.state = "STOPPED"
        self.ping(fake_psproc())
        self.assertEqual(self.m.state, "ONLINE")
        self.assertEqual(self.sent, ["gamerule pvp false"])
        self.assertFalse(self.m.pvp_choice()["pending"])
        self.ping(fake_psproc())
        self.assertEqual(len(self.sent), 1)

    def test_applied_when_version_is_known(self):
        self.m._attach_running_process(fake_psproc())   # programma aperto a server già acceso
        self.ping(version="")
        self.assertEqual(self.sent, [])
        self.ping()
        self.assertEqual(self.sent, ["gamerule pvp false"])

    def test_once_with_done_line_and_ping(self):
        self.m.state, self.m.process = "STARTING", mock.Mock(poll=lambda: None)
        self.m.server_info["version"] = "1.21.10"
        self.m._parse_log_line('[12:00:00] [Server thread/INFO]: Done (3.2s)! For help, type "help"')
        self.ping()
        self.assertEqual(self.sent, ["gamerule pvp false"])

    def test_failed_command_is_not_repeated_every_ping(self):
        with mock.patch.object(self.m, "send_command", side_effect=lambda c: self.sent.append(c) or {"status": "error"}):
            for _ in range(4):
                self.ping(fake_psproc())
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.m.pvp_choice()["pending"])


class ExitCodeTest(_Base):
    def _exit(self, lines, code):
        m = self.m
        m.crash_history.clear()
        m._mc_stop_seen = m._mc_crash_seen = m._mc_stop_asked = False
        m.state, m.intentional_stop, m.auto_restart_on_crash = "ONLINE", False, True
        m.process = mock.Mock(wait=lambda: code)
        m.stdout_thread = threading.Thread(target=lambda: (REAL_SLEEP(0.1), [m._parse_log_line(x) for x in lines]))
        m.stdout_thread.start()
        with mock.patch.object(m, "_crash_auto_restart_worker") as restart:
            m._monitor_exit()
            REAL_SLEEP(0.05)
        return m.state, restart.called

    def test_wanted_stop_with_error_code_is_not_a_crash(self):
        self.assertEqual(self._exit(["[12:00:00] [Server thread/INFO]: Stopping the server"], 1), ("STOPPED", False))
        self.assertEqual(self.pushes, [])

    def test_real_crash_after_panel_start(self):
        self.assertEqual(self._exit([], 1), ("CRASHED", True))
        self.assertEqual(self._exit(["[12:00:00] [Server thread/INFO]: Stopping server"], 1), ("CRASHED", True))
        self.assertEqual(self._exit(["[12:00:00] [Server thread/INFO]: <Bob> Stopping the server"], 1), ("CRASHED", True))


class CrashCountdownTest(_Base):
    def setUp(self):
        super().setUp()
        self.m.crash_retry_delay = 3
        self.m.auto_restart_on_crash = True
        self.m.state = "CRASHED"
        self.m.start_server = mock.Mock()

    def _run_until(self, action):
        """Conto alla rovescia vero, con action() al posto della prima attesa di un secondo."""
        calls = []
        with mock.patch.object(sm.time, "sleep", side_effect=lambda s: calls.append(s) or
                               (action() if len(calls) == 1 else None)):
            self.m._crash_auto_restart_worker()
        return calls

    def test_restart_after_countdown(self):
        self.assertEqual(len(self._run_until(lambda: self.assertEqual(self.m.crash_countdown, 3))), 3)
        self.m.start_server.assert_called_once()
        self.assertEqual(self.m.crash_countdown, 0)

    def test_kill_cancels_and_clears_banner(self):
        res = []
        self._run_until(lambda: res.append(self.m.stop_server(force=True)))
        self.assertEqual(res[0], {"status": "success", "message": "Riavvio annullato: il server resta spento."})
        self.m.start_server.assert_not_called()
        self.assertEqual((self.m.state, self.m.crash_countdown), ("STOPPED", 0))
        self.assertEqual(self.m.stop_server(force=True)["status"], "error")   # già spento, niente da annullare

    def test_switch_off_during_countdown(self):
        self._run_until(lambda: self.m.toggle_auto_restart_crash(False))
        self.m.start_server.assert_not_called()
        self.assertEqual(self.m.crash_countdown, 0)


class ForceStopTest(_Base):
    def test_players_cleared_for_attached_server(self):
        m = self.m
        m.psutil_proc, m.state = fake_psproc(), "ONLINE"
        m.server_info["online"] = True
        m.players["Bob"] = {"name": "Bob", "joined_at": time.time(), "joined_str": "12:00:00"}
        self.assertEqual(m.stop_server(force=True)["status"], "success")
        self.assertEqual((m.players, m.server_info["online"]), ({}, False))


class RestartTimerTest(_Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.stops = []
        m = self.m
        m.send_command = lambda c: self.sent.append(c) or {"status": "success"}
        m._record_metrics_snapshot = lambda: None
        m._background_slp_query = lambda port: None
        m._graceful_stop_worker = lambda reason: self.stops.append(reason)
        m.eco_mode_enabled = m.anti_lag_enabled = False
        m.state, m.scheduled_enabled = "ONLINE", True

    def _loop(self, turn_seconds, turns):
        """Ciclo vero con un orologio finto: il lavoro di ogni giro dura turn_seconds."""
        clock = [1000.0]
        work = iter(turn_seconds if isinstance(turn_seconds, list) else [turn_seconds] * turns)
        step = sm.ServerManager._ticker_step

        def tick(state):
            step(self.m, state)
            try:
                clock[0] += next(work)
            except StopIteration:
                self.m.running = False
        self.m._ticker_step = tick
        self.m.running = True
        # Orologio finto solo per questo thread: quelli avviati da altri test lo facevano avanzare di ore
        me, real_monotonic, real_sleep = threading.get_ident(), time.monotonic, time.sleep

        def monotonic():
            return clock[0] if threading.get_ident() == me else real_monotonic()

        def sleep(s):
            if threading.get_ident() == me:
                clock[0] += s
            else:
                real_sleep(s)
        with mock.patch.object(sm.time, "monotonic", monotonic), mock.patch.object(sm.time, "sleep", sleep):
            REAL_LOOP(self.m)
        return clock[0] - 1000.0

    def test_counts_real_seconds(self):
        for work in (0.0, 0.07, 0.4, 1.2):
            self.m.scheduled_remaining_seconds = 5000
            real = self._loop(work, 300)
            self.assertAlmostEqual(5000 - self.m.scheduled_remaining_seconds, real, delta=2.5, msg=str(work))

    def test_each_warning_once_with_slow_turns(self):
        self.m.scheduled_remaining_seconds = 910
        self._loop(1.2, 545)
        for text in ("tra 15 minuti", "tra 10 minuti", "tra 5 minuti", "tra 2 minuti", "tra 60 secondi", "tra 30 secondi"):
            self.assertEqual(sum(text in c for c in self.sent), 1, text)
        self.assertEqual(len(self.stops), 1)

    def test_pc_sleep_does_not_restart_at_once(self):
        self.m.scheduled_remaining_seconds = 200
        self._loop([0.0, 3600.0, 0.0, 0.0], 0)
        self.assertEqual(self.stops, [])
        self.assertGreater(self.m.scheduled_remaining_seconds, 180)

    def test_short_interval_skips_passed_warnings(self):
        self.m.scheduled_remaining_seconds = 600   # riavvio ogni 10 minuti: "15 minuti" non va mandato
        self.m._ticker_step({"query_counter": 0})
        self.assertEqual(self.sent, [])


class PropertiesEncodingTest(_Base):
    MOTD = "motd=Città è più"

    def test_windows_encoding_kept(self):
        raw = (self.MOTD + "\r\nmax-players=5\r\n").encode("cp1252")
        self.write("server.properties", raw)
        self.assertEqual(self.m.get_server_properties()["motd"], "Città è più")
        self.assertEqual(self.m.save_server_properties({"max-players": 9})["status"], "success")
        self.assertTrue(self.m.ensure_rcon_enabled())
        self.assertEqual(self.m.set_server_port(25570)["status"], "success")
        out = self.read("server.properties")
        self.assertIn(self.MOTD.encode("cp1252"), out)
        self.assertIn(b"max-players=9", out)
        self.assertIn(b"server-port=25570", out)
        # Un carattere che la codifica di Windows non ha: il file passa intero a UTF-8
        self.m.save_server_properties({"level-name": "日本"})
        self.assertIn(self.MOTD.encode("utf-8"), self.read("server.properties"))

    def test_ram_inside_a_variable_with_jar_is_refused(self):
        """Il file diventava -Xms5G ... -Xmx2G (Java non parte) e il pannello diceva "riuscito"."""
        raw = b"set ARGS=-Xmx2G -jar server.jar\r\njava %ARGS% nogui\r\n"
        self.write("run.bat", raw)
        with mock.patch.object(self.m, "_find_run_bat", return_value=os.path.join(self.srv, "run.bat")):
            res = self.m.save_jvm_tuning(5, False)
        self.assertEqual((res["status"], res["message"]), ("error", sm.RAM_IN_VARIABLE_MSG))
        self.assertEqual(self.read("run.bat"), raw)

    def test_java_options_file_keeps_accents(self):
        opt = "-Dcartella=C:\\Users\\Niccolò".encode("cp850")
        self.write("user_jvm_args.txt", b"-Xmx4G\r\n" + opt + b"\r\n")
        with mock.patch.object(self.m, "_uses_jvm_args_file", return_value=True):
            self.assertEqual(self.m.save_jvm_tuning(2, False)["status"], "success")
        out = self.read("user_jvm_args.txt")
        self.assertIn(opt, out)
        self.assertIn(b"-Xmx2G", out)

    def test_unknown_bytes_survive(self):
        self.write("server.properties", b"motd=f\x81r\nmax-players=5")
        self.assertEqual(self.m.get_server_properties()["max-players"], "5")
        self.assertEqual(self.m.save_server_properties({"max-players": 9, "white-list": "true"})["status"], "success")
        self.assertTrue(self.m.write_port_to_properties(self.srv, 25570))
        self.assertEqual(self.read("server.properties").splitlines(),
                         [b"motd=f\x81r", b"max-players=9", b"white-list=true", b"server-port=25570"])


class UpnpTest(unittest.TestCase):
    def test_port_closed_when_router_refuses(self):
        m = upnp_manager.UPnPManager()
        m.external_ip = "81.0.0.1"
        works, tried = [True], []

        def fake_open(port, **k):
            tried.append(port)
            if not works[0]:
                return {"success": False, "upnp_error": 501, "message": "rifiutato"}
            if port < 32768:
                return {"success": False, "upnp_error": 718, "message": "718"}
            m.mapped_ports.add(port)
            return {"success": True}
        m.open_port = fake_open
        m.open_minecraft_port(25565)
        self.assertTrue(m.get_status(25565)["active"])
        works[0] = False
        m.open_minecraft_port(25565)
        st = m.get_status(25565)
        self.assertEqual((st["active"], st["display_address"], m.is_mapped), (False, None, False))
        works[0] = True
        tried.clear()
        m.open_minecraft_port(25565)
        self.assertEqual(tried, [32769])   # stessa porta esterna di prima: l'indirizzo non cambia
        self.assertTrue(m.get_status(25565)["active"])

    def test_router_ip_without_port(self):
        xml = (b"<root><service><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>"
               b"<controlURL>/ctl</controlURL></service></root>")
        for loc in ("http://192.168.1.1/desc.xml", "http://192.168.1.1:5000/desc.xml"):
            m = upnp_manager.UPnPManager()
            sock = mock.Mock()
            sock.recvfrom.side_effect = [(f"HTTP/1.1 200 OK\r\nST: InternetGatewayDevice\r\nLOCATION: {loc}\r\n\r\n".encode(),
                                          ("192.168.1.1", 1900)), upnp_manager.socket.timeout()]
            with mock.patch.object(upnp_manager.socket, "socket", return_value=sock), \
                    mock.patch.object(m, "_get_local_ip_for_target", return_value="127.0.0.1"), \
                    mock.patch.object(upnp_manager.urllib.request, "urlopen", return_value=io.BytesIO(xml)):
                self.assertTrue(m.discover_gateway())
            self.assertEqual(m.router_ip, "192.168.1.1")


if __name__ == "__main__":
    unittest.main()
