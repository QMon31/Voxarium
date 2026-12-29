"""Test delle correzioni su backup, ripristino e file manager: il mondo non resta mai misto, nessuna copia buona viene
cancellata per errore, cartelle collegate, codifica dei file modificati. Lavorano solo in cartelle temporanee.

Avvio a mano:  python -m unittest tests.test_fix_backup -v
"""
import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import backup_manager as bm_mod  # noqa: E402
import file_manager  # noqa: E402
import instance_manager  # noqa: E402


def _link_dir(target, link):
    """Cartella collegata: giunzione su Windows (non serve essere amministratori), collegamento simbolico altrove."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", os.path.normpath(link), os.path.normpath(target)],
                       capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        os.symlink(target, link, target_is_directory=True)


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="csm_bk_"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.server, self.desk, self.drive = (os.path.join(self.dir, n) for n in ("Mondo", "Desktop", "Drive"))
        for d in (self.server, self.desk, self.drive):
            os.makedirs(d)
        self.bm = bm_mod.BackupManager(self.server, self.desk)

    def w(self, rel, data, base=None):
        p = os.path.join(base or self.server, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def tree(self, base=None):
        base = base or self.server
        out = {}
        for root, _d, files in os.walk(base):
            for f in files:
                p = os.path.join(root, f)
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, base).replace("\\", "/")] = fh.read()
        return out

    def wait(self):
        self.bm._worker_thread.join(30)
        self.assertFalse(self.bm.is_running)

    def backup(self, age=None, **kw):
        res = self.bm.start_backup(True, **kw)
        self.assertEqual(res["status"], "success", res)
        self.wait()
        self.assertFalse(self.bm.progress["error"], self.bm.progress)
        if age is not None:
            t = time.time() - age
            os.utime(self.bm.target_path, (t, t))

    def restore(self, src="desktop"):
        res = self.bm.start_restore(True, src, confirm_other_server=True)
        self.assertEqual(res["status"], "success", res)
        self.wait()
        return self.bm.progress

    def corrupt(self, marker):
        """Rovina nello ZIP i byte di un file (salvato senza compressione): il controllo CRC fallisce."""
        with open(self.bm.target_path, "rb") as f:
            data = bytearray(f.read())
        at = data.find(marker)
        self.assertGreater(at, 0)
        data[at + 1] ^= 0xFF
        with open(self.bm.target_path, "wb") as f:
            f.write(data)

    def assertRestoreFailed(self, st, *names):
        self.assertTrue(st["error"], st)
        for n in names:
            self.assertIn(n, st["error"])
        self.assertIsNone(st["completed_at"])
        self.assertLess(st["percent"], 100)
        self.assertFalse(st["active"])

    def safety(self):
        head, name = os.path.split(self.server + bm_mod.RESTORE_SAFETY_SUFFIX)
        return [os.path.join(head, n) for n in sorted(os.listdir(head)) if n.startswith(name)]


class RestoreRollbackTest(_Base):
    def _world(self):
        for i in range(4):
            self.w(f"world/region/r.{i}.mca", b"BACKUP%d" % i * 20)
        self.w("config/a.dat", b"config del backup")
        self.backup()
        for i in range(3):
            self.w(f"world/region/r.{i}.mca", b"ADESSO%d" % i * 20)
        os.remove(os.path.join(self.server, "world", "region", "r.3.mca"))
        self.w("world/nuovo.dat", b"solo adesso")
        return self.tree()

    def test_bad_crc_puts_world_back(self):
        # Prima: "completato con successo", mondo misto, r.3.mca vuoto e server avviabile
        now = self._world()
        for bad in (b"BACKUP3", b"BACKUP2"):   # file che non c'era e file che c'era
            with self.subTest(bad=bad):
                self.corrupt(bad)
                self.assertRestoreFailed(self.restore(), "world/region/r.")
                self.assertEqual(self.tree(), now)
                self.assertFalse(self.bm.restore_interrupted())
                self.assertIsNone(self.bm.busy_message())
                self.assertEqual(self.safety(), [])

    def test_repeating_a_failed_restore_never_loses_the_world(self):
        now = self._world()
        self.corrupt(b"BACKUP3")
        for _ in range(3):
            self.assertRestoreFailed(self.restore())
            self.assertEqual(self.tree(), now)

    def test_failed_restore_keeps_the_copy_of_the_previous_one(self):
        self._world()
        self.assertFalse(self.restore()["error"])
        first = self.safety()
        self.assertEqual(len(first), 1)
        saved = self.tree(first[0])
        self.assertEqual(saved["world/region/r.0.mca"], b"ADESSO0" * 20)
        self.corrupt(b"BACKUP2")
        self.assertRestoreFailed(self.restore())
        self.assertEqual(self.safety(), first)
        self.assertEqual(self.tree(first[0]), saved)

    def test_second_successful_restore_keeps_only_the_last_copy(self):
        self._world()
        self.restore()
        self.w("world/region/r.0.mca", b"terzo mondo")
        self.assertFalse(self.restore()["error"])
        dirs = self.safety()
        self.assertEqual(len(dirs), 1)
        self.assertEqual(self.tree(dirs[0])["world/region/r.0.mca"], b"terzo mondo")

    @unittest.skipUnless(os.name == "nt", "blocco dei file di Windows")
    def test_locked_old_copy_does_not_lose_the_world(self):
        # Prima la cartella di sicurezza non si poteva togliere e il mondo veniva sovrascritto senza copia
        self._world()
        self.restore()
        self.w("world/region/r.0.mca", b"prezioso")
        with open(os.path.join(self.safety()[0], "world", "region", "r.0.mca"), "rb"):
            self.assertFalse(self.restore()["error"])
            copies = [self.tree(d).get("world/region/r.0.mca") for d in self.safety()]
        self.assertIn(b"prezioso", copies)
        self.assertFalse(self.bm.restore_interrupted())
        self.assertFalse(self.restore()["error"])
        self.assertEqual(len(self.safety()), 1)

    def test_no_safety_folder_no_restore(self):
        now = self._world()
        real = os.makedirs

        def refuse(path, *a, **k):
            if bm_mod.RESTORE_SAFETY_SUFFIX in str(path):
                raise PermissionError(13, "negato")
            return real(path, *a, **k)
        with mock.patch.object(bm_mod.os, "makedirs", refuse):
            self.assertRestoreFailed(self.restore(), "Il mondo non è stato toccato")
        self.assertEqual(self.tree(), now)
        self.assertFalse(self.bm.restore_interrupted())

    @unittest.skipUnless(os.name == "nt", "blocco dei file di Windows")
    def test_locked_files_are_all_named_and_world_untouched(self):
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        now = self._world()
        for share in (0, 1):   # nessuna condivisione; solo lettura (si copia ma non si scrive)
            with self.subTest(share=share):
                handles = [k32.CreateFileW(os.path.join(self.server, "world", "region", f"r.{i}.mca"),
                                           0x80000000, share, None, 3, 0, None) for i in (1, 2)]
                try:
                    st = self.restore()
                finally:
                    for h in handles:
                        k32.CloseHandle(h)
                self.assertRestoreFailed(st, "2 file", "r.1.mca", "r.2.mca")
                self.assertEqual(self.tree(), now)
                self.assertFalse(self.bm.restore_interrupted())

    def test_file_open_elsewhere_is_restored_with_a_copy(self):
        # Aperto da un programma che permette di scriverci ma non di spostarlo
        self._world()
        with open(os.path.join(self.server, "world", "region", "r.1.mca"), "rb"):
            self.assertFalse(self.restore()["error"])
        self.assertEqual(self.tree()["world/region/r.1.mca"], b"BACKUP1" * 20)
        self.assertEqual(self.tree(self.safety()[0])["world/region/r.1.mca"], b"ADESSO1" * 20)

    def test_failed_rollback_keeps_marker_then_repeat_completes(self):
        now = self._world()
        with open(self.bm.target_path, "rb") as f:
            good = f.read()
        self.corrupt(b"BACKUP2")
        real_replace, real_copy = os.replace, shutil.copy2

        def no_way_back(fn):
            def run(src, dst, *a, **k):
                if bm_mod.RESTORE_SAFETY_SUFFIX in str(src) and str(src).endswith("r.2.mca"):
                    raise OSError(errno.EIO, "disco")
                return fn(src, dst, *a, **k)
            return run
        with mock.patch.object(bm_mod.os, "replace", no_way_back(real_replace)), \
                mock.patch.object(bm_mod.shutil, "copy2", no_way_back(real_copy)):
            self.assertRestoreFailed(self.restore(), "Ripeti il ripristino")
        self.assertEqual(self.bm.busy_message(), bm_mod.RESTORE_INTERRUPTED_MSG)
        # L'originale non tornato a posto è nella cartella di sicurezza; ripetendo non se ne perde nessuno
        self.assertEqual(self.tree(self.safety()[0])["world/region/r.2.mca"], now["world/region/r.2.mca"])
        self.assertRestoreFailed(self.restore())
        self.assertTrue(self.bm.restore_interrupted())
        everything = list(self.tree().values()) + list(self.tree(self.safety()[0]).values())
        for data in now.values():
            self.assertIn(data, everything)
        with open(self.bm.target_path, "wb") as f:
            f.write(good)
        self.assertFalse(self.restore()["error"])
        self.assertIsNone(self.bm.busy_message())
        self.assertEqual(self.tree()["world/region/r.3.mca"], b"BACKUP3" * 20)
        saved = self.tree(self.safety()[0])
        for name in ("world/region/r.0.mca", "world/region/r.1.mca", "world/nuovo.dat"):
            self.assertEqual(saved[name], now[name])

    def test_cancel_at_every_point_puts_world_back(self):
        now = self._world()
        real_open = open
        for stop in range(1, 6):
            count = {"n": 0}

            def cancel(path, mode="r", *a, **k):
                if mode == "wb" and str(path).startswith(self.server + os.sep):
                    count["n"] += 1
                    if count["n"] == stop:
                        self.bm.cancel_requested = True
                return real_open(path, mode, *a, **k)
            with self.subTest(stop=stop), mock.patch.object(bm_mod, "open", cancel, create=True):
                st = self.restore()
                self.assertEqual(st["status"], bm_mod.RESTORE_CANCELLED_MSG)
                self.assertEqual(self.tree(), now)
                self.assertEqual(self.safety(), [])

    def test_copy_cut_short_is_not_taken_for_the_original(self):
        """Copia nella cartella di sicurezza interrotta (disco pieno): il file del server resta e non c'è una copia a metà."""
        now = self._world()
        real = os.replace

        def no_move(src, dst):
            if str(src).startswith(self.server + os.sep):
                raise OSError(errno.EXDEV, "altro disco")
            return real(src, dst)

        def half(src, dst, *a, **k):
            with open(dst, "wb") as f:
                f.write(b"met")
            raise OSError(errno.ENOSPC, "pieno")
        with mock.patch.object(bm_mod.os, "replace", no_move), mock.patch.object(bm_mod.shutil, "copy2", half):
            self.assertRestoreFailed(self.restore())
        self.assertEqual(self.tree(), now)
        self.assertEqual(self.safety(), [])

    def test_disk_full_halfway_says_to_free_space(self):
        """Disco che si riempie a metà ripristino: mondo come prima e messaggio sullo spazio, non sui programmi aperti."""
        now = self._world()
        real = open

        def full(path, mode="r", *a, **k):
            if mode == "wb" and str(path).startswith(self.server + os.sep):
                raise OSError(errno.ENOSPC, "pieno")
            return real(path, mode, *a, **k)
        with mock.patch.object(bm_mod, "open", full, create=True):
            st = self.restore()
        self.assertIn("Spazio insufficiente sul disco del server", st["error"])
        self.assertEqual(self.tree(), now)

    def test_file_in_place_of_a_folder_and_the_other_way_round(self):
        # Prima [WinError 183] a ogni tentativo, con avvio e backup bloccati
        self.w("config/foo/a.txt", b"a")
        self.w("config/bar", b"bar")
        self.w("world/zz.mca", b"ULTIMO" * 5)
        self.backup()
        shutil.rmtree(os.path.join(self.server, "config"))
        self.w("config/foo", b"sono un file")
        self.w("config/bar/b.txt", b"sono in una cartella")
        now = self.tree()
        with open(self.bm.target_path, "rb") as f:
            good = f.read()
        self.corrupt(b"ULTIMO")
        self.assertRestoreFailed(self.restore())
        self.assertEqual(self.tree(), now)
        with open(self.bm.target_path, "wb") as f:
            f.write(good)
        self.assertFalse(self.restore()["error"])
        self.assertEqual(self.tree(), {"config/foo/a.txt": b"a", "config/bar": b"bar", "world/zz.mca": b"ULTIMO" * 5})
        saved = self.tree(self.safety()[0])
        self.assertEqual((saved["config/foo"], saved["config/bar/b.txt"]), (b"sono un file", b"sono in una cartella"))

    def test_force_cancel_does_not_free_a_restore_still_putting_back(self):
        t = mock.Mock()
        t.is_alive.return_value = True
        self.bm._worker_thread, self.bm.is_running = t, True
        self.bm.progress = dict(self.bm.progress, operation="restore", active=True)
        self.bm.cancel_backup(force=True)
        self.assertTrue(self.bm.is_running)


class BackupRotationTest(_Base):
    def _two_servers(self):
        self.b = os.path.join(self.dir, "Altro")
        self.w("level.dat", b"MONDO A")
        self.w("level.dat", b"MONDO B", self.b)
        self.bm.set_cloud_sync_dir(self.drive)
        self.bm.server_info_cb = lambda p: {"id": "inst_" + os.path.basename(p), "name": "Survival", "servers": 2}

    def _count(self, folder, world):
        n = 0
        for f in os.listdir(folder):
            with zipfile.ZipFile(os.path.join(folder, f)) as z:
                n += z.read("level.dat") == world
        return n

    def test_same_name_never_removes_the_other_servers_copies(self):
        self._two_servers()
        for i in range(3):
            self.backup(86400 * (5 - i), copy_to_cloud=True)
        os.remove(self.bm.target_path)      # sul Desktop restano solo le copie con la data
        self.bm.server_dir = self.b
        for i in range(4):
            self.backup(3600 * (5 - i), copy_to_cloud=True)
        self.assertEqual((self._count(self.desk, b"MONDO A"), self._count(self.desk, b"MONDO B")), (2, 3))
        self.assertEqual((self._count(self.drive, b"MONDO A"), self._count(self.drive, b"MONDO B")), (1, 1))
        self.assertIsNone(self.bm.cloud_backup_check())
        self.bm.server_dir = self.server
        self.assertEqual(self.bm.target_filename, "Backup_Survival.zip")   # A è ancora riconosciuto

    def test_same_name_only_on_drive(self):
        self._two_servers()
        self.backup(copy_to_cloud=True)
        shutil.rmtree(self.desk)
        os.makedirs(self.desk)
        self.bm.server_dir = self.b
        self.backup(copy_to_cloud=True)
        self.assertEqual((self._count(self.drive, b"MONDO A"), self._count(self.drive, b"MONDO B")), (1, 1))

    def test_delete_on_drive_removes_the_chosen_file(self):
        self.w("level.dat", b"x")
        self.bm.set_cloud_sync_dir(self.drive)
        self.backup(86400)
        old = os.path.join(self.drive, "Vecchi", self.bm.target_filename)
        os.makedirs(os.path.dirname(old))
        shutil.copy2(self.bm.target_path, old)
        self.backup(60, copy_to_cloud=True)
        name = self.bm.target_filename
        ids = {b["id"] for b in self.bm.list_available_backups() if b["location"] == "cloud"}
        self.assertEqual(ids, {f"cloud_{name}", f"cloud_Vecchi/{name}"})
        self.assertEqual(self.bm.delete_backup(name)["status"], "error")   # solo il nome: non si sa quale
        self.assertEqual(self.bm.delete_backup(f"cloud_Vecchi/{name}")["status"], "success")
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(os.path.join(self.drive, name)))

    @unittest.skipUnless(os.name == "nt", "blocco dei file di Windows")
    def test_new_backup_is_kept_when_the_old_one_is_open(self):
        self.w("level.dat", b"vecchio")
        self.backup(3600)
        self.w("level.dat", b"nuovo")
        with open(self.bm.target_path, "rb"):
            self.backup()
        self.assertIn("aperto in un altro programma", self.bm.progress["status"])
        copies = self.bm.old_copies(self.bm.target_path)
        self.assertEqual(len(copies), 1)
        with zipfile.ZipFile(copies[0]) as z:
            self.assertEqual(z.read("level.dat"), b"nuovo")
        self.assertEqual([f for f in os.listdir(self.desk) if f.endswith(".tmp")], [])


class LinkedFolderTest(_Base):
    def setUp(self):
        super().setUp()
        self.other = os.path.join(self.dir, "AltroDisco")
        self.w("level.dat", b"MONDO", self.other)
        self.w("server.properties", b"p")
        self.link = os.path.join(self.server, "world")
        _link_dir(self.other, self.link)
        # Tolto prima della pulizia: così rmtree non tocca mai la cartella collegata
        self.addCleanup(self._unlink, self.link)

    @staticmethod
    def _unlink(link):
        if os.path.lexists(link):
            os.rmdir(link) if os.name == "nt" else os.remove(link)

    def files(self, base):
        """I file della cartella collegata, senza entrare nei collegamenti che contiene."""
        out = {}
        for n in os.listdir(base):
            if os.path.isfile(os.path.join(base, n)):
                with open(os.path.join(base, n), "rb") as f:
                    out[n] = f.read()
        return out

    def _names(self):
        with zipfile.ZipFile(self.bm.target_path) as z:
            return sorted(n for n in z.namelist() if n != bm_mod.BACKUP_INFO_NAME)

    def test_backup_and_restore_through_the_link(self):
        loop = os.path.join(self.other, "giro")
        _link_dir(self.server, loop)   # un giro senza fine
        self.addCleanup(self._unlink, loop)
        self.backup()
        self.assertEqual(self._names(), ["server.properties", "world/level.dat"])
        self.assertEqual(self.bm.estimate_backup()["files"], 2)
        self.w("level.dat", b"ADESSO", self.other)
        self.w("nuovo.dat", b"N", self.other)
        self.assertFalse(self.restore()["error"])
        self.assertTrue(bm_mod._is_dir_link(self.link))            # il collegamento non diventa una cartella
        self.assertEqual(self.files(self.other), {"level.dat": b"MONDO"})
        saved = self.tree(self.safety()[0])
        self.assertEqual((saved["world/level.dat"], saved["world/nuovo.dat"]), (b"ADESSO", b"N"))

    def test_failed_restore_puts_linked_world_back(self):
        self.w("zz.mca", b"ULTIMO" * 5, self.other)
        self.backup()
        self.corrupt(b"ULTIMO")
        self.w("level.dat", b"ADESSO", self.other)
        self.assertRestoreFailed(self.restore())
        self.assertEqual(self.files(self.other), {"level.dat": b"ADESSO", "zz.mca": b"ULTIMO" * 5})

    def test_old_backup_without_the_linked_world_does_not_empty_it(self):
        # Fatto su Linux con una versione precedente: il mondo collegato non c'era
        with zipfile.ZipFile(self.bm.target_path, "w") as z:
            z.writestr("server.properties", b"p")
            z.writestr(bm_mod.BACKUP_INFO_NAME, json.dumps({"server_dir": self.server, "exclude_lod_cache": False}))
        self.assertFalse(self.restore()["error"])
        self.assertEqual(self.files(self.other), {"level.dat": b"MONDO"})
        self.assertTrue(bm_mod._is_dir_link(self.link))

    def test_unreachable_link(self):
        self.backup()
        os.rename(self.other, self.other + "_staccato")
        self.w("server.properties", b"adesso")
        self.assertRestoreFailed(self.restore(), "world/level.dat")
        self.assertTrue(bm_mod._is_dir_link(self.link))
        with open(os.path.join(self.server, "server.properties"), "rb") as f:
            self.assertEqual(f.read(), b"adesso")
        # Il backup lo dice, invece di finire senza mondo in silenzio
        self.backup()
        self.assertEqual(self.bm.progress["skipped_files"], ["world"])


class EditorEncodingTest(_Base):
    def test_cp1252_file_keeps_its_accents(self):
        text = "rem perch\u00e9\ncd C:\\Utenti\\Jos\u00e9\n"
        raw = text.replace("\n", os.linesep).encode("cp1252")
        p = self.w("run.bat", raw)
        for _ in range(2):
            res = file_manager.read_text_file(self.server, "run.bat")
            self.assertEqual(res["content"], text)
            self.assertTrue(file_manager.save_text_file(self.server, "run.bat", res["content"])["success"])
        for path in (p, p + ".bak"):
            with open(path, "rb") as f:
                self.assertEqual(f.read(), raw)

    def test_binary_file_is_refused(self):
        self.w("x.txt", b"\x00\x01\x02")
        self.assertFalse(file_manager.read_text_file(self.server, "x.txt")["success"])


class SaveOnTheRightServerTest(_Base):
    def test_save_refused_when_the_active_server_changed(self):
        from types import SimpleNamespace
        from fastapi import HTTPException
        import app  # noqa: F401  (carica anche routes)
        from routes import files as fr
        self.w("a.txt", b"1")

        def save(instance_id=None):
            return fr.api_files_save(SimpleNamespace(path="a.txt", subpath=None, content="2", instance_id=instance_id), None)
        with mock.patch.object(fr, "verify_admin_access"), mock.patch.object(fr.backup_mgr, "is_running", False), \
                mock.patch.object(fr, "get_server_dir_path", return_value=self.server), \
                mock.patch.object(instance_manager, "get_active_instance", return_value={"id": "b"}):
            with self.assertRaises(HTTPException) as ctx:
                save(instance_id="a")
            self.assertEqual((ctx.exception.status_code, ctx.exception.detail),
                             (409, "Il server attivo è cambiato: ricarica la pagina prima di salvare."))
            self.assertEqual(self.tree()["a.txt"], b"1")
            save(instance_id="b")
            save()   # pannelli vecchi: nessun instance_id
        self.assertEqual(self.tree()["a.txt"], b"2")


class NeoForgeVersionTest(_Base):
    def _fix(self, inst):
        with mock.patch.object(instance_manager, "_NEOFORGE_CHECKED", set()):
            return instance_manager._fix_detected_versions([inst])

    def test_wrong_26_version_is_realigned(self):
        base = ("libraries", "net", "neoforged", "neoforge")
        for ver in ("26.1.0.5", "26.1.2.3"):
            os.makedirs(os.path.join(self.server, *base, ver))
        self.w("run.bat", b"java @libraries/net/neoforged/neoforge/26.1.2.3/win_args.txt")
        inst = {"id": "n", "name": "Server Neoforge 26.1", "server_type": "neoforge", "mc_version": "26.1",
                "server_dir": self.server, "server_run_bat": "run.bat"}
        mine = dict(inst, name="Il mio server")
        self.assertTrue(self._fix(inst))
        self.assertEqual((inst["mc_version"], inst["name"]), ("26.1.2", "Server Neoforge 26.1.2"))
        self.assertFalse(self._fix(inst))
        self.assertTrue(self._fix(mine))
        self.assertEqual((mine["mc_version"], mine["name"]), ("26.1.2", "Il mio server"))

    def test_right_version_or_missing_folder_untouched(self):
        inst = {"id": "n", "name": "x", "server_type": "neoforge", "mc_version": "26.1", "server_dir": self.server}
        self.assertFalse(self._fix(inst))
        os.makedirs(os.path.join(self.server, "libraries", "net", "neoforged", "neoforge", "26.1.0.5"))
        self.assertFalse(self._fix(inst))
        self.assertEqual(inst["mc_version"], "26.1")


class InvalidNameTest(_Base):
    """Un file con un nome che lo ZIP non accetta: prima falliva tutto il backup, per sempre."""

    def test_only_that_file_is_left_out(self):
        self.w("world/level.dat", b"mondo")
        bad = self.w("world/rotto_\ud800.dat", b"x")
        self.backup()
        self.assertEqual(self.bm.progress["skipped_files"], ["world/rotto_?.dat"])
        json.dumps(self.bm.get_status(), ensure_ascii=False).encode("utf-8")
        with zipfile.ZipFile(self.bm.target_path) as zf:
            self.assertEqual(zf.read("world/level.dat"), b"mondo")
        # Il ripristino lo lascia dov'è
        self.w("world/level.dat", b"dopo")
        self.assertFalse(self.restore()["error"])
        self.assertEqual(self.tree()["world/level.dat"], b"mondo")
        self.assertTrue(os.path.isfile(bad))


if __name__ == "__main__":
    unittest.main()
