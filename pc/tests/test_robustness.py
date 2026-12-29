"""Test di robustezza: file che non restano mai a metà, configurazione recuperata dopo un salvataggio interrotto,
timer che sopravvive agli errori, copie precedenti dei backup, ripristino che mette da parte il mondo di prima,
token di accesso che scadono. Lavorano solo in cartelle temporanee.

Avvio a mano:  python -m unittest tests.test_robustness -v
"""
import ast
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from typing import Dict, Optional
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import platform_utils  # noqa: E402
from platform_utils import read_json_with_backup, write_json_atomic, write_text_atomic  # noqa: E402


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class AtomicWriteTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "config.json")

    def test_no_tmp_left_and_backup_is_previous_version(self):
        write_json_atomic(self.path, {"v": 1}, keep_backup=True)
        write_json_atomic(self.path, {"v": 2}, keep_backup=True)
        self.assertEqual(json.loads(_read(self.path)), {"v": 2})
        self.assertEqual(json.loads(_read(self.path + ".bak")), {"v": 1})
        self.assertFalse(os.path.exists(self.path + ".tmp"))

    def test_broken_file_never_replaces_good_backup(self):
        write_json_atomic(self.path, {"pin": "987654"}, keep_backup=True)
        write_json_atomic(self.path, {"pin": "987654", "x": 1}, keep_backup=True)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"pin": "98')  # salvataggio interrotto
        write_json_atomic(self.path, {"pin": "1234"}, keep_backup=True)
        self.assertEqual(json.loads(_read(self.path + ".bak"))["pin"], "987654")

    def test_failed_write_keeps_old_file(self):
        write_text_atomic(self.path, "vecchio")
        with mock.patch.object(platform_utils.os, "replace", side_effect=OSError("disco pieno")):
            with self.assertRaises(OSError):
                write_text_atomic(self.path, "nuovo")
        self.assertEqual(_read(self.path), "vecchio")

    def test_file_kept_open_is_written_in_place(self):
        # Paper acceso tiene aperto server.properties: lo scambio non riesce mai, la scrittura sì
        write_text_atomic(self.path, "vecchio")
        with mock.patch.object(platform_utils.os, "replace", side_effect=PermissionError("in uso")), \
                mock.patch.object(platform_utils.time, "sleep"):
            write_text_atomic(self.path, "nuovo")
        self.assertEqual(_read(self.path), "nuovo")
        self.assertFalse(os.path.exists(self.path + ".tmp"))

    def test_read_broken_json_uses_backup_and_keeps_copy(self):
        write_json_atomic(self.path, {"pin": "987654"}, keep_backup=True)
        write_json_atomic(self.path, {"pin": "987654"}, keep_backup=True)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"pin": "98')
        self.assertEqual(read_json_with_backup(self.path), {"pin": "987654"})
        self.assertEqual(_read(self.path + ".corrotto"), '{"pin": "98')

    def test_first_good_read_creates_backup(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"pin": "987654"}, f)
        read_json_with_backup(self.path)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{")
        self.assertEqual(read_json_with_backup(self.path), {"pin": "987654"})

    def test_read_broken_json_without_backup_raises(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{")
        with self.assertRaises(ValueError):
            read_json_with_backup(self.path)
        self.assertTrue(os.path.isfile(self.path + ".corrotto"))


class ServerManagerRobustnessTest(unittest.TestCase):
    """Il gestore del server con un config.json scritto a metà e con valori sbagliati."""

    @classmethod
    def setUpClass(cls):
        import server_manager
        cls.sm = server_manager

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "config.json")
        self.managers = []

    def tearDown(self):
        for m in self.managers:
            m.running = False

    def _manager(self):
        m = self.sm.ServerManager(config_path=self.path)
        self.managers.append(m)
        return m

    def test_truncated_config_recovered_from_backup(self):
        orig = {"server_dir": "", "admin_pin": "987654", "push_topic": "mc_server_abcdef0123456789",
                "push_secret": "x" * 64, "remote_external_port": 32770}
        write_json_atomic(self.path, orig, keep_backup=True)
        write_json_atomic(self.path, orig, keep_backup=True)
        text = json.dumps(orig, indent=2)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text[: len(text) // 2])
        m = self._manager()
        for k in ("admin_pin", "push_topic", "push_secret", "remote_external_port"):
            self.assertEqual(m.config.get(k), orig[k], k)
        self.assertTrue(os.path.isfile(self.path + ".corrotto"))

    def test_ticker_survives_errors_and_bad_port(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"server_port": "", "push_secret": "y" * 64, "push_topic": "mc_server_0011223344556677"}, f)
        m = self._manager()
        self.assertEqual(m.get_server_port(), 25565)
        calls = []

        def boom(state: Dict[str, int]):
            calls.append(1)
            raise RuntimeError("errore di prova")
        m._ticker_step = boom
        time.sleep(3.5)
        self.assertTrue(m.ticker_thread.is_alive())
        self.assertGreaterEqual(len(calls), 2)
        # Lo stesso errore ripetuto ogni secondo finisce nel log una volta sola
        self.assertEqual(sum("errore di prova" in l for l in m.log_buffer), 1)

    def test_config_file_paths_stay_inside_server_dir(self):
        base = os.path.join(self.dir, "Server")
        os.makedirs(base)
        os.makedirs(os.path.join(self.dir, "Server2"))
        inside = self.sm.ServerManager._inside_dir
        self.assertTrue(inside(base, os.path.join(base, "config", "a.toml")))
        self.assertFalse(inside(base, os.path.join(self.dir, "Server2", "a.toml")))  # stesso inizio del nome
        self.assertFalse(inside("", os.path.join(base, "a")))
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"server_dir": base, "push_secret": "z" * 64, "push_topic": "mc_server_0011223344556677"}, f)
        m = self._manager()
        res = m.save_config_file(os.path.join("..", "Server2", "x.txt"), "ciao")
        self.assertEqual(res["status"], "error")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "Server2", "x.txt")))

    def test_disk_space_of_server_disk_never_invented(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"server_dir": self.dir, "push_secret": "z" * 64, "push_topic": "mc_server_0011223344556677"}, f)
        m = self._manager()
        m._cached_disk_tuple = None
        m._record_metrics_snapshot()
        free, total, _pct = m._cached_disk_tuple
        real = shutil.disk_usage(self.dir)
        self.assertAlmostEqual(total, round(real.total / (1024 ** 3), 1), delta=0.2)
        self.assertNotEqual((free, total), (100.0, 500.0))


class InstanceConfigSyncTest(unittest.TestCase):
    """Cambiare server con il pannello acceso salva config.json dal gestore (un solo punto che lo scrive)."""

    def test_switch_instance_saves_through_manager(self):
        import instance_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        inst_file = os.path.join(d, "instances.json")
        cfg_file = os.path.join(d, "config.json")
        a, b = os.path.join(d, "A"), os.path.join(d, "B")
        os.makedirs(a)
        os.makedirs(b)
        with open(inst_file, "w", encoding="utf-8") as f:
            json.dump([{"id": "a", "server_dir": a, "is_active": True},
                       {"id": "b", "server_dir": b, "server_port": 30000, "is_active": False}], f)
        with open(cfg_file, "w", encoding="utf-8") as f:
            f.write("{rotto")

        class FakeManager:
            state = "STOPPED"
            config = {"admin_pin": "987654", "push_secret": "s" * 64, "server_dir": a}
            saved = 0

            def save_config(self):
                FakeManager.saved += 1
        m = FakeManager()
        with mock.patch.object(instance_manager, "INSTANCES_FILE", inst_file), \
                mock.patch.object(instance_manager, "CONFIG_FILE", cfg_file):
            res = instance_manager.switch_instance("b", manager=m)
        self.assertNotEqual(res.get("success"), False, res)
        self.assertEqual(FakeManager.saved, 1)
        self.assertEqual(m.config["server_dir"], b)
        self.assertEqual(m.config["admin_pin"], "987654")  # niente perso anche con config.json illeggibile

    def test_no_switch_or_config_change_while_server_starts_or_stops(self):
        import instance_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        inst_file, cfg_file = os.path.join(d, "instances.json"), os.path.join(d, "config.json")
        a, b = os.path.join(d, "A"), os.path.join(d, "B")
        with open(inst_file, "w", encoding="utf-8") as f:
            json.dump([{"id": "a", "name": "A", "server_dir": a, "server_port": 25565, "is_active": True},
                       {"id": "b", "name": "B", "server_dir": b, "is_active": False}], f)

        class FakeManager:
            config = {"server_dir": a}

            def save_config(self):
                pass
        m = FakeManager()
        with mock.patch.object(instance_manager, "INSTANCES_FILE", inst_file), \
                mock.patch.object(instance_manager, "CONFIG_FILE", cfg_file):
            for st in ("STARTING", "STOPPING", "RESTARTING", "ONLINE"):
                m.state = st
                self.assertFalse(instance_manager.switch_instance("b", manager=m)["success"], st)
                self.assertFalse(instance_manager.update_instance("a", {"server_port": 25570}, manager=m)["success"], st)
            # Il nome si può cambiare anche a server acceso
            self.assertTrue(instance_manager.update_instance("a", {"name": "Nuovo"}, manager=m)["success"])
            for st in ("STOPPED", "CRASHED"):
                m.state = st
                self.assertTrue(instance_manager.switch_instance("b", manager=m)["success"], st)

    def test_first_created_server_is_listed_once(self):
        # Primo server creato: config.json ha già la cartella, instances.json non c'è ancora
        import instance_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        inst_file, cfg_file, srv = os.path.join(d, "instances.json"), os.path.join(d, "config.json"), os.path.join(d, "S")
        os.makedirs(srv)
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump({"server_dir": srv, "server_port": 25591}, f)
        with mock.patch.object(instance_manager, "INSTANCES_FILE", inst_file), \
                mock.patch.object(instance_manager, "CONFIG_FILE", cfg_file), \
                mock.patch.object(instance_manager, "switch_instance"):
            res = instance_manager.add_instance("Server Vanilla 1.21.11", srv, server_port=25591,
                                                server_type="vanilla", mc_version="1.21.11", set_active=True)
            items = instance_manager.load_instances_data()
        self.assertTrue(res["success"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "Server Vanilla 1.21.11")
        self.assertTrue(items[0]["is_active"])


class BackupRotationAndRestoreTest(unittest.TestCase):
    def setUp(self):
        import backup_manager
        self.bm_mod = backup_manager
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.server = os.path.join(self.dir, "Mondo")
        self.desktop = os.path.join(self.dir, "Desktop")
        os.makedirs(os.path.join(self.server, "world"))
        os.makedirs(self.desktop)
        self.bm = backup_manager.BackupManager(self.server, self.desktop)

    def _write(self, rel, text):
        p = os.path.join(self.server, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)

    def _wait(self):
        for _ in range(200):
            if not self.bm.is_running:
                return
            time.sleep(0.05)
        self.fail("operazione non finita")

    def _backup(self, stamp):
        res = self.bm.start_backup(is_server_stopped=True)
        self.assertEqual(res.get("status"), "success", res)
        self._wait()
        self.assertFalse(self.bm.progress.get("error"), self.bm.progress)
        # Data diversa per ogni backup (il nome della copia precedente usa la data del file)
        os.utime(self.bm.target_path, (stamp, stamp))

    def test_keeps_last_backup_plus_two_previous(self):
        base = time.time() - 10 * 86400
        for i in range(5):
            self._write("world/level.dat", f"versione {i}")
            self._backup(base + i * 3600)
        old = self.bm.old_copies(self.bm.target_path)
        self.assertEqual(len(old), self.bm_mod.KEEP_OLD_BACKUPS)
        listed = self.bm.list_available_backups()
        self.assertEqual(listed[0]["id"], "desktop")  # l'ultimo backup resta in cima con l'id di sempre
        self.assertEqual(len(listed), 1 + self.bm_mod.KEEP_OLD_BACKUPS)

    def test_make_room_removes_oldest_copies_first(self):
        base = time.time() - 10 * 86400
        for i in range(3):
            self._write("world/level.dat", f"versione {i}")
            self._backup(base + i * 3600)
        old = self.bm.old_copies(self.bm.target_path)
        free = {"n": 0}

        def fake_usage(_p):
            return mock.Mock(free=free["n"])

        def fake_remove(p):
            os.unlink(p)
            free["n"] += 10  # ogni copia tolta libera spazio
        with mock.patch.object(self.bm_mod.shutil, "disk_usage", fake_usage), \
                mock.patch.object(self.bm_mod.os, "remove", fake_remove):
            self.bm._make_room(10)
        self.assertFalse(os.path.exists(old[-1]))   # la più vecchia tolta
        self.assertTrue(os.path.exists(old[0]))     # la più recente rimasta
        self.assertTrue(os.path.exists(self.bm.target_path))

    def test_no_copy_removed_when_space_is_not_enough_anyway(self):
        for i in range(2):
            self._write("world/level.dat", f"versione {i}")
            self._backup(time.time() - 86400 + i * 3600)
        with mock.patch.object(self.bm_mod.shutil, "disk_usage", lambda _p: mock.Mock(free=0)):
            self.bm._make_room(10 ** 12)                # spazio che non basta mai
        self.assertTrue(os.path.exists(self.bm.target_path))
        # Prima si cancellavano le copie vecchie e il backup nuovo falliva lo stesso
        self.assertEqual(len(self.bm.old_copies(self.bm.target_path)), 1)

    def test_disk_full_keeps_last_backup_and_says_so(self):
        self._write("world/level.dat", "buono")
        self._backup(time.time() - 3600)
        with open(self.bm.target_path, "rb") as f:
            good = f.read()
        import errno
        full = OSError(errno.ENOSPC, "No space left on device")
        self.assertTrue(self.bm_mod._is_disk_full(full))
        with mock.patch.object(self.bm_mod.zipfile.ZipFile, "close", side_effect=full):
            self.bm.start_backup(is_server_stopped=True)
            while self.bm.is_running:
                time.sleep(0.05)
        self.assertEqual(self.bm.progress["error"], self.bm_mod.DISK_FULL_MSG)
        with open(self.bm.target_path, "rb") as f:
            self.assertEqual(f.read(), good)

    def test_restore_sets_current_world_aside(self):
        self._write("world/level.dat", "mondo del backup")
        self._backup(time.time() - 3600)
        self._write("world/level.dat", "mondo di adesso")
        self._write("world/nuovo.dat", "creato dopo il backup")
        res = self.bm.start_restore(is_server_stopped=True, source_path="desktop", confirm_other_server=True)
        self.assertEqual(res.get("status"), "success", res)
        self._wait()
        self.assertFalse(self.bm.progress.get("error"), self.bm.progress)
        self.assertEqual(_read(os.path.join(self.server, "world", "level.dat")), "mondo del backup")
        self.assertFalse(os.path.exists(os.path.join(self.server, "world", "nuovo.dat")))
        safety = self.server + self.bm_mod.RESTORE_SAFETY_SUFFIX
        self.assertEqual(_read(os.path.join(safety, "world", "level.dat")), "mondo di adesso")
        self.assertTrue(os.path.isfile(os.path.join(safety, "world", "nuovo.dat")))

    def test_restore_refused_without_space_world_untouched(self):
        self._write("world/level.dat", "mondo del backup")
        self._backup(time.time() - 3600)
        self._write("world/level.dat", "mondo di adesso")
        with mock.patch.object(self.bm_mod.BackupManager, "_free_bytes", staticmethod(lambda p: 1000)):
            self.bm.start_restore(is_server_stopped=True, source_path="desktop", confirm_other_server=True)
            self._wait()
        self.assertIn("Spazio insufficiente", self.bm.progress.get("error") or "")
        self.assertEqual(_read(os.path.join(self.server, "world", "level.dat")), "mondo di adesso")

    def test_cancelled_restore_puts_world_back(self):
        for i in range(6):
            self._write(f"world/region/r.{i}.mca", f"regione {i} del backup")
        self._backup(time.time() - 3600)
        for i in range(6):
            self._write(f"world/region/r.{i}.mca", f"regione {i} di adesso")
        self._write("world/solo_adesso.dat", "nuovo")
        real_open = open
        count = {"n": 0}

        def cancel_midway(path, mode="r", *a, **k):
            if "w" in mode and str(path).endswith(".mca"):
                count["n"] += 1
                if count["n"] == 4:
                    self.bm.cancel_requested = True   # l'utente annulla a metà
            return real_open(path, mode, *a, **k)
        with mock.patch("builtins.open", cancel_midway):
            self.bm.start_restore(is_server_stopped=True, source_path="desktop", confirm_other_server=True)
            self._wait()
        self.assertEqual(self.bm.progress["status"], self.bm_mod.RESTORE_CANCELLED_MSG)
        for i in range(6):
            self.assertEqual(_read(os.path.join(self.server, "world", "region", f"r.{i}.mca")), f"regione {i} di adesso")
        self.assertEqual(_read(os.path.join(self.server, "world", "solo_adesso.dat")), "nuovo")

    def test_restore_still_running_while_world_is_put_back(self):
        """Durante la rimessa a posto del mondo il ripristino risulta ancora in corso: il server non si può avviare."""
        for i in range(6):
            self._write(f"world/region/r.{i}.mca", f"regione {i} del backup")
        self._backup(time.time() - 3600)
        for i in range(6):
            self._write(f"world/region/r.{i}.mca", f"regione {i} di adesso")
        real_open, real_replace = open, os.replace
        count = {"n": 0}
        running_during_rollback = []

        def cancel_midway(path, mode="r", *a, **k):
            if "w" in mode and str(path).endswith(".mca"):
                count["n"] += 1
                if count["n"] == 4:
                    self.bm.cancel_requested = True
            return real_open(path, mode, *a, **k)

        def watch_replace(src, dst, *a, **k):
            if self.bm.cancel_requested and "_prima_del_ripristino" in str(src):   # un file che torna al suo posto
                running_during_rollback.append(self.bm.is_running)
            return real_replace(src, dst, *a, **k)
        with mock.patch("builtins.open", cancel_midway), mock.patch("os.replace", watch_replace):
            self.bm.start_restore(is_server_stopped=True, source_path="desktop", confirm_other_server=True)
            self._wait()
        self.assertTrue(running_during_rollback)
        self.assertTrue(all(running_during_rollback))
        self.assertFalse(self.bm.is_running)

    def test_file_not_written_goes_back_in_place(self):
        self._write("world/level.dat", "mondo del backup")
        self._write("world/region.mca", "regione del backup")
        self._backup(time.time() - 3600)
        self._write("world/level.dat", "mondo di adesso")
        real_open = open

        def flaky_open(path, mode="r", *a, **k):
            if "w" in mode and str(path).endswith("level.dat"):
                raise PermissionError(13, "bloccato")
            return real_open(path, mode, *a, **k)
        with mock.patch("builtins.open", flaky_open):
            self.bm.start_restore(is_server_stopped=True, source_path="desktop", confirm_other_server=True)
            self._wait()
        # Il file non ripristinato resta quello di prima, non sparisce dal mondo
        self.assertEqual(_read(os.path.join(self.server, "world", "level.dat")), "mondo di adesso")
        self.assertEqual(_read(os.path.join(self.server, "world", "region.mca")), "regione del backup")


class TokenStoreTest(unittest.TestCase):
    """I token di accesso scadono se non usati e non crescono senza limite (classe letta da app.py senza avviarlo)."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "_TokenStore")
        ns = {"Dict": Dict, "Optional": Optional, "threading": threading, "time": time}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), ns)
        cls.Store = ns["_TokenStore"]

    def test_valid_then_expires_when_idle(self):
        s = self.Store()
        s.add("t1")
        self.assertIn("t1", s)
        self.assertNotIn("altro", s)
        s._last_used["t1"] -= self.Store.TOKEN_IDLE_DAYS * 86400 + 1
        self.assertNotIn("t1", s)

    def test_capped(self):
        s = self.Store()
        for i in range(self.Store.TOKEN_MAX + 20):
            s.add(f"t{i}")
        self.assertEqual(len(s), self.Store.TOKEN_MAX)
        self.assertIn(f"t{self.Store.TOKEN_MAX + 19}", s)

    def test_pin_change_revokes_other_devices(self):
        s = self.Store()
        for t in ("telefono", "pc_remoto", "chi_cambia"):
            s.add(t)
        s.revoke_all_except("chi_cambia")
        self.assertIn("chi_cambia", s)
        self.assertNotIn("telefono", s)
        self.assertNotIn("pc_remoto", s)
        s.revoke_all_except(None)      # cambio fatto dal PC stesso (senza token): fuori tutti
        self.assertEqual(len(s), 0)
        s.revoke_all_except("sconosciuto")
        self.assertNotIn("sconosciuto", s)

    def test_backup_restore_and_update_allowed_after_a_crash(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            src = f.read()
        tree = ast.parse(src)
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "server_fully_stopped")

        class P:
            def __init__(self, alive):
                self.alive = alive

            def poll(self):
                return None if self.alive else 0

        class M:
            process = psutil_proc = None
            state = "STOPPED"

            @staticmethod
            def _proc_alive(p):
                return p.alive
        ns = {"manager": M}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), ns)
        stopped = ns["server_fully_stopped"]
        for st, expected in (("STOPPED", True), ("CRASHED", True), ("ONLINE", False), ("STARTING", False),
                             ("STOPPING", False), ("RESTARTING", False)):
            M.state = st
            self.assertEqual(stopped(), expected, st)
        M.state, M.process = "CRASHED", P(True)       # processo ancora acceso: niente backup
        self.assertFalse(stopped())
        M.process, M.psutil_proc = None, P(True)
        self.assertFalse(stopped())
        M.psutil_proc = P(False)
        self.assertTrue(stopped())
        self.assertNotIn('is_stopped = (manager.state', src)
        self.assertNotIn('if manager.state != "STOPPED"', src)

    def test_list_file_errors_reported_when_server_is_off(self):
        with open(os.path.join(ROOT, "routes", "players.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        routes = {n.name: ast.unparse(n) for n in tree.body if isinstance(n, ast.FunctionDef)}
        for name in ("api_whitelist_add", "api_whitelist_remove", "api_ban_player", "api_unban_player"):
            self.assertIn("_file_error(", routes[name], name)
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_file_error")

        class HTTPException(Exception):
            def __init__(self, status_code, detail=""):
                super().__init__(detail)
                self.status_code = status_code

        class M:
            state = "STOPPED"
        ns = {"HTTPException": HTTPException, "manager": M, "LIST_FILE_ERROR_MSG": "{0}"}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "players.py", "exec"), ns)
        with self.assertRaises(HTTPException):
            ns["_file_error"]("whitelist.json")
        M.state = "ONLINE"
        ns["_file_error"]("whitelist.json")   # a server acceso ci pensa il comando: nessun errore

    def test_whitelist_and_ban_refused_while_server_starts_or_stops(self):
        with open(os.path.join(ROOT, "routes", "players.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        routes = {n.name: ast.unparse(n) for n in tree.body if isinstance(n, ast.FunctionDef) and n.decorator_list}
        for name in ("api_whitelist_toggle", "api_whitelist_add", "api_whitelist_remove", "api_ban_player",
                     "api_unban_player"):
            self.assertIn("_refuse_while_changing()", routes[name], name)

    def test_update_config_revokes_tokens_when_pin_changes(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            src = f.read()
        body = src[src.index("def update_config("):src.index("manager.save_config(current)", src.index("def update_config("))
                   + 300]
        self.assertIn("valid_auth_tokens.revoke_all_except(", body)
        self.assertIn("_close_revoked_websockets()", body)


class RequirementsLockTest(unittest.TestCase):
    def test_lock_pins_every_requirement(self):
        def names(fname):
            with open(os.path.join(ROOT, fname), encoding="utf-8") as f:
                rows = [l.split("#")[0].strip() for l in f]
            return {r.split("=")[0].split("<")[0].split(">")[0].strip().lower().replace("_", "-") for r in rows if r}
        with open(os.path.join(ROOT, "requirements-lock.txt"), encoding="utf-8") as f:
            for l in f:
                l = l.split("#")[0].strip()
                if l:
                    self.assertRegex(l, r"^[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*$")
        self.assertLessEqual(names("requirements.txt"), names("requirements-lock.txt"))
        with open(os.path.join(ROOT, "build_runtime.py"), encoding="utf-8") as f:
            self.assertIn("requirements-lock.txt", f.read())


class _FileServer:
    """Piccolo server HTTP locale per provare i download (nessuna richiesta esce dal PC)."""

    def __init__(self, files: Dict[str, bytes], lie_length: bool = False):
        import http.server

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = files.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body) * (2 if lie_length else 1)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _jar_bytes() -> bytes:
    import io as _io
    import zipfile
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
    return buf.getvalue()


class DownloadFileTest(unittest.TestCase):
    def setUp(self):
        import hashlib
        self.jar = _jar_bytes()
        self.sha1 = hashlib.sha1(self.jar).hexdigest()
        self.srv = _FileServer({"/a.jar": self.jar, "/err.jar": b"<html>errore</html>"})
        self.addCleanup(self.srv.close)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_good_download_with_hash(self):
        dest = os.path.join(self.dir, "server.jar")
        platform_utils.download_file(self.srv.url + "/a.jar", dest, "test", hashes={"sha1": self.sha1})
        self.assertEqual(open(dest, "rb").read(), self.jar)
        self.assertFalse(os.path.exists(dest + ".part"))

    def test_wrong_hash_leaves_no_file_and_keeps_old(self):
        dest = os.path.join(self.dir, "server.jar")
        with open(dest, "wb") as f:
            f.write(b"vecchio")
        with self.assertRaises(IOError):
            platform_utils.download_file(self.srv.url + "/a.jar", dest, "test", hashes={"sha1": "0" * 40})
        self.assertEqual(open(dest, "rb").read(), b"vecchio")
        self.assertFalse(os.path.exists(dest + ".part"))

    def test_error_page_instead_of_jar_rejected(self):
        dest = os.path.join(self.dir, "mod.jar")
        with self.assertRaises(IOError):
            platform_utils.download_file(self.srv.url + "/err.jar", dest, "test")
        self.assertFalse(os.path.exists(dest))

    def test_truncated_download_rejected(self):
        srv = _FileServer({"/a.jar": self.jar}, lie_length=True)
        self.addCleanup(srv.close)
        dest = os.path.join(self.dir, "server.jar")
        with self.assertRaises(Exception):
            platform_utils.download_file(srv.url + "/a.jar", dest, "test", timeout=3)
        self.assertFalse(os.path.exists(dest))


class ConsoleReaderTest(unittest.TestCase):
    """Un errore nell'elaborare una riga non deve fermare la lettura della console (Minecraft si bloccherebbe)."""

    def test_reader_keeps_reading_after_errors(self):
        import io as _io
        import server_manager
        lines = [f"riga {i}\n" for i in range(50)]
        proc = mock.Mock()
        proc.stdout = _io.StringIO("".join(lines))
        fake = types_ns(process=proc, add_log=lambda l: None, _RE_ANSI=server_manager.ServerManager._RE_ANSI)
        seen = []

        def parse(l):
            seen.append(l)
            if l.endswith("3"):
                raise ValueError("riga strana")
        fake._parse_log_line = parse
        server_manager.ServerManager._read_stdout(fake)
        self.assertEqual(len(seen), 50)


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


class ServerInstallerTest(unittest.TestCase):
    def setUp(self):
        import server_installer
        self.si = server_installer
        self.inst = server_installer.ForgeServerInstaller(config_path=os.path.join(tempfile.mkdtemp(), "c.json"))

    def test_fallback_vanilla_urls_are_all_different(self):
        urls = [v["url"] for v in self.si.FALLBACK_VANILLA_VERSIONS]
        self.assertEqual(len(urls), len(set(urls)), "due versioni puntano allo stesso server.jar")

    def test_required_java_rules_without_mojang(self):
        with mock.patch.object(self.inst, "_mojang_version_info", return_value=None):
            self.assertEqual(self.inst.required_java("26.3"), 25)
            self.assertEqual(self.inst.required_java("1.21.1"), 21)
            self.assertEqual(self.inst.required_java("1.20.4"), 17)
            self.assertEqual(self.inst.required_java("1.20.1"), 17)
            self.assertEqual(self.inst.required_java("1.16.5"), 8)
        with mock.patch.object(self.inst, "_mojang_version_info", return_value={"java": 23}):
            self.assertEqual(self.inst.required_java("x"), 23)

    def test_java_major_parsing(self):
        for out, major in (('openjdk version "21.0.11" 2026-04-21 LTS', 21), ('java version "1.8.0_401"', 8),
                           ('openjdk version "25" 2025-09-16', 25)):
            res = mock.Mock(stderr=out, stdout="")
            with mock.patch.object(self.si.subprocess, "run", return_value=res):
                self.assertEqual(self.si.ForgeServerInstaller.java_major("java"), major)

    def test_old_java_stops_install_before_download(self):
        with mock.patch.object(self.inst, "required_java", return_value=25), \
                mock.patch.object(self.inst, "java_major", return_value=21), \
                mock.patch.object(self.inst, "_install_vanilla") as inst_v:
            self.inst._run_install_worker(tempfile.mkdtemp(), "vanilla", "26.3", 4, 25565, None)
        inst_v.assert_not_called()
        self.assertEqual(self.inst.status, "error")
        self.assertIn("Java 25", self.inst.error_message)

    def test_unknown_vanilla_version_is_an_error_not_1_20_1(self):
        d = tempfile.mkdtemp()
        with mock.patch.object(self.inst, "_mojang_version_info", return_value=None), \
                mock.patch.object(self.inst, "_download") as dl:
            with self.assertRaises(RuntimeError):
                self.inst._install_vanilla(d, "9.99", 4, 25565, None)
        dl.assert_not_called()

    def test_vanilla_uses_mojang_url_and_sha1(self):
        d = tempfile.mkdtemp()
        info = {"server_url": "https://piston-data.mojang.com/v1/objects/abc/server.jar", "server_sha1": "abc", "java": 25}
        with mock.patch.object(self.inst, "_mojang_version_info", return_value=info), \
                mock.patch.object(self.inst, "_download", side_effect=RuntimeError("stop")) as dl:
            with self.assertRaises(RuntimeError):
                self.inst._install_vanilla(d, "26.3", 4, 25565, None)
        self.assertEqual(dl.call_args[0][0], info["server_url"])
        self.assertEqual(dl.call_args[1]["hashes"], {"sha1": "abc"})


class JavaLineTest(unittest.TestCase):
    """Riga java di run.bat: percorso completo, virgolette, "@java". Prima i server Forge 1.16.5/1.12.2 creati dal
    pannello non partivano (virgolette passate a Java) e con il percorso completo il "pause" bloccava arresto e crash."""

    def test_recognized_lines(self):
        for line in ("java -jar server.jar", "@java -Xmx4G -jar server.jar", "java.exe -jar a.jar",
                     '"C:\\Program Files\\Java\\bin\\java.exe" -jar server.jar', '"%JAVA_HOME%\\bin\\java" -jar a.jar',
                     "/usr/lib/jvm/java-21/bin/java -jar server.jar", "  JAVA -jar server.jar"):
            self.assertTrue(platform_utils.is_java_line(line), line)
        for line in ("@echo off", "REM java -jar server.jar", "pause", "javascript.exe", 'cd "%~dp0"', ""):
            self.assertFalse(platform_utils.is_java_line(line), line)

    @unittest.skipUnless(platform_utils.IS_WINDOWS, "virgolette alla maniera di cmd")
    def test_quotes_not_passed_to_java(self):
        parts = platform_utils.split_java_line('"C:\\Program Files\\Java\\bin\\java.exe" -Xmx4G -jar "forge-1.16.5.jar" %*')
        self.assertEqual(parts, ["C:\\Program Files\\Java\\bin\\java.exe", "-Xmx4G", "-jar", "forge-1.16.5.jar", "nogui"])
        self.assertEqual(platform_utils.split_java_line("@java -jar server.jar")[0], "java")

    def test_ram_rewrite_keeps_quoted_java_path(self):
        import server_manager
        m = server_manager.ServerManager.__new__(server_manager.ServerManager)
        line = '"C:\\Program Files\\Java\\bin\\java.exe" -Xmx2G -jar "server.jar" nogui'
        self.assertEqual(m._rewrite_java_line(line, 6, False),
                         '"C:\\Program Files\\Java\\bin\\java.exe" -Xms6G -Xmx6G -jar "server.jar" nogui')
        self.assertEqual(m._rewrite_java_line("@java -Xmx2G -jar server.jar", 3, False),
                         "@java -Xms3G -Xmx3G -jar server.jar")

    def test_other_server_with_same_prefix_not_adopted(self):
        with open(os.path.join(ROOT, "server_manager.py"), encoding="utf-8") as f:
            self.assertNotIn("(server_dir in cmdline)", f.read())
        import re
        server_dir = "c:\\minecraft\\server"
        pat = re.escape(server_dir) + r'(?=[\\/"]|$)'
        with open(os.path.join(ROOT, "server_manager.py"), encoding="utf-8") as f:
            self.assertIn("re.escape(server_dir) + r'(?=[\\\\/\"]|$)'", f.read())
        for other in ("server creativo", "server2", "server_vecchio"):
            self.assertIsNone(re.search(pat, f'java -jar "c:\\minecraft\\{other}\\server.jar" nogui'), other)
        self.assertIsNotNone(re.search(pat, 'java -jar "c:\\minecraft\\server\\server.jar" nogui'))


class ServerDetectionTest(unittest.TestCase):
    """Server collegati dal pannello: versione di Minecraft per NeoForge e caricatore dei modpack CurseForge."""

    def test_neoforge_numbers(self):
        from instance_manager import neoforge_to_mc_version as f
        for nf, mc in (("21.1.77", "1.21.1"), ("20.4.237", "1.20.4"), ("21.0.167", "1.21"), ("21.11.4-beta", "1.21.11"),
                       ("26.1.0.5", "26.1"), ("26.1.2.3", "26.1.2"), ("x", "")):
            self.assertEqual(f(nf), mc, nf)

    def test_detection(self):
        import instance_manager as im
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "libraries", "net", "neoforged", "neoforge", "21.1.77"))
        r = im.detect_server_details(d)
        self.assertEqual((r["server_type"], r["mc_version"]), ("neoforge", "1.21.1"))
        d2 = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d2, True)
        os.makedirs(os.path.join(d2, "libraries", "net", "minecraftforge", "forge", "1.20.1-47.3.0"))
        with open(os.path.join(d2, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"minecraft": {"version": "1.20.1", "modLoaders": [{"id": "forge-47.3.0", "primary": True}]}}, f)
        r = im.detect_server_details(d2)
        self.assertEqual((r["server_type"], r["mc_version"]), ("forge", "1.20.1"))

    def test_saved_instances_fixed_once(self):
        import instance_manager as im
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        pack = os.path.join(d, "pack")
        os.makedirs(os.path.join(pack, "libraries", "net", "fabricmc"))
        inst_file = os.path.join(d, "instances.json")
        with open(inst_file, "w", encoding="utf-8") as f:
            json.dump([{"id": "a", "server_dir": d, "server_type": "neoforge", "mc_version": "21.1.77", "is_active": True},
                       {"id": "b", "server_dir": pack, "server_type": "curseforge", "mc_version": "1.21.1"}], f)
        with mock.patch.object(im, "INSTANCES_FILE", inst_file):
            items = im.load_instances_data()
        self.assertEqual(items[0]["mc_version"], "1.21.1")
        self.assertEqual(items[1]["server_type"], "fabric")
        with open(inst_file, encoding="utf-8") as f:
            self.assertEqual(json.load(f)[0]["mc_version"], "1.21.1")


class ForgeJava8Test(unittest.TestCase):
    """Forge 1.12.2 e più vecchi solo con Java 8: prima si installavano con Java 21 e andavano in crash a ogni avvio."""

    def test_versions(self):
        from server_installer import forge_needs_java8
        for v in ("1.12.2", "1.7.10", "1.10.2"):
            self.assertTrue(forge_needs_java8(v), v)
        for v in ("1.16.5", "1.13.2", "1.20.1", "26.3", "", None):
            self.assertFalse(forge_needs_java8(v), v)

    def test_install_refused_with_newer_java(self):
        import server_installer
        inst = server_installer.ForgeServerInstaller.__new__(server_installer.ForgeServerInstaller)
        inst.lock = threading.Lock()
        inst.log_lines, inst.status, inst.error_message, inst.step_text = [], "downloading", "", ""
        inst.required_java = lambda v: 8
        inst.java_major = lambda *a: 21
        inst._install_forge = mock.Mock()
        inst._run_install_worker("x", "forge", "1.12.2", 4, 25565, None)
        inst._install_forge.assert_not_called()
        self.assertEqual(inst.status, "error")
        self.assertIn("solo con Java 8", inst.error_message)
        inst.java_major = lambda *a: 8
        inst._run_install_worker("x", "forge", "1.12.2", 4, 25565, None)
        inst._install_forge.assert_called_once()

    def test_crash_explained(self):
        import server_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "config.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"push_secret": "z" * 64, "push_topic": "mc_server_0011223344556677"}, f)
        m = server_manager.ServerManager(config_path=p)
        self.addCleanup(setattr, m, "running", False)
        m.send_push_notification = lambda *a, **k: None
        m._parse_log_line("java.lang.ClassCastException: class jdk.internal.loader.ClassLoaders$AppClassLoader cannot be "
                          "cast to class java.net.URLClassLoader")
        self.assertEqual(list(m.errors_list)[-1]["level"], "CRITICAL")
        self.assertIn(server_manager.JAVA8_ONLY_RUNTIME_MSG, "\n".join(m.log_buffer))


class NewServerSafetyTest(unittest.TestCase):
    """Nuovo server: mai sopra un mondo esistente, mai sulle porte del pannello (che finirebbero aperte sul router)."""

    def test_folder_with_world_detected(self):
        from server_installer import folder_has_world
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.assertFalse(folder_has_world(d))
        with open(os.path.join(d, "server.properties"), "w", encoding="utf-8") as f:
            f.write("server-port=25565\n")   # installazione fallita a metà: si può riprovare
        self.assertFalse(folder_has_world(d))
        os.makedirs(os.path.join(d, "mondo"))
        with open(os.path.join(d, "mondo", "level.dat"), "wb") as f:
            f.write(b"x")
        self.assertTrue(folder_has_world(d))
        self.assertFalse(folder_has_world(os.path.join(d, "non_esiste")))

    def test_panel_ports_refused_for_minecraft(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            src = f.read()
        node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "minecraft_port_error")
        ns = {"Optional": Optional, "panel_ports": lambda: {8080, 8443, 32770}}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), ns)
        err = ns["minecraft_port_error"]
        for bad in (8080, 8443, 32770, "8080", 80, 70000, "abc", None):
            self.assertIsNotNone(err(bad), bad)
        self.assertIsNone(err(25565))
        self.assertIn("if port in panel_ports():", src[src.index("def sync_minecraft_port"):])
        with open(os.path.join(ROOT, "routes", "server_creation.py"), encoding="utf-8") as f:
            creation = f.read()
        self.assertIn("folder_has_world(req.target_dir)", creation)
        self.assertIn("minecraft_port_error(req.port)", creation)
        with open(os.path.join(ROOT, "routes", "instances.py"), encoding="utf-8") as f:
            self.assertIn("minecraft_port_error(updates[\"server_port\"])", f.read())


class RemoteClosedAndUploadsTest(unittest.TestCase):
    """Accesso da internet chiuso ricordato al riavvio; caricamenti interrotti senza file a metà."""

    def test_closed_remote_access_stays_closed_after_restart(self):
        import remote_access as ra

        class FakeUpnp:
            opened, closed = [], []

            def open_port(self, port, **kw):
                FakeUpnp.opened.append(port)
                return {"success": True}

            def close_port(self, port):
                FakeUpnp.closed.append(port)

            def get_external_ip(self):
                return "81.1.2.3"
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        r = ra.RemoteAccess(d, 8443, FakeUpnp(), lambda force: "81.1.2.3")
        r.user_closed = True            # come app.py con "remote_access_closed": true in config.json
        r._stop.set()                   # solo il primo giro del controllo
        done = threading.Event()
        orig = r.refresh
        r.refresh = lambda reopen=True: (orig(reopen=reopen), done.set())
        r.start_watcher()
        self.assertTrue(done.wait(5))
        self.assertEqual(FakeUpnp.opened, [])
        self.assertEqual(FakeUpnp.closed, [8443])
        self.assertFalse(r.get_status()["active"])

    def test_app_refuses_internet_when_closed_and_remembers_choice(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('remote_access.user_closed = bool(manager.config.get("remote_access_closed"))', src)
        mw = src[src.index("async def block_cross_site_middleware"):src.index("async def normalize_slashes_middleware")]
        self.assertIn("remote_access.user_closed and is_internet_request(request)", mw)
        self.assertIn("status_code=503", mw)   # mai 401/403: l'app segnerebbe il PIN salvato come sbagliato
        self.assertIn("_save_remote_closed(True)", src)
        self.assertIn("_save_remote_closed(False)", src)

    def test_interrupted_upload_keeps_old_mod(self):
        import asyncio
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            node = next(n for n in ast.parse(f.read()).body
                        if isinstance(n, ast.AsyncFunctionDef) and n.name == "save_upload")
        ns = {"Request": object}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), ns)

        class BrokenRequest:
            async def stream(self):
                yield b"PK\x03\x04 meta"
                raise ConnectionResetError("telefono disconnesso")
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with self.assertRaises(ConnectionResetError):
            asyncio.run(ns["save_upload"](BrokenRequest(), os.path.join(d, "mod.jar.part")))
        for name in ("mods.py", "files.py"):
            with open(os.path.join(ROOT, "routes", name), encoding="utf-8") as f:
                route = f.read()
            self.assertIn('part_path = target_path + ".part"', route, name)
            self.assertIn("os.replace(part_path, target_path)", route, name)
        with open(os.path.join(ROOT, "routes", "mods.py"), encoding="utf-8") as f:
            self.assertIn("zipfile.is_zipfile(part_path)", f.read())


class LanWithoutPinTest(unittest.TestCase):
    """"Richiedi PIN" disattivato in casa: solo richieste all'IP o al nome del PC, mai a un nome di un altro sito."""

    @classmethod
    def setUpClass(cls):
        import socket
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            cls.src = f.read()
        node = next(n for n in ast.parse(cls.src).body
                    if isinstance(n, ast.FunctionDef) and n.name == "host_is_direct_address")
        ns = {"socket": socket}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), ns)
        cls.direct = staticmethod(ns["host_is_direct_address"])
        cls.pc = socket.gethostname().lower()

    def test_addresses(self):
        for host in ("192.168.1.10:8080", "192.168.1.10", "127.0.0.1:8080", "localhost:8080", "[::1]:8080",
                     "[fe80::1]", f"{self.pc}:8080", f"{self.pc}.local:8080"):
            self.assertTrue(self.direct({"host": host}), host)
        for host in ("sito-malevolo.com:8080", "192.168.1.10.nip.io:8080", "", "evil.local:8080"):
            self.assertFalse(self.direct({"host": host}), host)

    def test_used_where_pin_is_skipped(self):
        self.assertEqual(self.src.count("and host_is_direct_address("), 2)


class StoreUninstallTest(unittest.TestCase):
    """Disinstallazione dallo Store: la mod giusta (anche disattivata) e mai file fuori da mods/ e plugins/."""

    def setUp(self):
        import modrinth_store
        self.ms = modrinth_store
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        os.makedirs(os.path.join(self.d, "mods"))

    def _files(self, *names):
        for n in names:
            with open(os.path.join(self.d, "mods", n), "wb") as f:
                f.write(b"x")

    def test_disabled_mod_removed_not_a_similar_one(self):
        self._files("create-1.21.1-6.0.jar.disabled", "create_enchantment_industry-2.0.jar")
        self.ms.save_installed_projects(self.d, {"create": {"filename": "create-1.21.1-6.0.jar", "folder": "mods"}})
        res = self.ms.uninstall_modrinth_project("create", self.d)
        self.assertTrue(res["success"])
        self.assertEqual(os.listdir(os.path.join(self.d, "mods")), ["create_enchantment_industry-2.0.jar"])
        self.assertFalse(self.ms.uninstall_modrinth_project("create", self.d)["success"])

    def test_search_by_name_only_when_one_file_matches(self):
        self._files("sodium-fabric-0.6.0.jar", "lithium-0.14.jar", "lithium-extra-1.0.jar")
        self.assertEqual(self.ms.uninstall_modrinth_project("sodium", self.d)["filename"], "sodium-fabric-0.6.0.jar")
        self.assertEqual(self.ms.uninstall_modrinth_project("lithium", self.d)["filename"], "lithium-0.14.jar")
        self.assertIn("lithium-extra-1.0.jar", os.listdir(os.path.join(self.d, "mods")))

    def test_no_files_outside_the_mods_folder(self):
        outside = os.path.join(self.d, "segreto.txt")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("x")
        for name in ("../segreto.txt", "..\\segreto.txt", "../segreto.jar"):
            self.assertFalse(self.ms.uninstall_modrinth_project("nessuno", self.d, filename=name)["success"])
        self.assertTrue(os.path.exists(outside))


class ModStoreSafetyTest(unittest.TestCase):
    def test_file_names_and_urls(self):
        import modrinth_store as ms
        self.assertEqual(ms._safe_jar_name("sodium-1.0.jar"), "sodium-1.0.jar")
        self.assertEqual(ms._safe_jar_name("../../config.json"), "")
        self.assertEqual(ms._safe_jar_name("..\\..\\evil.jar"), "evil.jar")
        self.assertEqual(ms._safe_jar_name("x.jar.disabled"), "x.jar.disabled")
        self.assertEqual(ms._safe_jar_name(".tmp.jar"), "")
        self.assertTrue(ms._modrinth_url_ok("https://cdn.modrinth.com/data/a/b.jar"))
        self.assertFalse(ms._modrinth_url_ok("http://cdn.modrinth.com/data/a/b.jar"))
        self.assertFalse(ms._modrinth_url_ok("https://modrinth.com.evil.example/b.jar"))


class CertificateRecoveryTest(unittest.TestCase):
    def test_broken_certificate_is_replaced(self):
        import remote_access
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        first = remote_access.ensure_certificate(d)
        self.assertEqual(remote_access.ensure_certificate(d)["fingerprint"], first["fingerprint"])
        with open(first["cert_path"], "wb") as f:
            f.write(b"-----BEGIN CERTIFICATE-----\nrotto")
        again = remote_access.ensure_certificate(d)
        self.assertRegex(again["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertTrue(os.path.isfile(first["cert_path"] + ".rotto"))


class InstallerActivatesServerTest(unittest.TestCase):
    def test_new_server_is_announced_to_backups(self):
        import server_installer
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        inst = server_installer.ForgeServerInstaller(config_path=os.path.join(d, "config.json"))
        seen = []
        inst.on_server_ready = seen.append
        with mock.patch("instance_manager.add_instance"):
            inst._finalize_config(os.path.join(d, "srv"), os.path.join(d, "srv", "run.bat"), "java -jar s.jar", 25565, None)
        self.assertEqual(seen, [os.path.join(d, "srv")])


class PaperConsoleTest(unittest.TestCase):
    """Console di Paper: "[19:30:00 INFO]: ..." con codici colore. Prima giocatori e chat non si riconoscevano."""

    def setUp(self):
        import server_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "config.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"push_secret": "z" * 64, "push_topic": "mc_server_0011223344556677"}, f)
        self.m = server_manager.ServerManager(config_path=p)
        self.addCleanup(setattr, self.m, "running", False)
        self.m.send_push_notification = lambda *a, **k: None

    def test_quick_action_on_missing_player_is_an_error(self):
        m = self.m

        def fake_send(cmd, reply):
            m.add_log(f"> {cmd}")
            m.add_log(reply)
            return {"status": "success", "message": "Comando inviato"}
        m.send_command = lambda c: fake_send(c, "[12:00:00] [Server thread/INFO]: No player was found")
        res = m.player_quick_action("Nessuno", "gamemode", "creative")
        self.assertEqual(res["status"], "error")
        self.assertIn("non è connesso", res["message"])
        m.send_command = lambda c: fake_send(c, "[12:00:00] [Server thread/INFO]: Set Notch's game mode to Creative Mode")
        self.assertEqual(m.player_quick_action("Notch", "gamemode", "creative")["status"], "success")

    def test_pvp_is_a_gamerule_from_1_21_9(self):
        import instance_manager
        m = self.m
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        props = os.path.join(d, "server.properties")
        with open(props, "w", encoding="utf-8") as f:
            f.write("motd=x\n")
        m.config["server_dir"] = d
        sent = []
        m.send_command = lambda c: sent.append(c) or {"status": "success"}
        with mock.patch.object(instance_manager, "get_active_instance", return_value={"mc_version": "1.21.8"}):
            self.assertFalse(m.pvp_is_gamerule())
            m.save_server_properties({"pvp": "false"})
            with open(props, encoding="utf-8") as f:
                self.assertIn("pvp=false", f.read())   # fino alla 1.21.8 resta in server.properties
        with mock.patch.object(instance_manager, "get_active_instance", return_value={"mc_version": "26.3"}):
            self.assertTrue(m.pvp_is_gamerule())
            m.state = "STOPPED"
            res = m.save_server_properties({"pvp": "true"})
            self.assertEqual(res["pvp_gamerule"], "pending")
            self.assertEqual(m.pvp_choice(), {"value": "true", "pending": True})
            m.state = "ONLINE"
            res = m.save_server_properties({"pvp": "false", "motd": "y"})
            self.assertEqual(res["pvp_gamerule"], "now")
            self.assertEqual(sent[-1], "gamerule pvp false")
            self.assertFalse(m.pvp_choice()["pending"])

    def test_heal_really_heals_and_chat_does_not_restart(self):
        m = self.m
        sent = []
        m.send_command = lambda c: sent.append(c) or {"status": "success"}
        m.player_quick_action("Notch", "heal")
        amp = int(sent[0].split()[-1])
        self.assertGreater(min(4 << (amp & 31), 2**31 - 1), 0)  # 4 << livello punti, come Minecraft (int a 32 bit)
        self.assertLess(amp, 29)
        m.restart_server = mock.Mock()
        m.start_server = mock.Mock()
        m.process = mock.Mock(poll=lambda: None, stdin=None)
        for msg in ("riavviamo dopo cena?", "riavviate il gioco", "Riavviato tutto?"):
            m.talk_to_server(msg)
        m.restart_server.assert_not_called()
        m.start_server.assert_not_called()
        m.talk_to_server("riavvia")
        m.restart_server.assert_called_once()

    def test_chat_shortcuts_report_command_not_sent(self):
        # Server acceso ma comando non partito (RCON spento): prima la chat rispondeva "Orario impostato su giorno."
        m = self.m
        m.process = mock.Mock(poll=lambda: None, stdin=None)
        m.send_command = lambda c: {"status": "error", "message": "RCON non risponde."}
        for text in ("giorno", "salva", "/difficulty hard"):
            reply = m.talk_to_server(text)["item"]["reply"]
            self.assertEqual(reply, "Comando non inviato: RCON non risponde.", text)
        m.send_command = lambda c: {"status": "success"}
        self.assertEqual(m.talk_to_server("giorno")["item"]["reply"], "Orario impostato su giorno.")
        self.assertEqual(m.talk_to_server("/difficulty hard")["item"]["reply"], "Comando '/difficulty hard' inviato al server.")
        m.process = None
        m.psutil_proc = None
        self.assertEqual(m.talk_to_server("notte")["item"]["reply"], "Server offline: comando non inviato.")

    def test_ram_change_keeps_other_forge_jvm_options(self):
        m = self.m
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        m.config["server_dir"] = d
        p = os.path.join(d, "user_jvm_args.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("# Xmx and Xms set the maximum and minimum RAM usage\n-Xmx4G\n-Dfml.queryResult=confirm\n")
        m._uses_jvm_args_file = lambda: True
        m._host_ram_gb = lambda: 32
        self.assertEqual(m.save_jvm_tuning(6, True)["status"], "success")
        self.assertEqual(m.save_jvm_tuning(8, False)["status"], "success")
        with open(p, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("-Dfml.queryResult=confirm", text)
        self.assertIn("# Xmx and Xms set", text)
        self.assertIn("-Xmx8G", text)
        self.assertNotIn("-Xmx4G", text)
        self.assertNotIn("-Xmx6G", text)
        self.assertNotIn("UseG1GC", text)
        self.assertEqual(text.count("generata da Voxarium"), 1)

    def test_storage_counts_world_with_custom_level_name(self):
        # level-name=survival: prima il mondo finiva in "Altro" e "Mondo" segnava 0 MB
        m = self.m
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for rel in ("survival/region/r.0.0.mca", "survival_nether/DIM-1/r.mca", "server.jar"):
            os.makedirs(os.path.dirname(os.path.join(d, rel)) or d, exist_ok=True)
            with open(os.path.join(d, rel), "wb") as f:
                f.write(b"x" * (1024 * 1024))
        with open(os.path.join(d, "server.properties"), "w", encoding="utf-8") as f:
            f.write("level-name=survival\n")
        m.config["server_dir"] = d
        self.assertEqual(m.get_storage_breakdown()["world_mb"], 2.0)

    def test_port_changed_while_online_applies_after_restart(self):
        # Prima ping e router passavano subito alla porta nuova, con Minecraft ancora su quella vecchia
        m = self.m
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "server.properties"), "w", encoding="utf-8") as f:
            f.write("server-port=25565\n")
        m.config["server_dir"] = d
        proc = mock.Mock(pid=1, is_running=lambda: True, create_time=lambda: 1.0)
        with mock.patch.object(m, "_start_log_tailing"), mock.patch("server_manager.threading.Thread"):
            m._attach_running_process(proc)
        m.write_port_to_properties(d, 25570)
        self.assertEqual(m.get_server_port(), 25570)
        self.assertEqual(m.listening_port(), 25565)
        m.state = "STOPPED"
        self.assertEqual(m.listening_port(), 25570)

    def test_second_restart_during_countdown_does_not_start_another(self):
        m = self.m
        threads = []
        m.process, m.psutil_proc = mock.Mock(poll=lambda: None), None
        m.state, m.scheduled_restart_in_progress = "ONLINE", False
        with mock.patch("server_manager.threading.Thread", side_effect=lambda **k: threads.append(k) or mock.Mock()):
            m.restart_server(reason="Riavvio", warning_countdown=10)
            res = m.restart_server(reason="Riavvio", warning_countdown=10)
            self.assertEqual(len(threads), 1)
            self.assertEqual(res["message"], "Riavvio già in corso.")
            # In RESTARTING il riavvio sta già partendo: il flag non resta acceso per l'arresto successivo
            m.scheduled_restart_in_progress, m.state = False, "RESTARTING"
            m.restart_server()
            self.assertFalse(m.scheduled_restart_in_progress)
            # Durante un arresto lo trasforma in riavvio, senza un secondo arresto
            m.state = "STOPPING"
            m.restart_server()
            self.assertTrue(m.scheduled_restart_in_progress)
            self.assertEqual(len(threads), 1)

    def test_paper_async_chat_from_latest_log(self):
        m = self.m
        m._parse_log_line("[19:30:05] [Async Chat Thread - #0/INFO]: <Notch> ciao da Paper")
        self.assertEqual(list(m.chat_messages)[-1]["text"], "ciao da Paper")
        # Il nome del thread non si può falsare dalla chat: l'intestazione resta legata all'inizio della riga
        m._parse_log_line("[19:30:06] [Server thread/INFO]: <Eve> [Async Chat Thread - #0/INFO]: Bob joined the game")
        self.assertNotIn("Bob", m.players)

    def test_ready_line_with_comma_decimal(self):
        # Minecraft 1.12 su un PC in italiano: "Done (12,345s)!" non veniva riconosciuto
        m = self.m
        m.state = "STARTING"
        m._parse_log_line('[19:30:00] [Server thread/INFO]: Done (12,345s)! For help, type "help" or "?"')
        self.assertEqual(m.state, "ONLINE")

    def test_clean_logs_without_server(self):
        self.m.config["server_dir"] = ""
        self.assertEqual(self.m.clean_old_logs()["status"], "error")

    def test_automatic_stops_show_stopping_state(self):
        m = self.m
        m.send_command = lambda *a, **k: {"status": "success"}
        m.STOP_TIMEOUT_SECONDS = 0
        with mock.patch("server_manager.time.sleep"):
            m.state = "ONLINE"
            m.scheduled_restart_in_progress = False
            m._graceful_stop_worker("Modalità Eco")
            self.assertIn(m.state, ("STOPPING", "STOPPED"))
            m.state = "ONLINE"
            m.scheduled_restart_in_progress = True
            m._graceful_stop_worker("Riavvio programmato")
            self.assertEqual(m.state, "RESTARTING")

    def test_stop_not_delivered_keeps_server_running(self):
        # Server riagganciato con RCON spento: prima dopo 180 s Java veniva chiuso a forza senza salvare il mondo
        m = self.m
        proc = mock.Mock(is_running=lambda: True, children=lambda recursive=False: [])
        m.process, m.psutil_proc = None, proc
        m.send_command = lambda c: {"status": "error", "message": "RCON non risponde."}
        m.STOP_TIMEOUT_SECONDS, m.STOP_CONFIRM_SECONDS = 0, 2
        m._mc_stop_seen = False
        m.eco_sleeping = m.config["eco_sleeping"] = "C:/srv"
        with mock.patch("server_manager.time.sleep"):
            m.state, m.scheduled_restart_in_progress, m.intentional_stop = "ONLINE", True, True
            m._graceful_stop_worker("Spegnimento automatico Modalità Eco")
        proc.kill.assert_not_called()
        self.assertEqual(m.state, "ONLINE")
        self.assertIs(m.psutil_proc, proc)
        self.assertFalse(m.scheduled_restart_in_progress or m.intentional_stop or m.eco_sleeping)
        self.assertNotIn("eco_sleeping", m.config)
        self.assertIn("RCON non risponde.", list(m.log_buffer)[-1])
        # Risposta RCON persa ma Minecraft ha scritto "Stopping server": l'arresto prosegue
        m._mc_stop_seen = True
        with mock.patch("server_manager.time.sleep"):
            m._graceful_stop_worker("Arresto")
        proc.kill.assert_called_once()
        self.assertEqual(m.state, "STOPPED")

    def test_eco_stop_is_intentional(self):
        m = self.m
        started = []
        m.state, m.eco_mode_enabled, m.eco_mode_minutes = "ONLINE", True, 5
        m.players.clear()
        m.intentional_stop = False
        m.server_empty_since = time.time() - 6 * 60
        m.scheduled_enabled = m.anti_lag_enabled = False
        m._record_metrics_snapshot = lambda: None
        with mock.patch("server_manager.threading.Thread") as th:
            th.return_value.start = lambda: started.append(True)
            m._ticker_step({"query_counter": 0})
        self.assertTrue(m.intentional_stop)
        self.assertTrue(started)

    def test_eco_phone_alert_only_after_real_stop(self):
        # Prima "arrestato" partiva prima dello stop: con lo stop non arrivato il server restava acceso
        m = self.m
        pushes = []
        m.send_push_notification = lambda **k: pushes.append(k)
        proc = mock.Mock(is_running=lambda: True, children=lambda recursive=False: [])
        m.process, m.psutil_proc = None, proc
        m.send_command = lambda c: {"status": "error", "message": "RCON non risponde."}
        m.STOP_TIMEOUT_SECONDS, m.STOP_CONFIRM_SECONDS = 0, 1
        m._mc_stop_seen = False
        m.eco_mode_enabled, m.eco_mode_minutes = True, 45
        m.eco_sleeping = m.config["eco_sleeping"] = "C:/srv"
        with mock.patch("server_manager.time.sleep"):
            for _ in range(2):   # la Modalità Eco riprova dopo eco_mode_minutes: un solo avviso
                m.state = "ONLINE"
                m.eco_sleeping = "C:/srv"
                m._graceful_stop_worker(m.ECO_STOP_REASON)
        self.assertEqual(m.state, "ONLINE")
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0]["title"], "Modalità Eco")
        self.assertIn("Spegnimento non riuscito", pushes[0]["message"])
        self.assertNotIn("Attivata", pushes[0]["title"])
        pushes.clear()
        # Stop riuscito: l'avviso arriva e dice che si riaccende da solo
        m.send_command = lambda c: {"status": "success"}
        m.psutil_proc = mock.Mock(is_running=lambda: False)
        m.eco_sleeping = "C:/srv"
        with mock.patch("server_manager.time.sleep"):
            m.state = "ONLINE"
            m._graceful_stop_worker(m.ECO_STOP_REASON)
        self.assertEqual(m.state, "STOPPED")
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0]["title"], "Modalità Eco Attivata")
        self.assertIn("Si riaccende da solo", pushes[0]["message"])
        self.assertFalse(m._eco_stop_failed_alerted)   # un nuovo errore si potrà segnalare
        # Altri arresti: nessun avviso Eco
        m.psutil_proc = mock.Mock(is_running=lambda: False)
        with mock.patch("server_manager.time.sleep"):
            m.state = "ONLINE"
            m._graceful_stop_worker("Arresto")
        self.assertEqual(len(pushes), 1)

    def test_crash_loop_alert_says_auto_restart_is_suspended(self):
        # Prima il crash che sospende il riavvio automatico mandava lo stesso avviso dei crash normali
        m = self.m
        pushes = []
        m.send_push_notification = lambda **k: pushes.append(k["message"])
        m.add_log = lambda *a, **k: None
        m.auto_restart_on_crash = False
        m.auto_restart_paused = False
        m.crash_history.clear()
        with m.lock:
            for _ in range(m.max_crashes_in_window):
                m._register_unexpected_exit(1)
        self.assertTrue(m.auto_restart_paused)
        self.assertIn("Codice di uscita: 1", pushes[0])
        self.assertIn("riavvio automatico sospeso", pushes[-1])
        self.assertEqual(sum("sospeso" in p for p in pushes), 1)

    def test_public_ip_ignores_carrier_grade_nat_address(self):
        # Router dietro CGNAT: riporta 100.64.x.x, non privato per Python ma irraggiungibile da internet
        import remote_access as ra
        ra_obj = ra.RemoteAccess.__new__(ra.RemoteAccess)
        ra_obj.upnp = mock.Mock(get_external_ip=lambda: "100.71.4.9")
        ra_obj._get_public_ip = lambda force: "93.40.12.34"
        self.assertEqual(ra_obj._read_public_ip(), "93.40.12.34")
        ra_obj.upnp = mock.Mock(get_external_ip=lambda: "151.20.3.4")
        self.assertEqual(ra_obj._read_public_ip(), "151.20.3.4")
        ra_obj.upnp = mock.Mock(get_external_ip=lambda: "192.168.1.254")
        self.assertEqual(ra_obj._read_public_ip(), "93.40.12.34")

    def test_store_install_reports_missing_required_dependencies(self):
        # Prima lo Store installava solo la mod scelta: senza Fabric API il server non partiva e nessuno lo diceva
        import io
        import modrinth_store as ms
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        version = {"version_number": "1.0", "dependencies": [
            {"project_id": "P7dR8mSH", "dependency_type": "required"},
            {"project_id": "OPTIONAL1", "dependency_type": "optional"}],
            "files": [{"filename": "coolmod-1.0.jar", "primary": True,
                       "url": "https://cdn.modrinth.com/data/x/coolmod-1.0.jar", "hashes": {}}]}
        projects_ok = [{"id": "P7dR8mSH", "slug": "fabric-api", "title": "Fabric API"}]
        state = {"projects": projects_ok}

        def fake_urlopen(req, timeout=0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/v2/projects?" in url:
                if state["projects"] is None:
                    raise OSError("rete assente")
                body = state["projects"]
            else:
                body = [version]
            r = io.BytesIO(json.dumps(body).encode("utf-8"))
            r.__enter__ = lambda *a: r
            r.__exit__ = lambda *a: None
            return r

        def fake_download(url, path, *a, **k):
            with open(path, "wb") as f:
                f.write(b"PK\x03\x04jar")

        with mock.patch.object(ms.urllib.request, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(ms, "download_file", side_effect=fake_download):
            res = ms.install_modrinth_project("coolmod", d, loader="fabric", version="1.20.1")
            self.assertTrue(res["success"])
            self.assertEqual([x["title"] for x in res["missing_dependencies"]], ["Fabric API"])
            # Fabric API già nella cartella (messa a mano): nessun avviso
            with open(os.path.join(d, "mods", "fabric-api-0.92.0+1.20.1.jar"), "wb") as f:
                f.write(b"jar")
            res = ms.install_modrinth_project("coolmod", d, loader="fabric", version="1.20.1")
            self.assertEqual(res["missing_dependencies"], [])
            # Modrinth non risponde per i nomi: nessun avviso sbagliato, l'installazione resta riuscita
            os.remove(os.path.join(d, "mods", "fabric-api-0.92.0+1.20.1.jar"))
            state["projects"] = None
            res = ms.install_modrinth_project("coolmod", d, loader="fabric", version="1.20.1")
            self.assertTrue(res["success"])
            self.assertEqual(res["missing_dependencies"], [])

    def test_custom_command_with_quoted_path_starts(self):
        # Comando personalizzato non Java con il percorso tra virgolette: prima le virgolette arrivavano a Windows
        import server_manager as sm
        m = self.m
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        m.config["server_dir"] = d
        m.config["server_run_bat"] = ""
        m.config["server_command"] = r'"C:\Program Files\Tool\avvia.exe" -u "C:\a b\x.py"'
        parts = m.get_launch_command()
        if sm.IS_WINDOWS:
            self.assertEqual(parts, [r"C:\Program Files\Tool\avvia.exe", "-u", r"C:\a b\x.py"])
        self.assertFalse(any(p.startswith('"') for p in parts))

    def test_build_deploy_starts_backend_outside_the_job(self):
        # 05/11/2026: il backend riavviato da build_deploy.py (lanciato da Claude) si è chiuso con l'app Claude
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        src = open(os.path.join(root, "build_deploy.py"), encoding="utf-8").read()
        step6 = src[src.index("STEP 6"):]
        self.assertIn("start_detached(", step6)
        self.assertNotIn("subprocess.Popen(", step6)
        sys.path.insert(0, root)
        import detached_start
        ds = open(os.path.join(root, "detached_start.py"), encoding="utf-8").read()
        # WMI prima del breakaway, che esce solo dal job più interno
        self.assertLess(ds.index("_start_with_wmi(args"), ds.index("BREAKAWAY, close_fds"))
        self.assertEqual(detached_start._ps_quote("a'b"), "'a''b'")

    def test_scheduled_restart_texts_use_real_interval(self):
        # Prima console e chat dicevano sempre "4 ore", anche con un altro intervallo
        m = self.m
        logs = []
        m.add_log = lambda line, *a, **k: logs.append(line)
        for minutes, words in ((240, "4 ore"), (120, "2 ore"), (90, "90 minuti"), (60, "60 minuti"), (30, "30 minuti")):
            m.config["scheduled_restart_interval_minutes"] = minutes
            self.assertEqual(m._restart_interval_words(), words)
        m.config["scheduled_restart_interval_minutes"] = 90
        m.save_config = lambda *a, **k: None
        m.toggle_scheduled_restart(True)
        self.assertEqual(logs[-1], "[Pannello] Riavvio automatico ogni 90 minuti: ATTIVATO")
        src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server_manager.py"),
                   encoding="utf-8").read()
        self.assertNotIn("Timer 4 ore", src)
        self.assertNotIn("Riavvio programmato 4 ore", src)

    def test_eco_wake_blocked_and_failed_reach_the_phone(self):
        m = self.m
        pushes = []
        m.send_push_notification = lambda **k: pushes.append(k)
        m.add_log = lambda *a, **k: None
        m.start_blocker = lambda: "Backup in corso: il server si potrà avviare quando sarà finito."
        self.assertFalse(m._eco_on_login("Alice")[1])
        self.assertFalse(m._eco_on_login("Alice")[1])
        self.assertEqual(len(pushes), 1)   # un solo avviso ogni ECO_ALERT_COOLDOWN
        self.assertIn("non può avviarsi adesso. Backup in corso", pushes[0]["message"])
        pushes.clear()
        m.start_blocker = None
        with mock.patch.object(m, "start_server", return_value={"status": "error", "message": "Java non trovata."}):
            m._eco_wake_start("Alice")
            m._eco_wake_start("Bob")
        msgs = [p["message"] for p in pushes]
        self.assertEqual(msgs, ["Alice ha provato a entrare: il server si sta avviando.",
                                "Avvio del server non riuscito. Java non trovata. Il server resta in pausa: "
                                "si riprova al prossimo tentativo di entrare."])

    def test_anti_lag_does_not_fire_right_after_restart(self):
        # Crash per lag: prima TPS bassi e inizio del calo restavano e l'Anti-Lag puliva subito dopo il riavvio
        m = self.m
        sent = []
        m.send_command = lambda c: sent.append(c) or {"status": "success"}
        m.send_push_notification = lambda **k: None
        m._record_metrics_snapshot = lambda: None
        m.eco_mode_enabled = m.scheduled_enabled = False
        m.anti_lag_enabled = m.anti_lag_auto_clean = True
        m._last_lag_alert_time = 0.0
        m.current_tps, m.last_tps_drop_time = 6.0, time.time() - 120
        m.low_tps_start_time = time.time() - 120
        st = {"query_counter": -100}
        m.state = "CRASHED"
        m._ticker_step(st)
        m.state = "ONLINE"
        m._ticker_step(st)
        self.assertNotIn("kill @e[type=item]", sent)
        self.assertEqual(m.get_current_tps(), 20.0)

    def test_join_chat_leave_and_errors(self):
        m = self.m
        m._parse_log_line("[19:30:00 INFO]: Notch[/127.0.0.1:50000] logged in with entity id 12 at ([world]0.5, 64.0, 0.5)")
        m._parse_log_line("[19:30:00 INFO]: Notch joined the game")
        self.assertIn("Notch", m.players)
        m._parse_log_line("[19:30:05 INFO]: <Notch> ciao a tutti")
        self.assertEqual(list(m.chat_messages)[-1]["text"], "ciao a tutti")
        m._parse_log_line("[19:30:09 ERROR]: Could not pass event PlayerJoinEvent to SomePlugin")
        self.assertEqual(list(m.errors_list)[-1]["level"], "ERROR")
        m._parse_log_line("[19:30:10 INFO]: Notch left the game")
        self.assertNotIn("Notch", m.players)

    def test_gamerule_names_follow_server_version(self):
        m = self.m
        m.server_info["version"] = "Paper 1.21.11"
        self.assertEqual(m._translate_gamerule("gamerule keepInventory true"), "gamerule keep_inventory true")
        self.assertEqual(m._translate_gamerule("gamerule doFireTick false"), "gamerule fire_spread_radius_around_player 0")
        self.assertEqual(m._translate_gamerule("gamerule keep_inventory"), "gamerule keep_inventory")
        self.assertEqual(m._translate_gamerule("say gamerule keepInventory"), "say gamerule keepInventory")
        m.server_info["version"] = "26.3"
        self.assertTrue(m.uses_new_gamerule_names())
        for old in ("1.20.1", "1.21.10", ""):
            m.server_info["version"] = old
            self.assertEqual(m._translate_gamerule("gamerule keepInventory true"), "gamerule keepInventory true")

    def test_chat_cannot_fake_a_join(self):
        self.m._parse_log_line("[19:30:00 INFO]: <Bob> Alice joined the game")
        self.assertNotIn("Alice", self.m.players)

    def test_chat_cannot_fake_joins_or_leaves(self):
        m = self.m
        for line in ("[12:00:00] [Server thread/INFO]: <Bob> x: Alice joined the game",
                     "[12:00:00] [Server thread/INFO]: <Bob> [Server thread/INFO]: Alice joined the game",
                     "[12:00:00] [Server thread/INFO]: [Bob] Alice joined the game",
                     "[19:30:00 INFO]: <Bob> x: Alice joined the game"):
            m._parse_log_line(line)
        self.assertNotIn("Alice", m.players)
        m._parse_log_line("[12:00:00] [Server thread/INFO]: Notch joined the game")
        for line in ("[12:00:00] [Server thread/INFO]: <Bob> x: Notch left the game",
                     "[12:00:00] [Server thread/INFO]: <Bob> Disconnecting Notch",
                     "[19:30:00 INFO]: <Bob> x: Notch lost connection: Disconnected"):
            m._parse_log_line(line)
        self.assertIn("Notch", m.players)

    def test_joins_on_vanilla_forge_and_fabric(self):
        m = self.m
        m._parse_log_line("[12:00:00] [Server thread/INFO]: Steve joined the game")
        m._parse_log_line("[28ott2026 18:01:00.593] [Server thread/INFO] [net.minecraft.server.MinecraftServer/]: "
                          "Alex joined the game")
        m._parse_log_line("[12:00:00] [Server thread/INFO] (Minecraft) Herobrine joined the game")
        self.assertTrue({"Steve", "Alex", "Herobrine"} <= set(m.players))
        m._parse_log_line("[28ott2026] [Netty Server IO #1/INFO] [x/SERVERHOOKS]: Disconnecting Alex (/1.2.3.4): bye")
        self.assertNotIn("Alex", m.players)

    def test_ansi_colours_removed(self):
        import server_manager
        raw = "[19:26:46 INFO]: \x1b[38;5;9mIncorrect argument for command\x1b[0m"
        self.assertEqual(server_manager.ServerManager._RE_ANSI.sub("", raw),
                         "[19:26:46 INFO]: Incorrect argument for command")


class PingWhileForgeStartsTest(unittest.TestCase):
    """Forge in avvio risponde al ping con un messaggio di disconnessione: non è un server acceso."""

    def _ping_with_reply(self, payload: dict):
        import socket
        import mc_ping
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)

        def serve():
            conn, _ = srv.accept()
            with conn:
                conn.recv(1024)
                text = json.dumps(payload).encode()
                body = mc_ping.pack_varint(0) + mc_ping.pack_varint(len(text)) + text
                conn.sendall(mc_ping.pack_varint(len(body)) + body)
                time.sleep(0.2)

        threading.Thread(target=serve, daemon=True).start()
        return mc_ping.query_server_status(port=srv.getsockname()[1], timeout=2)

    def test_still_starting_is_not_online(self):
        res = self._ping_with_reply({"text": "Server is still starting! Please wait before reconnecting."})
        self.assertFalse(res["online"])

    def test_status_reply_is_online(self):
        res = self._ping_with_reply({"version": {"name": "1.20.1", "protocol": 763},
                                     "players": {"max": 7, "online": 0}, "description": {"text": "ciao"}})
        self.assertTrue(res["online"])
        self.assertEqual(res["players_max"], 7)


class PlayerProfileTest(unittest.TestCase):
    """uuid scritto in whitelist.json / banned-players.json a server spento (mai vuoto: Minecraft 1.21 svuotava l'elenco)."""

    def setUp(self):
        import hashlib
        import urllib.error
        import urllib.parse
        import urllib.request
        import uuid
        with open(os.path.join(ROOT, "routes", "players.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        wanted = {"_offline_mode", "_player_profile", "_add_or_repair_entry", "NOT_FOUND_MSG", "MOJANG_UNREACHABLE_MSG"}
        body = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in wanted) or
                (isinstance(n, ast.Assign) and n.targets[0].id in wanted if isinstance(n, ast.Assign) and
                 isinstance(n.targets[0], ast.Name) else False)]

        class HTTPException(Exception):
            def __init__(self, status_code, detail):
                super().__init__(detail)
                self.status_code = status_code

        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.ns = {"os": os, "json": json, "hashlib": hashlib, "uuid": uuid, "urllib": urllib,
                   "HTTPException": HTTPException, "get_server_dir_path": lambda: self.dir}
        exec(compile(ast.Module(body=body, type_ignores=[]), "players.py", "exec"), self.ns)
        self.urllib = urllib

    def _props(self, online):
        with open(os.path.join(self.dir, "server.properties"), "w", encoding="utf-8") as f:
            f.write("motd=x\nonline-mode=" + ("true" if online else "false") + "\n")

    def test_offline_mode_uuid_matches_minecraft(self):
        self._props(False)
        self.assertEqual(self.ns["_player_profile"]("Notch"), ("b50ad385-829d-3141-a216-7e7d7539ba7f", "Notch"))

    def test_online_mode_uses_mojang(self):
        self._props(True)
        import io
        resp = io.BytesIO(b'{"id": "069a79f444e94726a5befca90e38aaf5", "name": "Notch"}')
        with mock.patch.object(self.urllib.request, "urlopen", return_value=resp):
            self.assertEqual(self.ns["_player_profile"]("notch"), ("069a79f4-44e9-4726-a5be-fca90e38aaf5", "Notch"))

    def test_unknown_name_and_no_internet(self):
        self._props(True)
        err = self.urllib.error.HTTPError("u", 404, "no", {}, None)
        self.addCleanup(err.close)
        with mock.patch.object(self.urllib.request, "urlopen", side_effect=err):
            self.assertIsNone(self.ns["_player_profile"]("Nessuno"))
        with mock.patch.object(self.urllib.request, "urlopen", side_effect=self.urllib.error.URLError("offline")):
            with self.assertRaises(Exception) as cm:
                self.ns["_player_profile"]("Notch")
        self.assertEqual(cm.exception.status_code, 503)

    def test_old_entry_with_empty_uuid_is_repaired(self):
        add = self.ns["_add_or_repair_entry"]
        profile = ("069a79f4-44e9-4726-a5be-fca90e38aaf5", "Notch")
        current = [{"uuid": "", "name": "notch", "reason": "x"}]
        self.assertTrue(add(current, "Notch", profile, {"reason": "y"}))
        self.assertEqual(current, [{"uuid": profile[0], "name": "Notch", "reason": "x"}])
        self.assertFalse(add(current, "NOTCH", profile, {}))
        self.assertTrue(add(current, "Steve", ("8667ba71-b85a-4004-af54-457a9734eed7", "Steve"), {}))
        self.assertEqual(len(current), 2)


class WebPortTest(unittest.TestCase):
    def test_invalid_web_port_falls_back_to_8080(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_valid_web_port")
        ns = {"REMOTE_PORT": 8443}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), ns)
        f = ns["_valid_web_port"]
        self.assertEqual(f(8080), 8080)
        self.assertEqual(f("9000"), 9000)
        for bad in (None, "", "abc", 0, 80, 70000, 8443):
            self.assertEqual(f(bad), 8080, bad)


class WrongJavaLogTest(unittest.TestCase):
    def test_unsupported_class_version_gives_clear_error(self):
        import server_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "config.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"push_secret": "z" * 64, "push_topic": "mc_server_0011223344556677"}, f)
        m = server_manager.ServerManager(config_path=p)
        self.addCleanup(setattr, m, "running", False)
        m._parse_log_line("Exception in thread \"main\" java.lang.UnsupportedClassVersionError: net/minecraft/server/Main "
                          "has been compiled by a more recent version of the Java Runtime (class file version 69.0), "
                          "this version of the Java Runtime only recognizes class file versions up to 65.0")
        self.assertIn("Java 25", list(m.errors_list)[-1]["message"])


class ModUpdateKeepsOldOnFailureTest(unittest.TestCase):
    """Aggiornamento di una mod dallo Store: se la nuova versione non si mette al suo posto, la vecchia resta."""

    def setUp(self):
        import modrinth_store
        self.ms = modrinth_store
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        os.makedirs(os.path.join(self.dir, "mods"))
        self.old = os.path.join(self.dir, "mods", "sodium-1.0.jar")
        with open(self.old, "wb") as f:
            f.write(b"vecchia")

        def fake_download(url, dest, ua, **kw):
            with open(dest, "wb") as f:
                f.write(b"nuova")
            return 5
        p = mock.patch.object(modrinth_store, "download_file", fake_download)
        p.start()
        self.addCleanup(p.stop)

    def _update(self):
        return self.ms.update_mod_file(self.dir, "sodium-1.0.jar", "mods",
                                       download_url="https://cdn.modrinth.com/data/x/sodium-2.0.jar",
                                       new_filename="sodium-2.0.jar", project_id="AANobbMI", version_number="2.0")

    def test_replace_failure_keeps_old_version(self):
        with mock.patch.object(self.ms.os, "replace", side_effect=PermissionError("[WinError 32] in uso")):
            res = self._update()
        self.assertFalse(res["success"])
        self.assertEqual(_read(self.old), "vecchia")
        self.assertEqual([f for f in os.listdir(os.path.join(self.dir, "mods"))], ["sodium-1.0.jar"])

    def test_success_replaces_old_version(self):
        res = self._update()
        self.assertTrue(res["success"], res)
        self.assertEqual(os.listdir(os.path.join(self.dir, "mods")), ["sodium-2.0.jar"])


class ReAddActiveServerTest(unittest.TestCase):
    """La cartella del server attivo aggiunta di nuovo aggiorna anche config.json (prima solo instances.json)."""

    def test_readd_active_folder_syncs_config(self):
        import instance_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        inst_file, cfg_file, a = os.path.join(d, "instances.json"), os.path.join(d, "config.json"), os.path.join(d, "A")
        os.makedirs(a)
        with open(inst_file, "w", encoding="utf-8") as f:
            json.dump([{"id": "a", "name": "A", "server_dir": a, "server_port": 25565,
                        "server_run_bat": "run.bat", "server_command": "java -jar server.jar nogui",
                        "is_active": True}], f)

        class FakeManager:
            state = "STOPPED"
            config = {"server_dir": a, "server_port": 25565}

            def save_config(self):
                pass
        m = FakeManager()
        with mock.patch.object(instance_manager, "INSTANCES_FILE", inst_file), \
                mock.patch.object(instance_manager, "CONFIG_FILE", cfg_file):
            m.state = "ONLINE"
            res = instance_manager.add_instance("A", a, "run.bat", "java -jar server.jar nogui", 25570, manager=m)
            self.assertFalse(res["success"])   # a server acceso la porta non cambia
            m.state = "STOPPED"
            res = instance_manager.add_instance("A", a, "run.bat", "java -jar server.jar nogui", 25570, manager=m)
        self.assertTrue(res["success"], res)
        self.assertEqual(m.config["server_port"], 25570)


class ChatDoesNotFakeCrashTest(unittest.TestCase):
    """Una frase scritta in chat non fa prendere lo stop di un server riagganciato per un crash."""

    def test_crash_marks_only_from_server_lines(self):
        import server_manager as sm
        with tempfile.TemporaryDirectory() as td:
            m = sm.ServerManager(config_path=os.path.join(td, "config.json"))
            m.running = False
            m._parse_log_line("[12:00:00] [Server thread/INFO]: <Bob> Crash report saved to ciao")
            m._parse_log_line("[12:00:01] [Async Chat Thread - #0/INFO]: <Bob> Considering it to be crashed")
            self.assertFalse(m._mc_crash_seen)
            m._parse_log_line("[12:01:00] [Server thread/INFO]: Stopping the server")
            self.assertTrue(m._mc_stop_seen)
            m._parse_log_line("[12:02:00] [Server thread/ERROR]: This crash report has been saved to: C:\\x.txt")
            self.assertTrue(m._mc_crash_seen)


class FileManagerServerPropertiesTest(unittest.TestCase):
    """server.properties salvato dal file manager: porta controllata come nelle altre schede."""

    def test_reserved_port_refused_and_valid_port_remembered(self):
        from fastapi import HTTPException
        import app as app_mod
        from routes import files as files_routes
        with tempfile.TemporaryDirectory() as td:
            props = os.path.join(td, "server.properties")
            with open(props, "w", encoding="utf-8") as f:
                f.write("server-port=25565\n")
            with mock.patch("routes.files.verify_admin_access"), \
                    mock.patch("routes.files.get_server_dir_path", return_value=td), \
                    mock.patch("routes.files.request_minecraft_port_sync") as sync, \
                    mock.patch.object(app_mod.manager, "remember_server_port") as remember, \
                    mock.patch.object(app_mod.manager, "get_server_port", return_value=25570), \
                    mock.patch.object(app_mod.backup_mgr, "is_running", False):
                with self.assertRaises(HTTPException) as ctx:
                    files_routes.api_files_save(app_mod.SaveFileRequest(path="server.properties",
                                                                        content="server-port=80\n"), None)
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertEqual(_read(props), "server-port=25565\n")
                files_routes.api_files_save(app_mod.SaveFileRequest(path="/server.properties",
                                                                    content="server-port=25570\n"), None)
                remember.assert_called_once_with(25570)
                sync.assert_called_once()
                # Un altro file con lo stesso nome in una sottocartella non è il server.properties del server
                os.makedirs(os.path.join(td, "config"))
                files_routes.api_files_save(app_mod.SaveFileRequest(path="config/server.properties",
                                                                    content="server-port=80\n"), None)
            self.assertEqual(_read(props), "server-port=25570\n")


class BackupOldTimestampTest(unittest.TestCase):
    """Un file con la data prima del 1980 non fa più fallire tutto il backup (lo ZIP non accetta quelle date)."""

    def test_backup_with_1970_file_completes(self):
        import zipfile
        import backup_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        srv, desk = os.path.join(d, "Server"), os.path.join(d, "desk")
        os.makedirs(os.path.join(srv, "world"))
        os.makedirs(desk)
        old = os.path.join(srv, "libreria_vecchia.txt")
        with open(old, "w", encoding="utf-8") as f:
            f.write("data zero")
        os.utime(old, (86400, 86400))   # 2 gennaio 1970
        with open(os.path.join(srv, "world", "level.dat"), "wb") as f:
            f.write(b"mondo")
        mgr = backup_manager.BackupManager(srv, desktop_dir=desk)
        self.assertEqual(mgr.start_backup(is_server_stopped=True)["status"], "success")
        for _ in range(400):
            if not mgr.is_running:
                break
            time.sleep(0.05)
        self.assertFalse(mgr.is_running)
        self.assertEqual(mgr.progress["percent"], 100, mgr.progress.get("status"))
        with zipfile.ZipFile(mgr.target_path) as zf:
            info = zf.getinfo("libreria_vecchia.txt")
            self.assertEqual(info.date_time[0], 1980)
            self.assertEqual(zf.read("libreria_vecchia.txt"), b"data zero")


class SettingsRunBatSyncTest(unittest.TestCase):
    """File di avvio cambiato nelle Impostazioni: salvato anche nel server attivo dell'elenco."""

    def test_run_bat_from_settings_reaches_active_instance(self):
        import app as app_mod
        with tempfile.TemporaryDirectory() as td:
            cur_dir = app_mod.manager.config.get("server_dir") or ""
            new_bat = os.path.join(cur_dir or td, "avvio_nuovo.bat")
            with mock.patch.object(app_mod, "verify_admin_access"), \
                    mock.patch.object(app_mod.manager, "save_config"), \
                    mock.patch.object(app_mod.manager, "_remember_active_instance") as remember, \
                    mock.patch.dict(app_mod.manager.config, {}, clear=False):
                app_mod.update_config(app_mod.ConfigUpdateRequest(server_dir=cur_dir, server_run_bat=new_bat),
                                      mock.MagicMock(headers={}))
            remember.assert_any_call("server_run_bat", new_bat)


class RunBatEncodingTest(unittest.TestCase):
    """run.bat salvato nella codifica di Windows: la RAM cambiata dal pannello non toglie le lettere accentate e il
    percorso arriva a Java giusto."""

    def test_accented_run_bat_kept_on_ram_change(self):
        import server_manager as sm
        from platform_utils import script_encoding
        with tempfile.TemporaryDirectory() as td:
            srv = os.path.join(td, "srv")
            os.makedirs(srv)
            original = '@echo off\r\necho Avvio però\r\njava -Xmx2G -jar "C:\\Niccolò\\server.jar" nogui\r\npause\r\n'
            raw = original.encode("cp850")
            self.assertRaises(UnicodeDecodeError, raw.decode, "utf-8")
            bat = os.path.join(srv, "run.bat")
            with open(bat, "wb") as f:
                f.write(raw)
            enc = script_encoding(raw)
            expected_jar = original.encode("cp850").decode(enc).split('"')[1]
            m = sm.ServerManager(config_path=os.path.join(td, "config.json"))
            m.running = False
            m.config.update({"server_dir": srv, "server_run_bat": bat, "server_command": ""})
            self.assertIn(expected_jar, m.get_launch_command())
            with mock.patch.object(m, "_host_ram_gb", return_value=16), mock.patch.object(m, "save_config"):
                res = m.save_jvm_tuning(4, False)
            self.assertEqual(res["status"], "success", res)
            with open(bat, "rb") as f:
                after = f.read()
            self.assertIn("Avvio però".encode("cp850"), after)
            self.assertIn('"C:\\Niccolò\\server.jar"'.encode("cp850"), after)
            self.assertIn(b"-Xmx4G", after)
            self.assertNotIn(b"-Xmx2G", after)


class DetectVersionAfterUpgradeTest(unittest.TestCase):
    """Server aggiornato con la versione vecchia ancora nella cartella: si riconosce quella che parte davvero."""

    def _mkdir(self, *parts):
        os.makedirs(os.path.join(*parts), exist_ok=True)

    def test_forge_uses_version_in_run_bat(self):
        import instance_manager
        with tempfile.TemporaryDirectory() as td:
            lib = os.path.join(td, "libraries", "net", "minecraftforge", "forge")
            for v in ("1.20.1-47.2.0", "1.20.4-49.0.30", "1.21.1-52.0.1"):
                self._mkdir(lib, v)
            with open(os.path.join(td, "run.bat"), "w", encoding="utf-8") as f:
                f.write("java @user_jvm_args.txt @libraries/net/minecraftforge/forge/1.20.4-49.0.30/win_args.txt %*\n")
            det = instance_manager.detect_server_details(td)
        self.assertEqual((det["server_type"], det["mc_version"]), ("forge", "1.20.4"))

    def test_neoforge_without_script_uses_newest(self):
        import instance_manager
        with tempfile.TemporaryDirectory() as td:
            lib = os.path.join(td, "libraries", "net", "neoforged", "neoforge")
            for v in ("20.4.237", "21.1.77", "21.10.3"):
                self._mkdir(lib, v)
            det = instance_manager.detect_server_details(td)
        self.assertEqual((det["server_type"], det["mc_version"]), ("neoforge", "1.21.10"))

    def test_paper_two_jars(self):
        import instance_manager
        with tempfile.TemporaryDirectory() as td:
            for name in ("paper-1.20.4-499.jar", "paper-1.21.1-100.jar"):
                with open(os.path.join(td, name), "wb") as f:
                    f.write(b"x")
            det = instance_manager.detect_server_details(td)
        self.assertEqual((det["server_type"], det["mc_version"]), ("paper", "1.21.1"))


class StorageAndCrashListTest(unittest.TestCase):
    """Spazio su disco solo con il PIN; file eliminabili contati come la pulizia; nessun crash senza server."""

    def test_storage_needs_pin(self):
        from fastapi import HTTPException
        import app as app_mod
        with mock.patch.object(app_mod, "verify_admin_access",
                               side_effect=HTTPException(status_code=401, detail="PIN")), \
                mock.patch.object(app_mod.manager, "get_storage_breakdown") as walk:
            with self.assertRaises(HTTPException) as ctx:
                app_mod.api_get_storage(None)
        self.assertEqual(ctx.exception.status_code, 401)
        walk.assert_not_called()   # senza PIN non si scorre nemmeno la cartella

    def test_cleanable_matches_clean_and_no_crashes_without_server(self):
        import server_manager as sm
        with tempfile.TemporaryDirectory() as td:
            srv = os.path.join(td, "srv")
            os.makedirs(os.path.join(srv, "config"))
            for rel in ("java_pid1.hprof", os.path.join("config", "java_pid2.hprof")):
                with open(os.path.join(srv, rel), "wb") as f:
                    f.write(b"x" * (1024 * 1024))
            m = sm.ServerManager(config_path=os.path.join(td, "config.json"))
            m.running = False
            m.config["server_dir"] = srv
            promised = m.get_storage_breakdown()["cleanable_mb"]
            with mock.patch.object(m, "add_log"):
                freed = m.clean_old_logs()["freed_mb"]
            self.assertEqual(promised, freed)
            self.assertEqual(promised, 1.0)
            # Nessun server collegato: niente rapporti presi dalla cartella del programma
            os.makedirs(os.path.join(td, "crash-reports"))
            with open(os.path.join(td, "crash-reports", "crash-1.txt"), "w", encoding="utf-8") as f:
                f.write("Description: prova\n")
            m.config["server_dir"] = ""
            cwd = os.getcwd()
            os.chdir(td)
            try:
                self.assertEqual(m.scan_crash_reports(), [])
            finally:
                os.chdir(cwd)


class InstallerReportsLockedFilesTest(unittest.TestCase):
    """Installer: un file non sostituito nemmeno rinominando quello vecchio viene segnalato, non ignorato."""

    def test_second_extract_failure_is_recorded_and_shown(self):
        with open(os.path.join(ROOT, "Installer.cs"), encoding="utf-8") as f:
            src = f.read()
        fallback = src[src.index("string oldTemp = fullPath"):src.index("report(70,", src.index("string oldTemp = fullPath"))]
        self.assertIn("notUpdated.Add(entry.FullName)", fallback)
        self.assertNotRegex(fallback, r"catch\s*\{\s*\}")
        done = src[src.index("bw.RunWorkerCompleted"):]
        self.assertIn("if (notUpdated.Count > 0)", done[:done.index("ShowStep(5)")])


class BackupDownloadUnknownIdTest(unittest.TestCase):
    """Un backup che non c'è più dà "non trovato", non il backup del server attivo con un altro nome."""

    def test_unknown_id_is_404_and_desktop_still_works(self):
        from fastapi import HTTPException
        import app as app_mod
        with tempfile.TemporaryDirectory() as td:
            main_zip = os.path.join(td, "Backup_Server.zip")
            with open(main_zip, "wb") as f:
                f.write(b"PK")
            cls = type(app_mod.backup_mgr)
            with mock.patch.object(app_mod, "verify_admin_access"), \
                    mock.patch.object(app_mod.backup_mgr, "list_available_backups", return_value=[]), \
                    mock.patch.object(cls, "target_path", new_callable=mock.PropertyMock, return_value=main_zip), \
                    mock.patch.object(cls, "target_filename", new_callable=mock.PropertyMock,
                                      return_value="Backup_Server.zip"):
                with self.assertRaises(HTTPException) as ctx:
                    app_mod.download_backup_item(None, id="cloud_vecchio_backup.zip")
                self.assertEqual(ctx.exception.status_code, 404)
                res = app_mod.download_backup_item(None, id="desktop")
                self.assertEqual(res.path, main_zip)


class BugCheck20261110Test(unittest.TestCase):
    """Difetti trovati nel controllo del 10/11/2026 (Store, backup con file illeggibile, cambio server dopo un crash)."""

    def test_store_does_not_take_an_addon_for_the_base_mod(self):
        # Prima "sodium-extra-....jar" valeva come Sodium: scheda "Installata", Disinstalla cancellava Sodium Extra
        # e l'avviso della dipendenza mancante non arrivava
        import modrinth_store as ms
        ok = [("sodium-fabric-0.6.0+mc1.21.1.jar", "sodium"), ("fabric-api-0.92.0+1.20.1.jar", "fabric-api"),
              ("fabricapi-0.92.jar", "fabric-api"), ("jei-1.20.1-forge-15.2.0.27.jar", "jei"),
              ("create-1.20.1-0.5.1.f.jar", "create"), ("lithium-fabric-mc1.21.1-0.13.0.jar", "lithium"),
              ("Sodium.jar", "sodium"), ("justenoughitems-15.jar.disabled", "Just Enough Items")]
        no = [("sodium-extra-fabric-0.6.0+mc1.21.1.jar", "sodium"), ("create_enchantment_industry-1.3.3.jar", "create"),
              ("jei-integration-1.0.jar", "jei"), ("createaddition-1.2.jar", "create")]
        for fname, name in ok:
            self.assertTrue(ms._file_is_project(fname, name), (fname, name))
        for fname, name in no:
            self.assertFalse(ms._file_is_project(fname, name), (fname, name))
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "mods"))
        extra = os.path.join(d, "mods", "sodium-extra-fabric-0.6.0+mc1.21.1.jar")
        with open(extra, "wb") as f:
            f.write(b"jar")
        self.assertIsNone(ms.is_project_installed_on_disk(d, "AANobbMI", "sodium", "Sodium", {}))
        self.assertIsNotNone(ms.is_project_installed_on_disk(d, "PtjYWJkn", "sodium-extra", "Sodium Extra", {}))
        version = {"dependencies": [{"project_id": "AANobbMI", "dependency_type": "required"}]}
        import io
        body = io.BytesIO(json.dumps([{"id": "AANobbMI", "slug": "sodium", "title": "Sodium"}]).encode("utf-8"))
        body.__enter__ = lambda *a: body
        body.__exit__ = lambda *a: None
        with mock.patch.object(ms.urllib.request, "urlopen", return_value=body):
            missing = ms.missing_required_dependencies(version, d, {})
        self.assertEqual([m["title"] for m in missing], ["Sodium"])
        self.assertTrue(os.path.isfile(extra))

    def _backup_dirs(self):
        import backup_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        server, desktop = os.path.join(d, "Mondo"), os.path.join(d, "Desktop")
        os.makedirs(os.path.join(server, "world"))
        os.makedirs(desktop)
        with open(os.path.join(server, "server.properties"), "w", encoding="utf-8") as f:
            f.write("server-port=25570\n")
        return backup_manager, backup_manager.BackupManager(server, desktop), server

    def _wait(self, bm):
        for _ in range(400):
            if not bm.is_running:
                return
            time.sleep(0.05)
        self.fail("operazione non finita")

    def test_backup_drops_a_file_that_stops_reading_halfway(self):
        # Prima la parte letta restava nello ZIP come file intero e il ripristino la metteva al posto di quello buono
        import builtins
        bmod, bm, server = self._backup_dirs()
        level = os.path.join(server, "world", "level.dat")
        good = b"DATI-BUONI-" * 300000
        with open(level, "wb") as f:
            f.write(good)
        real_open = builtins.open

        class Flaky:
            def __init__(self, f):
                self.f, self.n = f, 0

            def read(self, n=-1):
                self.n += 1
                if self.n > 1:
                    raise PermissionError(13, "file bloccato")
                return self.f.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

        def fake_open(p, mode="r", *a, **k):
            f = real_open(p, mode, *a, **k)
            return Flaky(f) if mode == "rb" and str(p).endswith("level.dat") else f

        with mock.patch.object(bmod, "open", fake_open, create=True):
            self.assertEqual(bm.start_backup(is_server_stopped=True).get("status"), "success")
            self._wait(bm)
        self.assertEqual(bm.progress.get("skipped_files"), ["world/level.dat"])
        with zipfile.ZipFile(bm.target_path) as zf:
            self.assertIsNone(zf.testzip())
            self.assertNotIn("world/level.dat", zf.namelist())
            self.assertIn("server.properties", zf.namelist())
        self.assertEqual(bm.start_restore(is_server_stopped=True).get("status"), "success")
        self._wait(bm)
        self.assertFalse(bm.progress.get("error"), bm.progress)
        with open(level, "rb") as f:
            self.assertEqual(f.read(), good)   # il file buono resta al suo posto

    def test_restore_skips_files_the_backup_marked_as_unread(self):
        # Backup fatti fino alla 4.24.0: il file non letto può essere nello ZIP tagliato a metà
        bmod, bm, server = self._backup_dirs()
        level = os.path.join(server, "world", "level.dat")
        with open(level, "wb") as f:
            f.write(b"mondo intero")
        with zipfile.ZipFile(bm.target_path, "w") as zf:
            zf.writestr("server.properties", "server-port=25570\n")
            zf.writestr("world/level.dat", b"mondo")
            zf.writestr(bmod.BACKUP_INFO_NAME, json.dumps({"format": 2, "server_dir": server,
                                                             "skipped": ["world/level.dat"]}))
        self.assertEqual(bm.start_restore(is_server_stopped=True).get("status"), "success")
        self._wait(bm)
        self.assertFalse(bm.progress.get("error"), bm.progress)
        with open(level, "rb") as f:
            self.assertEqual(f.read(), b"mondo intero")

    def test_switching_server_forgets_the_crash_of_the_previous_one(self):
        # Prima lo stato restava CRASHED e il riavvio automatico in attesa accendeva il server appena scelto
        import instance_manager
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        inst_file, cfg_file = os.path.join(d, "instances.json"), os.path.join(d, "config.json")
        a, b = os.path.join(d, "A"), os.path.join(d, "B")
        os.makedirs(a)
        os.makedirs(b)
        with open(inst_file, "w", encoding="utf-8") as f:
            json.dump([{"id": "a", "server_dir": a, "is_active": True},
                       {"id": "b", "server_dir": b, "is_active": False}], f)

        class FakeManager:
            def __init__(self):
                self.lock = threading.RLock()
                self.state = "CRASHED"
                self.config = {"server_dir": a}
                self.crash_history = [{"timestamp": time.time()}]
                self.crash_countdown = 5
                self.auto_restart_paused = True

            def save_config(self):
                pass
        m = FakeManager()
        with mock.patch.object(instance_manager, "INSTANCES_FILE", inst_file), \
                mock.patch.object(instance_manager, "CONFIG_FILE", cfg_file):
            # Stesso server (riallineamento dopo una modifica): il crash resta
            self.assertTrue(instance_manager.switch_instance("a", manager=m).get("success"))
            self.assertEqual((m.state, m.crash_countdown, len(m.crash_history)), ("CRASHED", 5, 1))
            self.assertTrue(instance_manager.switch_instance("b", manager=m).get("success"))
        self.assertEqual((m.state, m.crash_countdown, m.crash_history, m.auto_restart_paused),
                         ("STOPPED", 0, [], False))


class Point1BugfixesTest(unittest.TestCase):
    """Test di regressione per i 5 bug operativi del punto 1."""

    def test_file_manager_upload_subfolder_and_auth_download(self):
        import asyncio
        import file_manager
        with open(os.path.join(ROOT, "routes", "files.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('async def api_files_upload(request: Request, filename: str, path: str = "", subpath: str = "",', src)
        self.assertIn('target_rel = path or subpath or ""', src)

        # Verifica reale dell'upload in sottocartella con path e subpath
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        sub = os.path.join(d, "plugins", "sub")
        os.makedirs(sub)

        class FakeReq:
            def __init__(self, payload: bytes):
                self._payload = payload

            async def stream(self):
                yield self._payload

        async def _save(req, dst):
            total = 0
            with open(dst, "wb") as out:
                async for chunk in req.stream():
                    out.write(chunk)
                    total += len(chunk)
            return total

        node = next(n for n in ast.parse(src).body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "api_files_upload")
        node.decorator_list = []
        ns = {
            "os": os,
            "Request": object,
            "HTTPException": RuntimeError,
            "verify_admin_access": lambda r: None,
            "backup_mgr": mock.Mock(is_running=False),
            "get_server_dir_path": lambda: d,
            "file_manager": file_manager,
            "save_upload": _save,
            "Optional": Optional,
            "_refuse_if_server_switched": lambda i: None,
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), "routes/files.py", "exec"), ns)
        fn = ns["api_files_upload"]
        asyncio.run(fn(FakeReq(b"via-path"), filename="a.txt", path="plugins/sub"))
        asyncio.run(fn(FakeReq(b"via-subpath"), filename="b.txt", subpath="plugins/sub"))
        self.assertTrue(os.path.isfile(os.path.join(sub, "a.txt")))
        self.assertTrue(os.path.isfile(os.path.join(sub, "b.txt")))
        self.assertFalse(os.path.exists(os.path.join(d, "a.txt")))
        self.assertFalse(os.path.exists(os.path.join(d, "b.txt")))

        with open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("/api/files/upload?path=${encodeURIComponent(currentFileManagerPath)}", js)
        self.assertIn("async function downloadFileManagerItem(relPath, filename)", js)
        self.assertNotIn('<a href="/api/files/download?subpath=', js)

    def test_crash_banner_safe_after_paused_state(self):
        with open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        i = js.index("// 2. Crash Banner")
        block = js[i:i + 900]
        self.assertIn("const cp = data.crash_protection || {};", block)
        self.assertNotIn("countdownVal.textContent", block)

    def test_installer_preserves_home_gateway_proof_key_and_launcher_kills_python_dir(self):
        with open(os.path.join(ROOT, "Installer.cs"), encoding="utf-8") as f:
            inst = f.read()
        blk = inst[inst.index("// Write launcher_config.json"):inst.index("File.WriteAllText(launcherCfgPath")]
        self.assertIn('ReadConfigString(oldCfg, "home_gateway")', blk)
        self.assertIn('ReadConfigString(oldCfg, "proof_key")', blk)
        self.assertIn('\\"home_gateway\\"', blk)
        self.assertIn('\\"proof_key\\"', blk)

        with open(os.path.join(ROOT, "Launcher.cs"), encoding="utf-8") as f:
            lch = f.read()
        kstart = lch.index("static void KillPythonBackend()")
        kbody = lch[kstart:kstart + 1500]
        self.assertIn('Path.Combine(appDir, "python")', kbody)
        self.assertIn('Path.Combine(appDir, "runtime")', kbody)

    def test_restore_sets_worker_thread_and_rolls_back_cleanup_phase(self):
        import backup_manager as bmod
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        srv = os.path.join(d, "server")
        os.makedirs(os.path.join(srv, "world"))
        os.makedirs(os.path.join(srv, "extra_a"))
        os.makedirs(os.path.join(srv, "extra_b"))
        with open(os.path.join(srv, "server.properties"), "w", encoding="utf-8") as f:
            f.write("server-port=25565\n")
        extra_a_file = os.path.join(srv, "extra_a", "new1.txt")
        extra_b_file = os.path.join(srv, "extra_b", "new2.txt")
        with open(extra_a_file, "wb") as f:
            f.write(b"extra-a-content")
        with open(extra_b_file, "wb") as f:
            f.write(b"extra-b-content")

        desktop = os.path.join(d, "desktop")
        os.makedirs(desktop)
        bm = bmod.BackupManager(srv, desktop)
        with zipfile.ZipFile(bm.target_path, "w") as zf:
            zf.writestr("server.properties", "server-port=25565\n")
            zf.writestr(bmod.BACKUP_INFO_NAME, json.dumps({"format": 2, "server_dir": srv}))

        real_rmdir = bmod.os.rmdir
        cancelled = {"done": False}

        def cancel_after_first_rmdir(path):
            real_rmdir(path)
            if not cancelled["done"]:
                cancelled["done"] = True
                bm.cancel_requested = True

        with mock.patch.object(bmod.os, "rmdir", side_effect=cancel_after_first_rmdir):
            res = bm.start_restore(is_server_stopped=True)
            self.assertEqual(res.get("status"), "success")
            self.assertIsNotNone(bm._worker_thread)
            bm._worker_thread.join(timeout=10)
            self.assertFalse(bm._worker_thread.is_alive())

        self.assertTrue(cancelled["done"])
        self.assertEqual(bm.progress.get("status"), bmod.RESTORE_CANCELLED_MSG)
        self.assertTrue(os.path.isfile(extra_a_file))
        self.assertTrue(os.path.isfile(extra_b_file))
        with open(extra_a_file, "rb") as f:
            self.assertEqual(f.read(), b"extra-a-content")
        with open(extra_b_file, "rb") as f:
            self.assertEqual(f.read(), b"extra-b-content")
        self.assertFalse(os.path.isfile(bm._restore_marker_path()))

    def test_mod_updates_cache_isolated_by_loader_and_version(self):
        import modrinth_store as ms
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        mods_dir = os.path.join(d, "mods")
        os.makedirs(mods_dir)
        jar_path = os.path.join(mods_dir, "demo-1.0.jar")
        with open(jar_path, "wb") as f:
            f.write(b"demo-jar-bytes")
        sha1 = ms.calculate_file_sha1(jar_path)

        class FakeResp:
            def __init__(self, body: bytes):
                self._body = body

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        def fake_urlopen(req, timeout=15):
            payload = json.loads(req.data.decode("utf-8"))
            loader_tag = payload["loaders"][0]
            ver_tag = payload["game_versions"][0]
            resp = {
                sha1: {
                    "project_id": "proj1",
                    "version_number": f"2.0-{loader_tag}-{ver_tag}",
                    "files": [{
                        "primary": True,
                        "filename": f"demo-2.0-{loader_tag}.jar",
                        "url": f"https://cdn.modrinth.com/data/proj1/demo-2.0-{loader_tag}.jar",
                        "size": 123,
                        "hashes": {"sha1": "0" * 40},
                    }],
                }
            }
            return FakeResp(json.dumps(resp).encode("utf-8"))

        ms.invalidate_updates_cache(d)
        with mock.patch.object(ms.urllib.request, "urlopen", side_effect=fake_urlopen):
            res_fabric = ms.check_installed_mods_updates(d, loader="fabric", mc_version="1.21.1", force=False)
            res_forge = ms.check_installed_mods_updates(d, loader="forge", mc_version="1.20.1", force=False)
            res_fabric_cached = ms.get_cached_or_check_updates(d, loader="fabric", mc_version="1.21.1", force=False)

        self.assertEqual(res_fabric["updates"][0]["version_number"], "2.0-fabric-1.21.1")
        self.assertEqual(res_forge["updates"][0]["version_number"], "2.0-forge-1.20.1")
        self.assertEqual(res_fabric_cached["updates"][0]["version_number"], "2.0-fabric-1.21.1")

        ms.invalidate_updates_cache(d)
        norm_d = os.path.normcase(os.path.abspath(d))
        self.assertFalse(any(isinstance(k, tuple) and k[0] == norm_d for k in ms.MOD_UPDATES_CACHE))

        with open(os.path.join(ROOT, "routes", "mods.py"), encoding="utf-8") as f:
            mods_src = f.read()
        self.assertGreaterEqual(mods_src.count("modrinth_store.invalidate_updates_cache("), 4)
        with open(os.path.join(ROOT, "routes", "store.py"), encoding="utf-8") as f:
            store_src = f.read()
        self.assertIn("installed_loader=inst_loader", store_src)
        self.assertIn("installed_mc_version=inst_version", store_src)

    def test_rcon_password_preserved_with_crlf_and_backslashes(self):
        import re
        from platform_utils import encode_like, read_text_keep_encoding, write_bytes_atomic
        with open(os.path.join(ROOT, "routes", "properties_metrics.py"), encoding="utf-8") as f:
            src = f.read()

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        props_path = os.path.join(d, "server.properties")
        secret_pw = r"my\1pass\!end\g<0>"
        with open(props_path, "wb") as f:
            f.write(f"server-port=25565\r\nrcon.password={secret_pw}\r\nmotd=Old\r\n".encode("utf-8"))

        node = next(n for n in ast.parse(src).body
                    if isinstance(n, ast.FunctionDef) and n.name == "api_save_server_properties")
        node.decorator_list = []
        fake_mgr = mock.Mock(config={"server_dir": d}, state="STOPPED")
        fake_mgr.get_server_port.return_value = 25565
        ns = {
            "os": os,
            "re": re,
            "Request": object,
            "SavePropertiesRequest": object,
            "HTTPException": RuntimeError,
            "verify_admin_access": lambda r: None,
            "backup_mgr": mock.Mock(is_running=False),
            "manager": fake_mgr,
            "_validate_raw_server_port": lambda raw: None,
            "_refuse_if_server_switched": lambda i: None,
            "write_bytes_atomic": write_bytes_atomic,
            "encode_like": encode_like,
            "_read_props_text": lambda p: read_text_keep_encoding(p)[0],
            "request_minecraft_port_sync": lambda: None,
            "minecraft_port_error": lambda p: None,
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), "routes/properties_metrics.py", "exec"), ns)
        req = mock.Mock(raw="server-port=25565\r\nrcon.password=********\r\nmotd=New\r\n", properties=None)
        res = ns["api_save_server_properties"](req, None)
        self.assertEqual(res.get("status"), "ok")
        with open(props_path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f]
        self.assertIn(f"rcon.password={secret_pw}", lines)
        self.assertIn("motd=New", lines)
        self.assertNotIn("rcon.password=********", lines)


if __name__ == "__main__":
    unittest.main()
