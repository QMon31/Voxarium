"""Correzioni del 29/12 in app.py e routes/: cambio di cartella dalle Impostazioni, codifica di server.properties,
aggiornamenti in /api/mods, blocchi durante backup e installazioni, server cambiato nel file manager, disco pieno."""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

from fastapi import HTTPException

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app as app_mod  # noqa: E402
import instance_manager  # noqa: E402
from platform_utils import CONFIG_NOT_SAVED_MSG  # noqa: E402
from routes import files, instances, mods, properties_metrics, server_creation, store  # noqa: E402


class ApiCase(unittest.TestCase):
    """Due server finti (A attivo) in una cartella temporanea; niente config.json o instances.json veri."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name
        self.a, self.b = os.path.join(self.dir, "A"), os.path.join(self.dir, "B")
        for d, port in ((self.a, 26001), (self.b, 26002)):
            os.makedirs(d)
            self._write(os.path.join(d, "server.properties"), f"server-port={port}\n".encode())
        self.inst_file = os.path.join(self.dir, "instances.json")
        with open(self.inst_file, "w", encoding="utf-8") as f:
            json.dump([
                {"id": "a", "name": "A", "server_dir": self.a, "server_run_bat": "run.bat", "server_command": "java -jar a.jar",
                 "server_port": 26001, "server_type": "forge", "mc_version": "1.20.1", "is_active": True},
                {"id": "b", "name": "B", "server_dir": self.b, "server_run_bat": "run.bat", "server_command": "java -jar b.jar",
                 "server_port": 26002, "server_type": "paper", "mc_version": "1.20.1", "is_active": False}], f)
        m = app_mod.manager
        cfg = {**m.config, "server_dir": self.a, "server_run_bat": "", "server_command": "java -jar a.jar",
               "server_port": 26001, "web_port": 8080}
        patches = [mock.patch.object(mod, "verify_admin_access")
                   for mod in (app_mod, files, instances, mods, properties_metrics, server_creation, store)]
        patches += [mock.patch.object(mod, "request_minecraft_port_sync")
                    for mod in (app_mod, files, instances, properties_metrics)]
        patches += [
            mock.patch.object(app_mod, "verify_host_only_access"),
            mock.patch.object(server_creation, "verify_host_only_access"),
            mock.patch.object(m, "config", cfg),
            mock.patch.object(m, "config_path", os.path.join(self.dir, "config.json")),
            mock.patch.object(m, "state", "STOPPED"),
            mock.patch.object(app_mod.backup_mgr, "is_running", False),
            mock.patch.object(app_mod.backup_mgr, "server_dir", self.a),
            mock.patch.object(instance_manager, "INSTANCES_FILE", self.inst_file),
            mock.patch.object(instance_manager, "CONFIG_FILE", os.path.join(self.dir, "config.json")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.req = mock.Mock(headers={})

    @staticmethod
    def _write(path, data):
        with open(path, "wb") as f:
            f.write(data)

    @staticmethod
    def _read(path):
        with open(path, "rb") as f:
            return f.read()

    def _port(self, d):
        return instances._properties_port(d)

    def _fails(self, code, fn, *args, **kw):
        with self.assertRaises(HTTPException) as ctx:
            fn(*args, **kw)
        self.assertEqual(ctx.exception.status_code, code, ctx.exception.detail)
        return ctx.exception.detail


class SettingsFolderChangeTest(ApiCase):
    def _save(self, **kw):
        return app_mod.update_config(app_mod.ConfigUpdateRequest(**kw), self.req)

    def test_port_of_previous_server_is_not_written_in_the_new_one(self):
        res = self._save(server_dir=self.b, server_port=app_mod.get_config(self.req)["server_port"])
        self.assertEqual((self._port(self.a), self._port(self.b)), (26001, 26002))
        self.assertEqual(res["config"]["server_port"], 26002)
        self.assertEqual({i["id"]: i["server_port"] for i in instance_manager.load_instances_data()},
                         {"a": 26001, "b": 26002})

    def test_port_chosen_by_the_user_is_still_written(self):
        self._save(server_dir=self.b, server_port=26005)
        self.assertEqual((self._port(self.a), self._port(self.b)), (26001, 26005))
        self._save(server_dir=self.b, server_port=26006)   # stessa cartella
        self.assertEqual(self._port(self.b), 26006)

    def test_first_server_accepts_the_port(self):
        app_mod.manager.config["server_dir"] = ""
        self._save(server_dir=self.b, server_port=26001)
        self.assertEqual(self._port(self.b), 26001)

    def test_command_and_port_come_from_the_new_server(self):
        os.remove(os.path.join(self.b, "server.properties"))
        self._save(server_dir=self.b, server_port=26001)
        cfg = app_mod.manager.config
        self.assertEqual((cfg["server_command"], cfg["server_port"]), ("java -jar b.jar", 26002))
        with open(app_mod.manager.config_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["server_command"], "java -jar b.jar")

    def test_unknown_folder_does_not_inherit_the_old_command(self):
        c = os.path.join(self.dir, "C")
        os.makedirs(c)
        self._save(server_dir=c, server_port=26001)
        active = instance_manager.get_active_instance()
        self.assertEqual(os.path.normcase(active["server_dir"]), os.path.normcase(c))
        self.assertNotIn("a.jar", app_mod.manager.config["server_command"])
        self.assertNotIn("a.jar", active["server_command"])
        self.assertNotEqual(active["server_port"], 26001)

    def test_command_sent_with_the_folder_wins(self):
        self._save(server_dir=self.b, server_command="java -jar mio.jar")
        self.assertEqual(app_mod.manager.config["server_command"], "java -jar mio.jar")
        self.assertEqual(instance_manager.get_active_instance()["server_command"], "java -jar mio.jar")

    def test_second_save_after_a_full_disk_completes_the_switch(self):
        """Dopo il 507 il pannello diceva "riuscito" senza cambiare server, e il server A prendeva il run.bat di B."""
        real, calls = instance_manager.save_instances_data, []

        def first_fails(data):
            calls.append(1)
            return False if len(calls) == 1 else real(data)
        bat = os.path.join(self.b, "run.bat")
        with mock.patch.object(instance_manager, "save_instances_data", side_effect=first_fails):
            self._fails(507, self._save, server_dir=self.b, server_run_bat=bat, server_port=26001)
            self.assertEqual((app_mod.manager.config["server_dir"], app_mod.backup_mgr.server_dir), (self.a, self.a))
            self._save(server_dir=self.b, server_run_bat=bat, server_port=26001)
        data = {i["id"]: i for i in instance_manager.load_instances_data()}
        self.assertTrue(data["b"]["is_active"])
        self.assertEqual((data["a"]["server_run_bat"], self._port(self.b)), ("run.bat", 26002))

    def test_empty_command_of_the_new_server_is_used(self):
        data = instance_manager.load_instances_data()
        data[1]["server_command"] = ""
        instance_manager.save_instances_data(data)
        self._save(server_dir=self.b)
        self.assertEqual(app_mod.manager.config["server_command"], "")

    def test_instances_file_not_written_is_reported(self):
        with mock.patch.object(instance_manager, "save_instances_data", return_value=False):
            self.assertEqual(self._fails(507, self._save, server_dir=self.b), CONFIG_NOT_SAVED_MSG)


class ModsUpdatesTest(ApiCase):
    def _updates(self, *names):
        return {"updates_by_file": {n: {"folder": f, "version_number": "2"} for f, n in names}}

    def _list(self, data):
        with mock.patch.object(mods.modrinth_store, "get_cached_or_check_updates", return_value=data):
            return mods.api_list_mods(self.req)

    def test_updates_by_file_with_plugins_and_without_deleted_files(self):
        for sub, name in (("mods", "a.jar"), ("mods", "b.jar"), ("plugins", "p.jar")):
            os.makedirs(os.path.join(self.a, sub), exist_ok=True)
            self._write(os.path.join(self.a, sub, name), b"x")
        res = self._list(self._updates(("mods", "a.jar"), ("mods", "tolta.jar"), ("plugins", "p.jar")))
        self.assertEqual(set(res["updates_by_file"]), {"a.jar", "p.jar"})
        self.assertEqual((res["updates_count"], res["has_updates"]), (2, True))
        self.assertEqual({m["filename"]: m["update_available"] for m in res["mods"]}, {"a.jar": True, "b.jar": False})

    def test_server_with_plugins_only(self):
        os.makedirs(os.path.join(self.a, "plugins"))
        self._write(os.path.join(self.a, "plugins", "p.jar"), b"x")
        res = self._list(self._updates(("plugins", "p.jar")))
        self.assertFalse(res["exists"])
        self.assertEqual((list(res["updates_by_file"]), res["updates_count"]), (["p.jar"], 1))

    def test_no_server(self):
        app_mod.manager.config["server_dir"] = ""
        res = self._list(self._updates(("mods", "a.jar")))
        self.assertEqual((res["updates_by_file"], res["updates_count"]), ({}, 0))


class BusyTest(ApiCase):
    def test_program_update_waits_for_server_creation(self):
        with mock.patch.object(app_mod, "server_fully_stopped", return_value=True), \
                mock.patch.object(app_mod.forge_installer, "status", "downloading"), \
                mock.patch.object(app_mod.pc_updater, "download_and_run_installer") as run:
            detail = self._fails(409, app_mod.api_pc_update_install, self.req)
            self.assertEqual(detail, "Attendi la fine dell'installazione del server in corso.")
            run.assert_not_called()
            app_mod.forge_installer.status = "completed"
            self.assertIsNone(app_mod._pc_update_blocker())

    def test_port_not_written_during_backup(self):
        with mock.patch.object(app_mod.backup_mgr, "is_running", True):
            self._fails(409, instances.api_update_instance,
                        app_mod.UpdateInstanceRequest(instance_id="a", server_port=26005), self.req)
            self._fails(409, instances.api_add_instance, app_mod.AddInstanceRequest(
                name="A", server_dir=self.a + os.sep, server_port=26006, server_type="forge", mc_version="1.20.1"), self.req)
            self.assertEqual(self._port(self.a), 26001)
            # Un altro server e il solo nome si possono cambiare
            instances.api_update_instance(app_mod.UpdateInstanceRequest(instance_id="b", server_port=26005), self.req)
            instances.api_update_instance(app_mod.UpdateInstanceRequest(instance_id="a", name="Nuovo"), self.req)
        self.assertEqual(self._port(self.b), 26005)

    def test_store_install_message(self):
        with mock.patch.object(app_mod.manager, "state", "ONLINE"):
            detail = self._fails(409, store.api_store_install, app_mod.InstallStoreRequest(project_id="p"), self.req)
        self.assertTrue(detail.startswith("Impossibile installare la mod:"), detail)


class PropertiesEncodingTest(ApiCase):
    def setUp(self):
        super().setUp()
        self.props = os.path.join(self.a, "server.properties")
        self._write(self.props, "motd=Città è più\r\nrcon.password=pàss\r\nserver-port=26001\r\n".encode("cp1252"))

    def test_raw_text_keeps_windows_encoding(self):
        raw = properties_metrics.api_get_server_properties(self.req)["raw"]
        self.assertEqual(raw, "motd=Città è più\nrcon.password=********\nserver-port=26001\n")
        properties_metrics.api_save_server_properties(
            properties_metrics.PropertiesSaveRequest(raw=raw + "max-players=9\n"), self.req)
        want = "motd=Città è più\nrcon.password=pàss\nserver-port=26001\nmax-players=9\n"
        self.assertEqual(self._read(self.props), want.replace("\n", os.linesep).encode("cp1252"))

    def test_restore_returns_accented_text(self):
        self._write(self.props + ".bak", self._read(self.props))
        res = properties_metrics.api_restore_server_properties_backup(self.req)
        self.assertIn("motd=Città è più", res["raw"])

    def test_utf8_and_unreadable_files(self):
        self._write(self.props, "motd=日本 è\n".encode("utf-8"))
        self.assertEqual(properties_metrics.api_get_server_properties(self.req)["raw"], "motd=日本 è\n")
        self._write(self.props, b"motd=x\0y\n")
        self.assertIn("motd=x", properties_metrics.api_get_server_properties(self.req)["raw"])


class CreateServerFolderTest(ApiCase):
    def test_folder_must_be_absolute(self):
        with mock.patch.object(app_mod.forge_installer, "start_installation", return_value=True) as start, \
                mock.patch.object(app_mod.manager, "_host_ram_gb", return_value=16):
            for bad in ("Minecraft_Paper_Server", " Minecraft_Paper_Server", os.path.join("a", "b")):
                detail = self._fails(400, server_creation.api_forge_install,
                                     app_mod.ForgeInstallRequest(target_dir=bad, ram_gb=2, port=26010), self.req)
                self.assertIn("percorso completo", detail)
            start.assert_not_called()
            good = os.path.join(self.dir, "Nuovo")
            server_creation.api_forge_install(
                app_mod.ForgeInstallRequest(target_dir=f" {good} ", ram_gb=2, port=26010), self.req)
            self.assertEqual(start.call_args.kwargs["target_dir"], good)


class FileManagerSwitchedServerTest(ApiCase):
    def _calls(self, **kw):
        return [(files.api_files_create, app_mod.CreateItemRequest(path="nuovo.txt", **kw)),
                (files.api_files_rename, app_mod.RenameItemRequest(path="nuovo.txt", new_name="altro.txt", **kw)),
                (files.api_files_delete, app_mod.DeleteItemRequest(path="altro.txt", **kw)),
                (files.api_files_save, app_mod.SaveFileRequest(path="server.txt", content="x", **kw))]

    def _upload(self, **kw):
        async def save(_request, path):
            self._write(path, b"up")
            return 2
        with mock.patch.object(files, "save_upload", save):
            return asyncio.run(files.api_files_upload(self.req, "up.bin", **kw))

    def test_refused_when_another_server_became_active(self):
        before = sorted(os.listdir(self.a))
        calls = self._calls(instance_id="b") + [
            (files.api_files_unzip, app_mod.UnzipItemRequest(path="x.zip", instance_id="b"))]
        for fn, req in calls:
            self.assertIn("server attivo è cambiato", self._fails(409, fn, req, self.req))
        self._fails(409, self._upload, instance_id="b")
        self.assertEqual(sorted(os.listdir(self.a)), before)

    def test_same_server_or_old_clients_work(self):
        for kw in ({"instance_id": "a"}, {}):
            for fn, req in self._calls(**kw):
                self.assertTrue(fn(req, self.req)["success"], fn.__name__)
            self.assertEqual(self._upload(**kw)["size"], 2)


class InstancesNotSavedTest(ApiCase):
    def test_507_only_when_the_list_was_not_written(self):
        calls = [("switch_instance", instances.api_switch_instance, app_mod.SwitchInstanceRequest(instance_id="b"), 409),
                 ("add_instance", instances.api_add_instance, app_mod.AddInstanceRequest(
                     name="C", server_dir=self.b, server_port=26002, server_type="paper", mc_version="1.20.1"), 400),
                 ("update_instance", instances.api_update_instance,
                  app_mod.UpdateInstanceRequest(instance_id="b", name="X"), 400),
                 ("delete_instance", instances.api_delete_instance, app_mod.DeleteInstanceRequest(instance_id="b"), 400)]
        for name, fn, req, other in calls:
            for error, code in ((CONFIG_NOT_SAVED_MSG, 507), ("Altro errore", other)):
                with mock.patch.object(instance_manager, name, return_value={"success": False, "error": error}):
                    self.assertEqual(self._fails(code, fn, req, self.req), error)


@unittest.skipUnless(sys.platform == "win32", "avvio automatico dal registro: solo Windows")
class AutostartWithoutExeTest(ApiCase):
    def test_missing_program_is_not_registered(self):
        reg = {}
        fake = types.ModuleType("winreg")
        fake.HKEY_CURRENT_USER, fake.KEY_SET_VALUE, fake.KEY_READ, fake.REG_SZ = 1, 2, 4, 1
        fake.OpenKey = lambda *a: mock.MagicMock()
        fake.SetValueEx = lambda key, name, res, typ, val: reg.__setitem__(name, val)
        fake.QueryValueEx = lambda key, name: (reg[name], 1)
        fake.DeleteValue = lambda key, name: reg.pop(name)
        with mock.patch.dict(sys.modules, {"winreg": fake}), mock.patch.dict(os.environ, {"APPDATA": self.dir}), \
                mock.patch.object(app_mod, "__file__", os.path.join(self.dir, "app.py")):
            res = app_mod.api_set_autostart(app_mod.AutoStartRequest(enabled=True), self.req)
            self.assertEqual((res, reg), ({"status": "error", "autostart": False}, {}))
            exe = os.path.join(self.dir, "Controllo Server Minecraft.exe")
            self._write(exe, b"")
            res = app_mod.api_set_autostart(app_mod.AutoStartRequest(enabled=True), self.req)
            self.assertEqual((res["status"], res["autostart"]), ("success", True))
            self.assertEqual(reg[app_mod.APP_RUN_NAME], f'"{exe}"')
            os.remove(exe)
            res = app_mod.api_set_autostart(app_mod.AutoStartRequest(enabled=False), self.req)   # spegnerlo si può
            self.assertEqual((res["status"], reg), ("success", {}))


class SystemAboutTest(ApiCase):
    def test_no_invented_release_date(self):
        with mock.patch.object(app_mod, "remote_access"), mock.patch.object(app_mod, "upnp_mgr", None), \
                mock.patch.object(app_mod.subprocess, "run", side_effect=OSError):
            about = next(r for r in app_mod.app.routes if getattr(r, "path", "") == "/api/system/about").endpoint
            res = about(self.req)
        self.assertEqual(res["version"], app_mod.PC_VERSION)
        self.assertNotIn("release_date", res)


if __name__ == "__main__":
    unittest.main()
