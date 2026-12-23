"""Correzioni di installer, Launcher, aggiornamento e pubblicazione. Le funzioni C# si prendono dai sorgenti, si compilano
in un piccolo programma di prova con il csc di Windows e si provano su cartelle finte: installer e Launcher non partono mai."""

import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pc_updater  # noqa: E402
import publish_release  # noqa: E402

CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"


def _read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
        return fh.read()


def _member(src, start):
    """Testo di un metodo C# (dalla firma alla graffa che lo chiude)."""
    i = src.index(start)
    depth, j = 0, src.index("{", i)
    while True:
        depth += {"{": 1, "}": -1}.get(src[j], 0)
        j += 1
        if depth == 0:
            return src[i:j]


HARNESS = r"""
using System; using System.IO; using System.IO.Compression; using System.Net; using System.Collections.Generic;
using System.Text.RegularExpressions; using System.Threading;
static class P {
%s
static string Str(string s) { return s ?? "null"; }
static void Main(string[] a) {
    Console.OutputEncoding = new System.Text.UTF8Encoding(false);
    if (a[0] == "resolve") Console.Write(ResolveDestDir(a[1]));
    if (a[0] == "clean") RemoveObsoleteFiles(a[1]);
    if (a[0] == "exe") Console.Write(IsProgramExe(a[1], new string[] { a[2] }));
    if (a[0] == "url") Console.Write(Str(NormalizeHostUrl(a[1])));
    if (a[0] == "port") Console.Write(ReadWebPort(a[1]));
    if (a[0] == "panel") Console.Write(IsVoxariumPanel(int.Parse(a[1])));
    if (a[0] == "install") {   // install <zip> <cartella> <remoto> [file tenuto aperto]
        List<string> bad = new List<string>(); List<string[]> done = new List<string[]>();
        FileStream hold = a.Length > 4 ? new FileStream(a[4], FileMode.Open, FileAccess.Read, FileShare.None) : null;
        try {
            using (ZipArchive z = ZipFile.OpenRead(a[1])) InstallFiles(z, a[2], a[3] == "1", bad, done, (p, t) => { });
            Console.Write("bad=" + string.Join(",", bad.ToArray()) + ";replaced=" + done.Count);
            if (bad.Count == 0) DeleteWorkDirs(a[2]);
        } catch (Exception e) { Console.Write("errore " + e.GetType().Name); }
        if (hold != null) hold.Dispose();
    }
} }
"""


@unittest.skipUnless(os.path.isfile(CSC), "serve il compilatore C# di Windows")
class CSharpFunctionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.mkdtemp(prefix="csm_cs_")
        inst, lau = _read("Installer.cs"), _read("Launcher.cs")
        members = [_member(inst, s) for s in (
            "static string[] InstallDirs()", "static bool IsDefaultDir(", "static bool IsInstallDir(", "static bool IsEmptyDir(",
            "static string ResolveDestDir(", "static bool IsProgramExe(", "static bool NeededOnRemote(", "static void InstallFiles(",
            "static void RollBack(", "static void DeleteWorkDirs(", "static void RemoveObsoleteFiles(")]
        members += [_member(inst, "static readonly string[] ObsoleteFiles") + ";",
                    'const string NewDirName = "~vox_new", OldDirName = "~vox_old", LegacyName = "Controllo Server Minecraft";']
        members += [_member(lau, s) for s in ("static string NormalizeHostUrl(", "static int ReadWebPort(", "static bool IsVoxariumPanel(")]
        src = os.path.join(cls.build, "t.cs")
        with open(src, "w", encoding="utf-8-sig") as fh:
            fh.write(HARNESS.replace("%s", "\n".join(members), 1))
        cls.exe = os.path.join(cls.build, "prova.exe")
        res = subprocess.run([CSC, "/nologo", "/out:" + cls.exe,
                              "/r:System.dll,System.IO.Compression.dll,System.IO.Compression.FileSystem.dll", src],
                             capture_output=True, text=True, errors="replace")
        if res.returncode != 0:
            shutil.rmtree(cls.build, ignore_errors=True)
            raise AssertionError(res.stdout)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.build, ignore_errors=True)

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="csm è prova_")   # accenti e spazi nel percorso
        self.addCleanup(shutil.rmtree, self.d, True)

    def run_cs(self, *args):
        return subprocess.run([self.exe, *args], capture_output=True, text=True, encoding="utf-8", timeout=30).stdout

    def put(self, rel, text="x"):
        p = os.path.join(self.d, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        return p

    def files(self, sub):
        base = os.path.join(self.d, sub)
        out = {}
        for r, _, names in os.walk(base):
            for n in names:
                with open(os.path.join(r, n), encoding="utf-8") as fh:
                    out[os.path.relpath(os.path.join(r, n), base).replace("\\", "/")] = fh.read()
        return out

    def test_folder_with_other_files_gets_a_subfolder(self):
        giochi = os.path.join(self.d, "Giochi")
        self.assertEqual(self.run_cs("resolve", giochi), giochi)                       # nuova
        self.put("Giochi/README.md")
        self.assertEqual(self.run_cs("resolve", giochi), os.path.join(giochi, "Voxarium"))
        self.put("Giochi/Voxarium/foto.jpg")
        self.assertEqual(self.run_cs("resolve", giochi), os.path.join(giochi, "Voxarium 2"))
        self.put("Giochi/Voxarium/Controllo Server Minecraft.exe")                     # già installato lì
        self.assertEqual(self.run_cs("resolve", giochi), os.path.join(giochi, "Voxarium"))
        self.put("Giochi/Controllo Server Minecraft.exe")
        self.assertEqual(self.run_cs("resolve", giochi), giochi)
        self.assertRegex(self.run_cs("resolve", "C:\\"), r"^C:\\Voxarium")

    def test_cleanup_keeps_user_files(self):
        keep = ["bin/sub/mio.exe", "bin/mio.exe", "README.md", "index.html", "server/mods/nota.old_2024", "nota.old_abc"]
        gone = ["bin/cloudflared.exe", "app.py", "static/app.js.old_12345", "__pycache__/a.pyc"]
        for f in keep + gone + ["app.pyc"]:
            self.put("Mio/" + f)
        self.run_cs("clean", os.path.join(self.d, "Mio"))
        self.assertEqual(sorted(self.files("Mio")), sorted(keep + ["app.pyc"]))
        self.put("Controllo Server Minecraft/README.md")
        self.put("Controllo Server Minecraft/bin/ngrok.exe")
        self.run_cs("clean", os.path.join(self.d, "Controllo Server Minecraft"))
        self.assertEqual(self.files("Controllo Server Minecraft"), {})
        self.assertFalse(os.path.exists(os.path.join(self.d, "Controllo Server Minecraft", "bin")))

    def test_only_program_processes_are_closed(self):
        d = "D:\\Voxarium\\"
        self.assertEqual(self.run_cs("exe", d + r"python\python.exe", d), "True")
        self.assertEqual(self.run_cs("exe", d + "Controllo Server Minecraft.exe", d), "True")
        self.assertEqual(self.run_cs("exe", d + r"server\jre\bin\java.exe", d), "False")
        self.assertEqual(self.run_cs("exe", r"D:\Voxarium 2\python\python.exe", d), "False")

    def _zip(self, files):
        path = os.path.join(self.d, "p.zip")
        with zipfile.ZipFile(path, "w") as z:
            for name, text in files.items():
                z.writestr(name, text)
        return path

    def test_update_replaces_files_and_keeps_the_rest(self):
        self.put("Vox/app.pyc", "vecchio")
        self.put("Vox/config.json", "mio")
        z = self._zip({"app.pyc": "nuovo", "config.json": "no", "python/lib/a.txt": "a", "voxarium.ico": "i"})
        self.assertEqual(self.run_cs("install", z, os.path.join(self.d, "Vox"), "0"), "bad=;replaced=3")
        self.assertEqual(self.files("Vox"), {"app.pyc": "nuovo", "config.json": "mio", "python/lib/a.txt": "a", "voxarium.ico": "i"})
        os.makedirs(os.path.join(self.d, "Rem"))
        self.run_cs("install", z, os.path.join(self.d, "Rem"), "1")
        self.assertEqual(self.files("Rem"), {"voxarium.ico": "i"})

    def test_locked_file_puts_back_the_previous_version(self):
        self.put("Vox/a.pyc", "vecchio")
        locked = self.put("Vox/b.pyc", "vecchio")
        z = self._zip({"a.pyc": "nuovo", "b.pyc": "nuovo", "routes/c.pyc": "nuovo"})
        out = self.run_cs("install", z, os.path.join(self.d, "Vox"), "0", locked)
        self.assertEqual(out, "bad=b.pyc;replaced=0")
        self.assertEqual(self.files("Vox"), {"a.pyc": "vecchio", "b.pyc": "vecchio"})
        self.assertEqual(sorted(os.listdir(os.path.join(self.d, "Vox"))), ["a.pyc", "b.pyc"])

    def test_extraction_error_touches_nothing(self):
        self.put("Vox/a.pyc", "vecchio")
        z = self._zip({"a.pyc": "nuovo", "non|valido.txt": "x"})
        self.assertIn("errore", self.run_cs("install", z, os.path.join(self.d, "Vox"), "0"))
        self.assertEqual(self.files("Vox"), {"a.pyc": "vecchio"})

    def test_host_address_typed_by_hand(self):
        for text, want in (("192.168.1.50:8080", "http://192.168.1.50:8080"), (" http://192.168.1.50:8080/ ", "http://192.168.1.50:8080"),
                           ("https://1.2.3.4:8443", "https://1.2.3.4:8443"), ("casa:8080", "http://casa:8080"), ("AUTO", "auto"),
                           ("ftp://x", "null"), ("due parole", "null"), ('http://a"b', "null")):
            self.assertEqual(self.run_cs("url", text), want, text)

    def test_panel_port_from_config(self):
        for text, want in (('{"web_port": 8090}', "8090"), ('{"web_port": "8091", "x": 1}', "8091"), ('{"web_port": 80}', "8080"),
                           ('{"web_port": 8443}', "8080"), ('{"web_port": 123456}', "8080"), ("{}", "8080")):
            self.assertEqual(self.run_cs("port", self.put("config.json", text)), want, text)
        self.assertEqual(self.run_cs("port", os.path.join(self.d, "manca.json")), "8080")

    def test_other_program_on_the_port_is_recognised(self):
        answer = {}

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(answer["code"])
                self.end_headers()
                self.wfile.write(answer["body"])

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = str(srv.server_address[1])
        for code, body, want in ((200, b'{"state": "STOPPED", "crash_protection": {}}', "True"), (200, b"<h1>Tomcat</h1>", "False"),
                                 (200, b'{"state": "ok"}', "False"), (404, b"", "False"), (500, b"", "True")):
            answer.update(code=code, body=body)
            self.assertEqual(self.run_cs("panel", port), want, (code, body))


class InstallerSourceTest(unittest.TestCase):
    def test_errors_are_not_shown_as_success(self):
        src = _read("Installer.cs")
        done = src[src.index("bw.RunWorkerCompleted"):]
        self.assertIn("Program.Failed = e.Error != null || notUpdated.Count > 0;", done[:done.index("ShowStep(5)")])
        self.assertIn("return Failed ? 1 : 0;", src)
        self.assertIn("if (previousInstall) RemoveObsoleteFiles(destDir);", src)
        self.assertLess(src.index("bool previousInstall ="), src.index("InstallFiles(archive, destDir"))

    def test_uninstall_removes_backup_settings_and_certificate(self):
        src = _read("Installer.cs")
        only = src[src.index('":onlycfg'):src.index('":keep')]
        for part in ("config.json.*", "instances.json.*", "certs\\\\remote.*"):
            self.assertIn(part, only)

    def test_hidden_window_exists_from_the_start(self):
        src = _read("Launcher.cs")
        main = src[src.index("static void Main("):src.index("static void LoadLauncherConfig()")]
        self.assertEqual(main.count("CreateWindowHandle();"), 2)
        self.assertIn("mainWindow.Handle", src)


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="csm_upd_")
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_installer_gets_the_install_folder(self):
        self.assertEqual(pc_updater._installed_dir_args(self.d), [])           # cartella di sviluppo
        open(os.path.join(self.d, "launcher_config.json"), "w").close()
        self.assertEqual(pc_updater._installed_dir_args(self.d), ["--dir", self.d])
        os.mkdir(os.path.join(self.d, ".git"))
        self.assertEqual(pc_updater._installed_dir_args(self.d), [])
        self.assertIn('[dest, "--update"] + _installed_dir_args()', _read("pc_updater.py"))

    def test_recent_check_does_not_block(self):
        with mock.patch.dict(pc_updater._state, {"checked_at": pc_updater.time.time()}):
            t = threading.Thread(target=pc_updater.check_for_update, daemon=True)
            t.start()
            t.join(5)
            self.assertFalse(t.is_alive())

    def test_linux_update_keeps_custom_folder(self):
        archive = os.path.join(self.d, "v.tar.gz")
        with tarfile.open(archive, "w:gz") as tf:
            info = tarfile.TarInfo("voxarium/install.sh")
            info.size = 1
            tf.addfile(info, io.BytesIO(b"\n"))
        app = os.path.join(self.d, "app")
        os.makedirs(os.path.join(app, "venv"))
        out = os.path.join(self.d, "out")
        os.makedirs(out)
        with mock.patch.object(pc_updater.subprocess, "Popen") as popen, \
                mock.patch.object(pc_updater.tempfile, "mkdtemp", return_value=out), \
                mock.patch.object(pc_updater.shutil, "which", return_value="/usr/bin/systemd-run"):
            pc_updater._run_linux_update(archive, app)
        self.assertIn(f"--setenv=VOXARIUM_DIR={app}", popen.call_args.args[0])
        self.assertEqual(popen.call_args.kwargs["env"]["VOXARIUM_DIR"], app)

    def test_install_sh_rebuilds_a_broken_venv(self):
        sh = _read("linux/install.sh")
        self.assertIn('if ! "$APP_DIR/venv/bin/python" -m pip --version >/dev/null 2>&1; then', sh)
        self.assertIn('python3 -m venv --clear "$APP_DIR/venv"', sh)


class PublishReleaseTest(unittest.TestCase):
    TAG = f"v{publish_release.PC_VERSION}-b{publish_release.PC_BUILD}"

    def _publish(self, existing, fail_on=None):
        calls = []

        def request(method, url, token, data=None, content_type="application/json"):
            calls.append((method, url))
            if fail_on and fail_on in url:
                raise urllib.error.URLError("rete assente")
            if method == "GET":
                return existing
            if method in ("POST", "PATCH") and "name=" not in url:
                calls.append(json.loads(data)["draft"])
                return {"id": 7, "upload_url": "https://up/7/assets{?name}", "html_url": "https://x"}
            return {}

        setup = tempfile.NamedTemporaryFile(delete=False)
        setup.write(b"exe")
        setup.close()
        self.addCleanup(os.remove, setup.name)
        with mock.patch.object(publish_release, "_request", request), mock.patch.object(publish_release, "_token", lambda: "t"), \
                mock.patch.object(publish_release, "SETUP_PATH", setup.name), mock.patch("builtins.print"):
            try:
                publish_release.main("note")
                return calls, None
            except SystemExit as e:
                return calls, str(e.code)

    def test_public_only_after_all_files(self):
        calls, err = self._publish([{"id": 1, "tag_name": "v1-b1", "draft": True}])
        self.assertIsNone(err)
        self.assertEqual([c for c in calls if isinstance(c, bool)], [True, False])
        self.assertEqual(calls[-2][0], "PATCH")
        self.assertTrue(calls[-3][1].endswith("name=pc_version.json"))
        self.assertNotIn("DELETE", [c[0] for c in calls if isinstance(c, tuple)])

    def test_interrupted_upload_stays_draft_and_can_be_repeated(self):
        calls, err = self._publish([], fail_on="name=pc_version.json")
        self.assertIn("bozza", err)
        self.assertNotIn(False, calls)
        calls, err = self._publish([{"id": 7, "tag_name": self.TAG, "draft": True}])
        self.assertIsNone(err)
        self.assertTrue(any(c[0] == "DELETE" and c[1].endswith("/releases/7") for c in calls if isinstance(c, tuple)))

    def test_published_version_is_never_replaced(self):
        calls, err = self._publish([{"id": 7, "tag_name": self.TAG, "draft": False}])
        self.assertIn("già pubblicata", err)
        self.assertEqual([c[0] for c in calls if isinstance(c, tuple)], ["GET"])


if __name__ == "__main__":
    unittest.main()
