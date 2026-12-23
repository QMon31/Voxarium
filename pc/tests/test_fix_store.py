"""Creazione dei server e Store: versione di NeoForge, installer di Forge, Java per Paper, avviso delle nuove versioni,
versioni stabili prima delle beta, aggiornamento dal catalogo. Nessuna richiesta in rete e solo cartelle temporanee."""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import instance_manager  # noqa: E402
import modrinth_store as ms  # noqa: E402
import server_installer as si  # noqa: E402


class _Resp(io.BytesIO):
    headers = {}


def _offline(*a, **k):
    raise OSError("rete assente")


class _TempDirTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="csm_test_")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.inst = si.ForgeServerInstaller(config_path=os.path.join(self.d, "config.json"))


class NeoForgeVersionsTest(_TempDirTest):
    XML = "<metadata><versioning><versions>" + "".join(f"<version>{v}</version>" for v in (
        "0.25w14craftmine.3-beta", "20.4.253", "21.0.167", "21.1.264", "26.1.0.0-alpha.1+snapshot-1", "26.1.0.19-beta",
        "26.1.1.15-beta", "26.1.2.130", "26.3.0.119", "26.4.0.34-beta", "26.4.1.5-beta",
    )) + "</versions></versioning></metadata>"

    def test_every_minecraft_version_has_its_own_build(self):
        with mock.patch.object(si.urllib.request, "urlopen", lambda *a, **k: _Resp(self.XML.encode())):
            got = {v["mc"]: v["neoforge_version"] for v in self.inst.get_neoforge_versions()}
        self.assertEqual(got, {
            "26.4.1": "26.4.1.5-beta", "26.4": "26.4.0.34-beta", "26.3": "26.3.0.119", "26.1.2": "26.1.2.130",
            "26.1.1": "26.1.1.15-beta", "26.1": "26.1.0.19-beta", "1.21.1": "21.1.264", "1.21": "21.0.167",
            "1.20.4": "20.4.253", "1.20.1": "47.1.106"})

    def test_builtin_list_is_coherent(self):
        for v in si.FALLBACK_NEOFORGE_VERSIONS:
            if v["mc"] != "1.20.1":   # numerazione di Forge
                self.assertEqual(instance_manager.neoforge_to_mc_version(v["neoforge_version"]), v["mc"])


class VersionWatcherOfflineTest(_TempDirTest):
    FABRIC = [{"version": f"1.{n}", "stable": True} for n in range(14, 22)]

    def _online(self, req, timeout=0):
        if "fabricmc" in req.full_url:
            return _Resp(json.dumps(self.FABRIC).encode())
        raise OSError("fonte non raggiungibile")

    def setUp(self):
        super().setUp()
        p = mock.patch.object(self.inst, "java_major", return_value=21)
        p.start()
        self.addCleanup(p.stop)

    def _check(self, urlopen):
        with mock.patch.object(si.urllib.request, "urlopen", urlopen), mock.patch.object(si.shutil, "which", return_value=None):
            return self.inst.check_for_new_versions(force_refresh=True)

    def test_network_back_is_not_hundreds_of_new_versions(self):
        self._check(self._online)
        res = self._check(_offline)
        self.assertEqual(len(res["fabric_versions"]), len(self.FABRIC))   # resta l'elenco scaricato prima
        self.assertEqual(self._check(self._online)["new_versions"], [])

    def test_started_offline(self):
        self.assertTrue(self._check(_offline)["fabric_versions"])   # elenco di riserva, comunque utilizzabile
        self.assertEqual(self._check(self._online)["new_versions"], [])

    def test_real_new_version_is_still_announced(self):
        self._check(self._online)
        self.FABRIC = self.FABRIC + [{"version": "26.9", "stable": True}]
        self.assertEqual([v["version"] for v in self._check(self._online)["new_versions"]], ["26.9"])


class ForgeInstallerNameTest(_TempDirTest):
    def _download(self, mc, build, existing):
        seen = []

        def fake(url, dest, *a, **k):
            seen.append(url)
            if existing not in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        with mock.patch.object(self.inst, "_download", fake), mock.patch.object(self.inst, "_maven_hashes", return_value=None):
            return os.path.basename(self.inst._download_forge_installer(self.d, mc, build)), seen

    def test_old_versions_with_suffix(self):
        for mc, build, suffix in (("1.7.10", "10.13.4.1614", "1.7.10"), ("1.7.2", "10.12.2.1161", "mc172"),
                                  ("1.10", "12.18.0.2000", "1.10.0")):
            name = f"{mc}-{build}-{suffix}"
            self.assertEqual(self._download(mc, build, f"/{name}/")[0], f"forge-{name}-installer.jar")

    def test_normal_versions_unchanged_and_errors_reported(self):
        self.assertEqual(len(self._download("1.20.1", "47.4.10", "/1.20.1-47.4.10/")[1]), 1)
        with self.assertRaises(urllib.error.HTTPError):
            self._download("1.20.1", "47.4.10", "nessuno")

    def test_versions_without_installer_not_listed(self):
        promos = {"promos": {"1.1-latest": "1.3.4.29", "1.5.1-latest": "7.7.2.682", "1.5.2-latest": "7.8.1.738",
                             "1.7.10-latest": "10.13.4.1614", "26.4-latest": "67.0.8"}}
        with mock.patch.object(si.urllib.request, "urlopen", lambda *a, **k: _Resp(json.dumps(promos).encode())):
            self.assertEqual([v["mc"] for v in self.inst.get_forge_versions()], ["26.4", "1.7.10", "1.5.2"])


class PaperJavaTest(_TempDirTest):
    def _install(self, server_type, mc, have):
        with mock.patch.object(self.inst, "required_java", return_value=8), \
                mock.patch.object(self.inst, "java_major", return_value=have), \
                mock.patch.object(self.inst, "_install_paper") as p, mock.patch.object(self.inst, "_install_vanilla") as v:
            self.inst.error_message = ""
            self.inst._run_install_worker(self.d, server_type, mc, 4, 25565, None)
        return p.called or v.called

    def test_too_new_java_refused_before_download(self):
        self.assertFalse(self._install("paper", "1.16.5", 21))
        self.assertIn("Java 16", self.inst.error_message)
        self.assertFalse(self._install("paper", "1.17.1", 21))
        for args in (("paper", "1.16.5", 16), ("paper", "1.17.1", 17), ("paper", "1.18.2", 21), ("paper", "1.21.4", 25),
                     ("paper", "26.3", 25), ("paper", "1.14.4", 21), ("vanilla", "1.16.5", 21)):
            self.assertTrue(self._install(*args), args)


class ReinstallInSameFolderTest(_TempDirTest):
    def test_neoforge_starts_the_build_just_installed(self):
        for v in ("21.1.264", "21.4.161"):
            lib = os.path.join(self.d, "libraries", "net", "neoforged", "neoforge", v)
            os.makedirs(lib)
            open(os.path.join(lib, si.FORGE_ARGS_FILE), "w").close()
        proc = types.SimpleNamespace(stdout=[], wait=lambda: 0, returncode=0)
        seen = []
        with mock.patch.object(self.inst, "get_neoforge_versions",
                               return_value=[{"mc": "1.21.4", "neoforge_version": "21.4.161"}]), \
                mock.patch.object(self.inst, "_maven_hashes", return_value=None), \
                mock.patch.object(self.inst, "_download", lambda url, dest, *a, **k: open(dest, "w").close()), \
                mock.patch.object(si.subprocess, "Popen", return_value=proc), \
                mock.patch.object(self.inst, "_finalize_config", lambda d, bat, cmd, *a: seen.append(cmd)):
            self.inst._install_neoforge(self.d, "1.21.4", 4, 25565, None)
        self.assertIn("21.4.161", seen[0])


class NewServerAfterCrashTest(_TempDirTest):
    def _finalize(self, old, new):
        m = types.SimpleNamespace(config={"server_dir": old}, state="CRASHED", crash_countdown=5, auto_restart_paused=True,
                                  crash_history=[1, 2, 3], lock=threading.RLock(), save_config=lambda: None)
        with mock.patch.object(instance_manager, "add_instance"):
            self.inst._finalize_config(new, os.path.join(new, "run.bat"), "java", 25565, m)
        return m

    def test_crash_of_previous_server_forgotten(self):
        a, b = os.path.join(self.d, "a"), os.path.join(self.d, "b")
        m = self._finalize(a, b)
        self.assertEqual((m.state, m.crash_countdown, m.auto_restart_paused, m.crash_history), ("STOPPED", 0, False, []))
        self.assertEqual(self._finalize(a, a).state, "CRASHED")   # stesso server: il suo crash resta


def _ver(number, vtype, date, sha1=None):
    sha1 = sha1 or number
    return {"id": number, "project_id": "PROJ", "version_number": number, "version_type": vtype, "date_published": date,
            "files": [{"primary": True, "filename": f"mod-{number}.jar", "url": f"https://cdn.modrinth.com/{number}.jar",
                       "size": 1, "hashes": {"sha1": sha1}}]}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="csm_test_")
        self.addCleanup(shutil.rmtree, self.d, True)
        ms.invalidate_updates_cache()
        self.addCleanup(ms.invalidate_updates_cache)

    def _file(self, folder, name):
        os.makedirs(os.path.join(self.d, folder), exist_ok=True)
        with zipfile.ZipFile(os.path.join(self.d, folder, name), "w") as z:
            z.writestr("nome", name)

    def _updates(self, versions, installed):
        """Risposte come quelle di Modrinth: versions = tutte quelle adatte, installed = quella del file sul server."""
        calls = []

        def post(path, payload):
            calls.append(path)
            if path == "version_files":
                return {h: installed for h in payload["hashes"]}
            types_ok = payload.get("version_types") or ["release", "beta", "alpha"]
            fit = [v for v in versions if v["version_type"] in types_ok]
            return {h: max(fit, key=lambda v: v["date_published"]) for h in payload["hashes"]} if fit else {}
        self._file("mods", "mod.jar")
        with mock.patch.object(ms, "_modrinth_post", post), \
                mock.patch.object(ms, "calculate_file_sha1", return_value=installed["files"][0]["hashes"]["sha1"]):
            res = ms.check_installed_mods_updates(self.d, loader="fabric", mc_version="1.21.1", force=True)
        self.assertTrue(res["success"], res)
        return [(u["version_number"], u["version_type"]) for u in res["updates"]], calls

    def test_release_preferred_to_beta_and_alpha(self):
        r1, r2 = _ver("1.0", "release", "2026-01"), _ver("1.1", "release", "2026-02")
        b1, a2 = _ver("1.2-beta", "beta", "2026-03"), _ver("1.3-alpha", "alpha", "2026-04")
        old_b = _ver("0.9-beta", "beta", "2025-12")
        self.assertEqual(self._updates([r1, r2, b1], r2), ([], ["version_files/update"]))   # stabile più recente: niente
        self.assertEqual(self._updates([r1, r2, b1], r1)[0], [("1.1", "release")])
        self.assertEqual(self._updates([r1, r2, b1, a2], b1)[0], [("1.3-alpha", "alpha")])   # già su una beta più nuova
        self.assertEqual(self._updates([r1, r2, b1], b1)[0], [])
        self.assertEqual(self._updates([r1, r2, b1, old_b], old_b)[0], [("1.1", "release")])
        self.assertEqual(self._updates([old_b, b1], old_b)[0], [("1.2-beta", "beta")])   # nessuna stabile

    def _install(self, versions):
        def download(url, dest, *a, **k):
            with open(dest, "wb") as f:
                f.write(b"x")
        with mock.patch.object(ms.urllib.request, "urlopen", lambda *a, **k: _Resp(json.dumps(versions).encode())), \
                mock.patch.object(ms, "download_file", download):
            return ms.install_modrinth_project("PROJ", self.d, loader="fabric", version="1.21.1")

    def test_install_prefers_release(self):
        beta, rel = _ver("1.2-beta", "beta", "2026-03"), _ver("1.1", "release", "2026-02")
        res = self._install([beta, rel, _ver("1.0", "release", "2026-01")])
        self.assertEqual((res["version"], res["version_type"]), ("1.1", "release"))
        res = self._install([beta])
        self.assertEqual((res["version"], res["version_type"]), ("1.2-beta", "beta"))

    def test_update_with_only_the_project_id(self):
        """Pulsante «Aggiorna» del catalogo: arriva solo project_id. Anche per un plugin (cartella plugins/)."""
        self._file("plugins", "mod-1.0.jar")
        upd = {"current_filename": "mod-1.0.jar", "new_filename": "mod-1.1.jar", "folder": "plugins", "project_id": "PROJ",
               "version_number": "1.1", "version_type": "release", "download_url": "https://cdn.modrinth.com/1.1.jar",
               "new_sha1": "abc"}
        ms.MOD_UPDATES_CACHE[ms._updates_cache_key(self.d, "paper", "1.21.1")] = {"time": 0, "data": {
            "updates": [upd], "updates_by_file": {"mod-1.0.jar": upd}, "updates_by_project": {"PROJ": upd}}}
        hashes = []

        def download(url, dest, *a, **k):
            hashes.append(k["hashes"])
            with open(dest, "wb") as f:
                f.write(b"x")
        with mock.patch.object(ms, "download_file", download):
            res = ms.update_mod_file(self.d, "", folder="mods", project_id="PROJ", loader="paper", mc_version="1.21.1")
        self.assertTrue(res["success"], res)
        self.assertEqual(os.listdir(os.path.join(self.d, "plugins")), ["mod-1.1.jar"])
        self.assertFalse(os.path.exists(os.path.join(self.d, "mods")))
        self.assertEqual((hashes, res["version_type"]), ([{"sha1": "abc"}], "release"))

    def test_neoforge_1201_accepts_forge_mods(self):
        self.assertEqual(ms.get_loader_filters("neoforge", mc_version="1.20.1"), ["neoforge", "forge"])
        self.assertEqual(ms.get_loader_filters("neoforge", mc_version="1.21.1"), ["neoforge"])
        self.assertEqual(ms.get_loader_filters("forge", mc_version="1.20.1"), ["forge"])
        urls = []

        def urlopen(req, timeout=0):
            urls.append(ms.urllib.parse.unquote_plus(req.full_url))
            return _Resp(b'{"hits": [], "total_hits": 0}')
        with mock.patch.object(ms.urllib.request, "urlopen", urlopen):
            ms.search_modrinth(loader="neoforge", version="1.20.1")
            ms.search_modrinth(loader="neoforge", version="1.21.1")
        self.assertIn('["categories:neoforge", "categories:forge"]', urls[0])
        self.assertNotIn("categories:forge", urls[1])


if __name__ == "__main__":
    unittest.main()
