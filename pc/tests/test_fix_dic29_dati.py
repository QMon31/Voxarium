"""Estrazione degli ZIP, cancellazione delle cartelle, stima e copia dei backup su Google Drive, elenco dei server, versione
riconosciuta nelle cartelle, Store ed elenchi delle versioni. Nessuna richiesta in rete e solo cartelle temporanee."""
import errno
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import backup_manager  # noqa: E402
import file_manager as fm  # noqa: E402
import instance_manager as im  # noqa: E402
import modrinth_store as ms  # noqa: E402
import server_installer as si  # noqa: E402
from platform_utils import CONFIG_NOT_SAVED_MSG  # noqa: E402


class _Resp(io.BytesIO):
    headers = {}


def _disk_full(*a, **k):
    raise OSError(errno.ENOSPC, "No space left on device")


class _TempDirTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="csm_test_")
        self.addCleanup(self._clean)

    def _clean(self):
        for root, _dirs, files in os.walk(self.d):
            for f in files:
                os.chmod(os.path.join(root, f), stat.S_IWRITE | stat.S_IREAD)
        shutil.rmtree(self.d, True)

    def _write(self, rel, data="x"):
        p = os.path.join(self.d, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p

    def _read(self, rel):
        with open(os.path.join(self.d, *rel.split("/")), "rb") as f:
            return f.read()

    def _zip(self, rel, files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, data in files:
                z.writestr(name, data)
        return self._write(rel, buf.getvalue())


class UnzipTest(_TempDirTest):
    def test_damaged_zip_leaves_existing_files(self):
        self._write("a.txt", "vecchio a")
        self._write("server.properties", "vecchio" * 100)
        p = self._zip("x.zip", [("a.txt", "nuovo a"), ("server.properties", "N" * 5000)])
        with open(p, "rb") as f:
            data = bytearray(f.read())
        data[data.index(b"N" * 100) + 50] ^= 1
        with open(p, "wb") as f:
            f.write(data)
        self.assertFalse(fm.unzip_archive(self.d, "x.zip")["success"])
        self.assertEqual((self._read("a.txt"), self._read("server.properties")), (b"vecchio a", b"vecchio" * 100))
        self.assertEqual(sorted(os.listdir(self.d)), ["a.txt", "server.properties", "x.zip"])

    def test_disk_full_leaves_existing_files(self):
        self._write("a.txt", "vecchio")
        self._zip("x.zip", [("a.txt", "nuovo")])
        with mock.patch.object(zipfile.shutil, "copyfileobj", _disk_full):
            self.assertFalse(fm.unzip_archive(self.d, "x.zip")["success"])
        self.assertEqual(self._read("a.txt"), b"vecchio")
        self.assertEqual(sorted(os.listdir(self.d)), ["a.txt", "x.zip"])

    def test_extracts_and_replaces_inside_the_server_only(self):
        srv = os.path.join(self.d, "srv")
        self._write("srv/sub/config/a.txt", "vecchio")
        self._write("srv/sub/altro.txt", "resta")
        self._zip("srv/sub/x.zip", [("config/a.txt", "nuovo"), ("mods/b.jar", "b"), ("vuota/", ""), ("../../../fuori.txt", "no")])
        res = fm.unzip_archive(srv, "sub/x.zip")
        self.assertTrue(res["success"], res)
        self.assertIn("(3 elementi estratti)", res["message"])
        self.assertEqual((self._read("srv/sub/config/a.txt"), self._read("srv/sub/mods/b.jar"), self._read("srv/sub/altro.txt")),
                         (b"nuovo", b"b", b"resta"))
        self.assertEqual(sorted(os.listdir(os.path.join(srv, "sub"))), ["altro.txt", "config", "mods", "vuota", "x.zip"])
        self.assertFalse([f for _r, _d, fs in os.walk(self.d) for f in fs if f == "fuori.txt"])

    def test_file_held_open_is_still_replaced(self):
        """Paper acceso tiene aperto server.properties: su Windows lo scambio non riesce, la scrittura sì."""
        self._write("a.txt", "vecchio e più lungo")
        self._zip("x.zip", [("a.txt", "nuovo")])
        with mock.patch.object(fm.os, "replace", side_effect=PermissionError(13, "in uso")):
            self.assertTrue(fm.unzip_archive(self.d, "x.zip")["success"])
        self.assertEqual(self._read("a.txt"), b"nuovo")


class InterruptedUnzipTest(_TempDirTest):
    def test_leftover_is_removed_and_never_backed_up(self):
        """Programma chiuso a metà estrazione: la cartella provvisoria non resta per sempre e non va nel backup."""
        self._write(fm.UNZIP_STAGING_DIR + "/world/vecchio.dat")
        self.assertTrue(backup_manager._is_excluded_from_backup(fm.UNZIP_STAGING_DIR + "/world/vecchio.dat", False))
        self._zip("x.zip", [("world/a.dat", b"1")])
        self.assertTrue(fm.unzip_archive(self.d, "x.zip")["success"])
        self.assertEqual(sorted(os.listdir(self.d)), ["world", "x.zip"])
        self.assertEqual(os.listdir(os.path.join(self.d, "world")), ["a.dat"])

    @unittest.skipIf(os.name == "nt", "permessi e collegamenti di Linux")
    def test_linux_keeps_mode_and_links(self):
        script = self._write("start.sh", "old")
        os.chmod(script, 0o755)
        real = self._write("vero.txt", "old")
        os.symlink(real, os.path.join(self.d, "link.txt"))
        self._zip("x.zip", [("start.sh", b"new"), ("link.txt", b"new")])
        self.assertTrue(fm.unzip_archive(self.d, "x.zip")["success"])
        self.assertEqual(os.stat(script).st_mode & 0o777, 0o755)
        self.assertTrue(os.path.islink(os.path.join(self.d, "link.txt")))
        self.assertEqual(self._read("vero.txt"), b"new")


class DeleteReadOnlyTest(_TempDirTest):
    def test_folder_and_file_read_only(self):
        for n in ("a.txt", "b.txt", "c.txt"):
            self._write("cart/" + n)
        os.chmod(os.path.join(self.d, "cart", "b.txt"), stat.S_IREAD)
        os.chmod(self._write("solo.txt"), stat.S_IREAD)
        for rel in ("cart", "solo.txt"):
            res = fm.delete_item(self.d, rel)
            self.assertTrue(res["success"], res)
        self.assertEqual(os.listdir(self.d), [])

    @unittest.skipUnless(os.name == "nt", "giunzioni di Windows")
    def test_junction_is_not_reported_as_deleted(self):
        self._write("vera/a.txt")
        link = os.path.join(self.d, "link")
        subprocess.run(["cmd", "/c", "mklink", "/J", link, os.path.join(self.d, "vera")], check=True, capture_output=True)
        res = fm.delete_item(self.d, "link")
        self.assertEqual(res["success"], not os.path.lexists(link))
        self.assertEqual(self._read("vera/a.txt"), b"x")
        if os.path.lexists(link):
            os.rmdir(link)


class CloudBackupTest(_TempDirTest):
    def setUp(self):
        super().setUp()
        self._write("srv/world/level.dat", os.urandom(300000))
        self.cloud = os.path.join(self.d, "cloud")
        self.desk = os.path.join(self.d, "desk")
        os.makedirs(self.cloud)
        os.makedirs(self.desk)
        self.bm = backup_manager.BackupManager(os.path.join(self.d, "srv"), desktop_dir=self.desk)
        self.bm.cloud_sync_dir = self.cloud

    def test_old_cloud_copy_is_not_free_space(self):
        with open(self.bm._cloud_target(), "wb") as f:
            f.write(b"x" * 400000)
        with mock.patch.object(backup_manager.shutil, "disk_usage", return_value=types.SimpleNamespace(free=100000)):
            self.assertFalse(self.bm.estimate_backup()["cloud_fits"])
        with mock.patch.object(backup_manager.shutil, "disk_usage", return_value=types.SimpleNamespace(free=2 * 1024 ** 3)):
            est = self.bm.estimate_backup()
        self.assertEqual((est["cloud_fits"], est["cloud_free_gb"]), (True, 2.0))

    def _backup(self, copy):
        put = self.bm._put_in_place

        def put_and_unplug(*a):
            res = put(*a)
            shutil.rmtree(self.cloud)
            return res
        with mock.patch.object(self.bm, "_put_in_place", put_and_unplug):
            self.bm.start_backup(True, copy_to_cloud=copy)
            self.bm._worker_thread.join(30)
        return self.bm.progress

    def test_drive_gone_during_backup_is_reported(self):
        p = self._backup(True)
        self.assertEqual((p["phase"], p["cloud_synced"], p["cloud_error"]),
                         ("done", False, "cartella di Google Drive non raggiungibile"))
        self.assertIn("ma la copia su Google Drive non è riuscita", p["status"])

    def test_no_warning_when_copy_not_requested(self):
        self.assertIsNone(self._backup(False)["cloud_error"])


class InstancesNotSavedTest(_TempDirTest):
    def setUp(self):
        super().setUp()
        self.file = self._write("instances.json", json.dumps([
            {"id": "a", "name": "A", "server_dir": os.path.join(self.d, "A"), "is_active": True},
            {"id": "b", "name": "B", "server_dir": os.path.join(self.d, "B"), "is_active": False}]))
        for n in "ABC":
            os.makedirs(os.path.join(self.d, n))
        for name, value in (("INSTANCES_FILE", self.file), ("CONFIG_FILE", os.path.join(self.d, "config.json"))):
            p = mock.patch.object(im, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.m = types.SimpleNamespace(state="STOPPED", config={"server_dir": os.path.join(self.d, "A")}, save_config=lambda: True)

    def test_error_when_the_list_is_not_written(self):
        c = os.path.join(self.d, "C")
        with mock.patch.object(im, "write_json_atomic", _disk_full):
            for res in (im.switch_instance("b", manager=self.m), im.add_instance("C", c, manager=self.m),
                        im.add_instance("C", c, set_active=True, manager=self.m),
                        im.update_instance("a", {"name": "Z"}, manager=self.m),
                        im.update_instance("b", {"name": "Z"}, manager=self.m), im.delete_instance("b")):
                self.assertEqual(res, {"success": False, "error": CONFIG_NOT_SAVED_MSG})
        self.assertEqual(self.m.config, {"server_dir": os.path.join(self.d, "A")})   # il server attivo non cambia

    def test_switch_undone_when_config_is_not_written(self):
        self.m.save_config = lambda: False
        self.assertEqual(im.switch_instance("b", manager=self.m), {"success": False, "error": CONFIG_NOT_SAVED_MSG})
        self.assertEqual(self.m.config, {"server_dir": os.path.join(self.d, "A")})
        self.assertEqual([i["is_active"] for i in im.load_instances_data()], [True, False])

    def test_success_when_written(self):
        self.assertTrue(im.add_instance("C", os.path.join(self.d, "C"), set_active=True, manager=self.m)["success"])
        self.assertTrue(im.update_instance("b", {"name": "Z"}, manager=self.m)["success"])
        self.assertTrue(im.delete_instance("a")["success"])
        self.assertEqual([i["name"] for i in im.load_instances_data()], ["Z", "C"])
        self.assertEqual(self.m.config["server_dir"], os.path.join(self.d, "C"))

    def test_installer_log_says_it(self):
        inst = si.ForgeServerInstaller(config_path=os.path.join(self.d, "config.json"))
        with mock.patch.object(im, "write_json_atomic", _disk_full):
            inst._finalize_config(os.path.join(self.d, "C"), "run.bat", "java", 25565, self.m)
        log = "\n".join(inst.log_lines)
        self.assertIn(CONFIG_NOT_SAVED_MSG, log)
        self.assertNotIn("registrata con successo", log)


class WindowsEncodingTest(_TempDirTest):
    """File salvati nella codifica di Windows: il nome del server, la cartella del mondo e le opzioni Java perdevano le
    lettere accentate."""

    def test_server_name_keeps_accents(self):
        self._write("server.properties", "server-port=25570\nmotd=Città è più\n".encode("cp1252"))
        res = im.detect_server_details(self.d)
        self.assertEqual((res["suggested_name"], res["server_port"]), ("Città è più", 25570))

    def test_world_spawn_read_from_accented_folder(self):
        import gzip
        import server_manager as sm
        self._write("server.properties", "level-name=Città\n".encode("cp1252"))
        self._write("Città/level.dat", gzip.compress(b"\x0a\x00\x00\x00"))
        nbt = {"Data": {"SpawnX": 1, "SpawnY": 2, "SpawnZ": 3}}
        with mock.patch.object(sm, "_read_nbt", return_value=nbt):
            self.assertEqual(sm.read_world_spawn(self.d), (1, 2, 3))


class DetectVersionTest(_TempDirTest):
    def _detect(self):
        res = im.detect_server_details(self.d)
        return res["server_type"], res["mc_version"], res["confidence"]

    def _installer(self, build="47.1.106"):
        self._zip(f"forge-1.20.1-{build}-installer.jar", [("version.json", json.dumps({"id": f"1.20.1-forge-{build}"}))])

    def test_neoforge_1201(self):
        self._write("libraries/net/neoforged/forge/1.20.1-47.1.106/win_args.txt")
        self._write(im.DEFAULT_LAUNCH_SCRIPT, "java @libraries/net/neoforged/forge/1.20.1-47.1.106/win_args.txt")
        self._installer()
        self.assertEqual(self._detect(), ("neoforge", "1.20.1", "high"))

    def test_neoforge_folder_reused_for_another_version(self):
        self._write("libraries/net/neoforged/forge/1.20.1-47.1.106/win_args.txt")
        self._write("libraries/net/neoforged/neoforge/21.1.77/win_args.txt")
        self.assertEqual(self._detect(), ("neoforge", "1.21.1", "high"))
        self._write(im.DEFAULT_LAUNCH_SCRIPT, "java @libraries/net/neoforged/forge/1.20.1-47.1.106/win_args.txt")
        self.assertEqual(self._detect(), ("neoforge", "1.20.1", "high"))

    def test_installer_profile_is_not_a_minecraft_version(self):
        self._installer()
        self.assertEqual(self._detect()[1], "")
        self._zip("server.jar", [("version.json", json.dumps({"id": "26.4-snapshot-5"}))])
        self.assertEqual(self._detect(), ("vanilla", "26.4-snapshot-5", "high"))

    def _fabric(self, log, props=""):
        self._zip("fabric-server-launch.jar", [("install.properties", props)])
        self._write("logs/latest.log", log)
        return self._detect()

    def test_fabric_from_log(self):
        for v in ("1.21.1", "26.1.2", "26.3"):
            log = ("[main/INFO]: Fabric Loader version 0.18.4\n[main/INFO]: Java version 25.0.1\n"
                   f"[main/INFO]: Loading Minecraft {v} with Fabric Loader 0.18.4\n")
            self.assertEqual(self._fabric(log), ("fabric", v, "high"))
            self.assertEqual(self._fabric(f"[INFO]: Starting minecraft server version {v}\n"), ("fabric", v, "high"))
        self.assertEqual(self._fabric("[INFO]: Java version 25.0.1\n"), ("fabric", "", "medium"))

    def test_fabric_from_launch_jar(self):
        self.assertEqual(self._fabric("", "fabric-loader-version=0.18.4\r\ngame-version=26.1.2\r\n"), ("fabric", "26.1.2", "high"))


class StoreSearchLoadersTest(unittest.TestCase):
    def test_search_accepts_what_the_install_accepts(self):
        ms.invalidate_updates_cache()
        self.addCleanup(ms.invalidate_updates_cache)
        urls = []

        def urlopen(req, timeout=0):
            urls.append(ms.urllib.parse.unquote_plus(req.full_url))
            return _Resp(b'{"hits": [], "total_hits": 0}')
        expected = {"quilt": ["fabric", "quilt"], "paper": ["paper", "spigot", "purpur", "bukkit"], "Fabric": ["fabric"],
                    "spigot": ["spigot"], "forge": ["forge"]}
        with mock.patch.object(ms.urllib.request, "urlopen", urlopen):
            for loader, wanted in expected.items():
                self.assertTrue(ms.search_modrinth(loader=loader, version="1.21.1")["success"])
                self.assertIn(json.dumps([f"categories:{x}" for x in wanted]), urls[-1])


class InstallerTest(_TempDirTest):
    def setUp(self):
        super().setUp()
        self.inst = si.ForgeServerInstaller(config_path=os.path.join(self.d, "config.json"))

    def _versions(self, fn, data):
        with mock.patch.object(si.urllib.request, "urlopen", lambda *a, **k: _Resp(json.dumps(data).encode())):
            return [v["mc"] for v in fn()]

    def test_weekly_snapshots_in_order_of_release(self):
        order = ["26.3", "26.3-rc-1", "1.21.11", "1.21.11-rc3", "25w46a", "1.21.4", "24w14a", "1.6.4", "13w41a"]
        manifest = [{"id": v, "type": "release" if v.replace(".", "").isdigit() else "snapshot",
                     "releaseTime": f"20{30 - n}-01-01T00:00:00+00:00"} for n, v in enumerate(order)]
        self.assertEqual(self._versions(self.inst.get_vanilla_versions, {"versions": manifest[::-1]}), order)
        self.assertEqual(self._versions(self.inst.get_fabric_versions, [{"version": v, "stable": True} for v in order]), order)

    def test_paper_without_builds_stops_with_a_clear_error(self):
        def offline(*a, **k):
            raise OSError("rete assente")
        for urlopen in (offline, lambda *a, **k: _Resp(b"[]")):
            with mock.patch.object(si.urllib.request, "urlopen", urlopen), mock.patch.object(self.inst, "_download") as dl:
                with self.assertRaisesRegex(RuntimeError, "PaperMC non raggiungibile"):
                    self.inst._install_paper(os.path.join(self.d, "srv"), "1.21.1", 4, 25565, None)
            dl.assert_not_called()

    def test_folder_without_full_path_refused(self):
        with mock.patch.object(si.threading, "Thread") as th:
            for bad in ("Minecraft_Forge_Server", "", "  ", os.path.join("a", "b")):
                with self.assertRaises(ValueError):
                    self.inst.start_installation(bad)
            th.assert_not_called()
            self.assertEqual(self.inst.status, "idle")
            self.assertTrue(self.inst.start_installation(os.path.join(self.d, "srv")))


if __name__ == "__main__":
    unittest.main()
