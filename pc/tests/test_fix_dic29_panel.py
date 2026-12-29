"""Correzioni del pannello del 29 dicembre 2026: le funzioni vere di static/app.js eseguite in Node con pagina e PC
simulati (come test_fix_panel.py), più i controlli su dizionari, stile e testi di Launcher e installer."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from test_fix_panel import HARNESS, NODE, ROOT, _function, _js

import file_manager

# Aggiunte alla pagina minima: elenchi a discesa, righe della console e copia negli appunti decise da ogni prova
EXTRA = r"""
function makeEl(extra) {
  const cls = new Set();
  return Object.assign({ children: [], style: {}, dataset: {}, textContent: '', innerHTML: '', value: '',
    classList: { add: c => cls.add(c), remove: c => cls.delete(c), contains: c => cls.has(c) },
    appendChild(c) { this.children.push(c); }, insertBefore(c) { this.children.unshift(c); },
    querySelector: () => null, querySelectorAll: () => [], setAttribute() {}, focus() {}, select() {}, remove() {},
    get childElementCount() { return this.children.length; } }, extra);
}
document.createElement = () => makeEl();
const updateText = (id, v) => { el(id).textContent = String(v); };
const wait = ms => new Promise(r => setTimeout(r, ms));
"""


def _const(src, name):
    m = re.search(r"^(?:const|let) " + name + r"\b.*;", src, re.M)
    if not m:
        raise AssertionError(f"{name} non trovato in app.js")
    return m.group(0)


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


@unittest.skipUnless(NODE, "Node non installato")
class PanelDic29Test(unittest.TestCase):

    def run_js(self, functions, body, consts=(), state=""):
        src = _js()
        code = "\n".join([HARNESS.replace("const confirm", "let confirm"), EXTRA, *(_const(src, c) for c in consts), state,
                          *(_function(src, f) for f in functions),
                          "(async () => {", body, "})().catch(e => { console.error(e); process.exit(1); });"])
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "prova.js")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run([NODE, path], capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout.strip().splitlines()[-1])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # A23: l'elenco vero di file_manager, passato alla tabella vera
    def test_file_table_uses_the_fields_sent_by_the_pc(self):
        d = tempfile.mkdtemp()
        try:
            for name in ("server.properties", "mondo.zip", "mod.jar"):
                with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
                    fh.write("x")
            files = file_manager.list_directory(d, "")["files"]
        finally:
            shutil.rmtree(d, ignore_errors=True)
        html = self.run_js(["renderFileManagerTable"], """
          const files = %s;
          const out = {};
          for (const f of files) { renderFileManagerTable([f]); out[f.name] = el('fm-table-body').innerHTML; }
          console.log(JSON.stringify(out));""" % json.dumps(files), state="const escapeJsAttr = x => x;")
        self.assertIn("openFileForEditing(", html["server.properties"])
        self.assertNotIn("unzipArchiveItem(", html["server.properties"])
        self.assertIn("unzipArchiveItem(", html["mondo.zip"])
        self.assertNotIn("openFileForEditing(", html["mod.jar"])
        for f in files:
            self.assertIn(f["modified"], html[f["name"]])

    # A24
    def test_backup_and_restore_are_allowed_after_a_crash(self):
        r = self.run_js(["triggerServerBackup", "confirmRestoreBackup"], """
          const out = {};
          for (const s of ['STOPPED', 'CRASHED', 'ONLINE', 'STARTING']) {
            currentServerState = s; asked = 0;
            await triggerServerBackup(); await confirmRestoreBackup('a.zip', 'a.zip');
            out[s] = asked;
          }
          console.log(JSON.stringify(out));""", consts=["currentServerState", "serverIsStopped"],
                        state="let asked = 0, lastBackupEstimate = null; confirm = () => { asked++; return false; };")
        self.assertEqual(r, {"STOPPED": 2, "CRASHED": 2, "ONLINE": 0, "STARTING": 0})

    SAVE = """
      let savedParts = 0;
      const isLocalHostClient = () => true, renderDefaultPinBanner = () => {}, fetchStatusHttp = () => {},
        fetchInitialNetworkInfo = () => {};
      let closed = 0;
      const closeSettingsModal = () => { closed++; }, saveJvmTuningFromSettings = async () => true;
      document.body.classList = { contains: () => false };
      Object.defineProperty(globalThis, 'navigator', { value: { userAgent: 'x' } });
      el('cfg-server-dir').value = 'C:/B'; el('cfg-server-port').value = '26001';
      const cfgPost = () => posts.filter(p => p[0] === '/api/config').pop()[1];
    """

    # A26
    def test_port_is_sent_only_when_changed(self):
        r = self.run_js(["saveSettings"], """
          const ev = { preventDefault() {} };
          loadedServerPort = '26001'; loadedAutostart = false;
          await saveSettings(ev); const same = cfgPost();
          el('cfg-server-port').value = '26005';
          await saveSettings(ev); const changed = cfgPost();
          console.log(JSON.stringify([same, changed]));""", consts=["loadedServerPort", "loadedAutostart"], state=self.SAVE)
        self.assertNotIn("server_port", r[0])
        self.assertEqual(r[0]["server_dir"], "C:/B")
        self.assertEqual(r[1]["server_port"], 26005)

    def test_autostart_is_sent_only_when_changed(self):
        r = self.run_js(["saveSettings"], """
          const ev = { preventDefault() {} }, sent = () => posts.filter(p => p[0] === '/api/autostart').length;
          el('cfg-autostart-boot').checked = false; loadedAutostart = false;
          await saveSettings(ev); const same = sent();
          el('cfg-autostart-boot').checked = true;
          await saveSettings(ev); await saveSettings(ev);
          console.log(JSON.stringify([same, sent()]));""", consts=["loadedServerPort", "loadedAutostart"], state=self.SAVE)
        self.assertEqual(r, [0, 1])

    # A31 / I48
    def test_failed_autostart_or_eco_is_not_a_success(self):
        r = self.run_js(["saveSettings"], """
          const ev = { preventDefault() {} };
          const run = async fn => { server = fn; loadedAutostart = !el('cfg-autostart-boot').checked; toasts.length = 0; closed = 0; await saveSettings(ev);
                                    return [closed, toasts.slice()]; };
          console.log(JSON.stringify([
            await run(() => reply({ status: 'success' })),
            await run(url => reply({ status: url === '/api/autostart' ? 'error' : 'success' })),
            await run(url => url === '/api/eco-mode' ? reply({ detail: 'disco pieno' }, 507) : reply({})),
          ]));""", consts=["loadedServerPort", "loadedAutostart"], state=self.SAVE)
        self.assertEqual(r[0], [1, ["success msg.impostazioni_configurazione_salvate_successo"]])
        for closed, toasts in r[1:]:
            self.assertEqual(closed, 0)
            self.assertEqual(len(toasts), 1)
            self.assertTrue(toasts[0].startswith("error msg.impostazione_non_salvata"), toasts)
        self.assertIn("disco pieno", r[2][1][0])

    # A27
    def test_updates_already_found_are_shown_on_load(self):
        r = self.run_js(["loadModsList"], """
          server = () => reply({ mods: [{ filename: 'a.jar' }], total: 1, updates_count: 1,
                                 updates_by_file: { 'a.jar': { version_number: '2' } } });
          await loadModsList();
          console.log(JSON.stringify([availableModUpdatesCount, Object.keys(availableModUpdates), synced]));""",
                        state="""let allMods = [], availableModUpdates = {}, availableModUpdatesCount = 0, synced = 0;
                          const syncModUpdateBadges = () => { synced++; }, renderMods = () => {};""")
        self.assertEqual(r, [1, ["a.jar"], 1])

    # A30 / I41
    def test_router_port_shows_both_ports(self):
        r = self.run_js(["renderUPnPStatus"], """
          const out = [];
          for (const u of [{ port: 25565, external_port: 32770, active: true }, { port: 25565, external_port: null },
                           { port: 25565, external_port: 25565, active: true }]) {
            renderUPnPStatus(u); out.push(el('upnp-mapped-port').textContent);
          }
          console.log(JSON.stringify(out));""", consts=["currentUPnP"])
        self.assertEqual(r, ["32770 → 25565 TCP", "25565 TCP", "25565 TCP"])
        self.assertEqual(_js().count("getElementById('upnp-mapped-port')"), 1)

    # I35
    def test_new_server_folder_is_always_a_full_path(self):
        r = self.run_js(["getInstallerFolder", "openForgeInstallerModal"], """
          const out = [];
          for (const [desktop, value] of [['C:\\\\Users\\\\u\\\\Desktop', ''], ['/home/u/Scrivania', ''],
                                          ['C:\\\\Users\\\\u\\\\Desktop', 'D:\\\\Giochi\\\\Mio']]) {
            cachedDesktopDir = ''; el('forge-inst-dir').value = value;
            server = () => reply({ desktop_dir: desktop, default_dir: desktop + '/Minecraft_Server' });
            await openForgeInstallerModal();
            out.push(el('forge-inst-dir').value);
          }
          console.log(JSON.stringify(out));""", consts=["cachedDesktopDir"], state="""
          const isLocalHostClient = () => true, openModal = () => {}, limitInstallRamOptions = () => {},
            checkExistingForgeInstall = () => {}, renderForgeVersions = () => {}, renderNeoForgeVersions = () => {},
            renderVanillaVersions = () => {}, renderPaperVersions = () => {}, renderFabricVersions = () => {};
          let cachedForgeVersions, cachedNeoForgeVersions, cachedVanillaVersions, cachedPaperVersions, cachedFabricVersions;
          const selectServerType = () => {
            const i = el('forge-inst-dir'); if (!i.value) i.value = getInstallerFolder('Minecraft_Forge_Server');
          };""")
        self.assertEqual(r, ["C:\\Users\\u\\Desktop\\Minecraft_Forge_Server", "/home/u/Scrivania/Minecraft_Forge_Server",
                             "D:\\Giochi\\Mio"])

    # I36
    def test_websocket_comes_back_after_a_late_pin(self):
        r = self.run_js(["ensureAdminLogin", "initWebSocket"], """
          initWebSocket();
          sockets[0].readyState = 3; sockets[0].onclose({ code: 4401 });      // PIN annullato
          await wait(20);
          const afterCancel = sockets.length;
          _pinPromptPaused = false; pin = '123456';
          server = () => reply({ token: 'nuovo' });
          const ok = await ensureAdminLogin();                                 // chiesto da una fetch
          const afterLogin = sockets.length;
          initWebSocket();                                                     // riconnessione già in programma
          console.log(JSON.stringify([afterCancel, ok, afterLogin, sockets.length, sockets[1].url]));
          process.exit(0);""", consts=["ws", "_loginPromise", "_pinPromptPaused"], state="""
          let pin = null; const store = {};
          const prompt = () => pin;
          localStorage.getItem = k => store[k] || null; localStorage.setItem = (k, v) => { store[k] = v; };
          const _origFetch = (u, o) => fetch(u, o);
          window.location = { protocol: 'http:', host: 'x' };
          const sockets = [];
          class WebSocket { constructor(url) { this.url = url; this.readyState = 0; sockets.push(this); } }
          Object.assign(WebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });""")
        self.assertEqual(r[:4], [1, True, 2, 2])
        self.assertIn("token=nuovo", r[4])

    # I37 / I38
    def test_generated_commands_are_valid(self):
        src = _js()
        start = src.index("const FULL_MINECRAFT_COMMANDS")
        table = src[start:src.index("\n];", start) + 3]
        r = self.run_js([], """
          const byId = id => FULL_MINECRAFT_COMMANDS.find(c => c.id === id);
          const all = [];
          FULL_MINECRAFT_COMMANDS.forEach(c => (c.params || []).forEach(p => (p.options || []).forEach(o => {
            all.push(c.template({ [p.id]: o.val })); })));
          console.log(JSON.stringify([byId('cmd_title').template({ text: 'Dico "ciao" \\\\o/' }),
            byId('cmd_advancement_grant').template({}), all]));""", state=table)
        self.assertEqual(json.loads(r[0][r[0].index("{"):])["text"], 'Dico "ciao" \\o/')
        self.assertEqual(r[1], "advancement grant @p everything")
        self.assertGreater(len(r[2]), 20)
        for cmd in r[2]:
            self.assertNotIn("type=monster", cmd)
            self.assertFalse(cmd.endswith(" through"), cmd)

    COPY = ["flashCopied", "copyRawText", "fallbackExecCopy", "copyWithToast"]
    CLIP = """
      let clip = null, execOk = false; const copied = [];
      Object.defineProperty(globalThis, 'navigator', { value: { get clipboard() { return clip; } } });
      document.execCommand = () => execOk; document.body.removeChild = () => {};
    """

    # I39
    def test_copy_button_gets_its_text_back_after_two_clicks(self):
        r = self.run_js(self.COPY, """
          clip = { writeText: async () => {} };
          const btn = { innerHTML: 'Copia IP', style: {} };
          await copyRawText('a', btn, 'Copiato!'); await wait(200); await copyRawText('a', btn, 'Copiato!');
          const during = btn.innerHTML; await wait(1700);
          console.log(JSON.stringify([during, btn.innerHTML]));""", consts=["copiedButtons"], state=self.CLIP)
        self.assertEqual(r, ["Copiato!", "Copia IP"])

    # I40
    def test_copy_works_over_http_and_failure_is_not_success(self):
        fns = self.COPY + ["copyRawPropertiesText", "copyForgeLogs", "copyConfigFileContent"]
        r = self.run_js(fns, """
          el('properties-raw-text').value = 'a=1'; el('forge-install-terminal').textContent = 'log';
          el('config-editor-textarea').value = 'x';
          const run = async () => { toasts.length = 0; copyRawPropertiesText(); copyForgeLogs(); copyConfigFileContent();
                                    await wait(20); return toasts.map(x => x.split(' ')[0]); };
          const http = (execOk = true, await run());                       // niente navigator.clipboard
          clip = { writeText: async () => { throw new Error('negato'); } };
          const denied = (execOk = false, await run());
          console.log(JSON.stringify([http, denied]));""", consts=["copiedButtons"], state=self.CLIP)
        self.assertEqual(r, [["success"] * 3, ["error"] * 3])

    # I42
    def test_crash_banner_without_auto_restart(self):
        src = _js()
        start = src.index("  // 2. Crash Banner")
        block = src[start:src.index("  // 2b. Server Dir Warning Banner")]
        r = self.run_js([], """
          const show = cp => { el('crash-desc').innerHTML = el('crash-desc').textContent = '';
                               banner({ state: 'CRASHED', crash_protection: cp });
                               return el('crash-desc').innerHTML + el('crash-desc').textContent; };
          console.log(JSON.stringify([show({ auto_restart_enabled: false, countdown: 0 }),
                                      show({ auto_restart_enabled: true, countdown: 7 })]));""",
                        state="function banner(data) {\n" + block + "\n}")
        self.assertEqual(r[0], "banner.riavvio_automatico_spento")
        self.assertIn(">7<", r[1])

    # I43
    def test_chat_filter_counts_only_player_messages(self):
        r = self.run_js(["classifyLogLine", "updateConsoleCounters", "lineMatchesConsoleFilter", "appendLogLine"], """
          activeConsoleLevelFilter = 'chat';
          els['console-terminal'] = makeEl({ id: 'console-terminal' });
          const lines = ['[12:00:00] [Server thread/INFO]: <Steve> ciao', '[12:00:00 INFO]: [Not Secure] <Alex> hi',
            '[12:00:00] [Server thread/INFO] [minecraft/MinecraftServer]: <Bob> hey',
            '\\tat net.minecraft.world.World.<init>(World.java:10)', '[12:00:00] [main/WARN]: a <b> c',
            '[12:00:00] [main/INFO]: Uso: List<String> x'];
          lines.forEach(appendLogLine);
          const shown = els['console-terminal'].children.filter(d => d.style.display !== 'none').length;
          console.log(JSON.stringify([shown, el('cfilter-count-chat').textContent, el('cfilter-count-errors').textContent]));""",
                        consts=["cachedConsoleLogs", "activeConsoleLevelFilter", "consoleSearchQuery", "CHAT_LOG_LINE"])
        self.assertEqual(r, [3, 3, 1])

    # I44
    def test_errors_after_reconnect_and_with_search(self):
        r = self.run_js(["initWebSocket", "errorMatchesSearch", "appendErrorItem"], """
          cachedServerErrors = [{ message: 'vecchio' }];
          initWebSocket();
          ws.onmessage({ data: JSON.stringify({ type: 'init', errors: [{ message: 'a' }, { message: 'b' }, { message: 'c' }] }) });
          els['errors-feed-container'] = makeEl();
          serverErrorsSearchQuery = 'zzz';
          appendErrorItem({ message: 'altro' }); const hidden = els['errors-feed-container'].children.length;
          appendErrorItem({ message: 'con ZZZ' });
          console.log(JSON.stringify([reloads, hidden, els['errors-feed-container'].children.length, cachedServerErrors.length]));""",
                        consts=["ws", "lastWsMessageAt", "cachedServerErrors", "serverErrorsSearchQuery"], state="""
          let reloads = 0;
          const renderFullStatus = () => {}, renderErrorsFeed = () => {}, fetchErrors = () => { reloads++; };
          window.location = { protocol: 'http:', host: 'x' };
          class WebSocket {}""")
        self.assertEqual(r, [1, 0, 1, 3])   # init porta solo gli ultimi errori: si rilegge l'elenco intero

    # I47
    def test_24h_chart_stops_when_leaving_its_tab(self):
        r = self.run_js(["stopMetrics24hRefresh", "goHome", "switchMainTab"], """
          const out = [];
          for (const next of ['tab-console', 'tab-chat', 'tab-mods', 'home']) {
            switchMainTab('tab-metrics-24h'); const on = !!metrics24hAutoRefreshTimer;
            switchMainTab(next); out.push([on, !!metrics24hAutoRefreshTimer]);
          }
          console.log(JSON.stringify(out));""", consts=["metrics24hAutoRefreshTimer"], state="""
          let unreadChatCount = 0;
          document.querySelector = () => null; window.scrollTo = () => {};
          els['console-terminal'] = makeEl(); els['cmd-input'] = makeEl(); els['chat-stream-box'] = makeEl();
          const loadMetrics24h = () => {}, loadModsList = () => {}, fetchTerminalLogs = () => {}, fetchChatHistory = () => {},
            resizeCanvas = () => {}, drawChart = () => {}, toggleSidebarDrawer = () => {};""")
        self.assertEqual(r, [[True, False]] * 4)

    # I50
    def test_proposed_version_for_each_type(self):
        r = self.run_js(["selectInstallerVersion"], """
          const pick = (list, prev, def) => { const s = { options: list.map(value => ({ value })), value: '' };
                                              selectInstallerVersion(s, prev, def); return s.value; };
          console.log(JSON.stringify([pick(['26.3', '1.20.1', '1.5.2'], '', DEFAULT_MC_VERSION.forge),
            pick(['26.3', '1.21.1'], '', '1.20.1'), pick(['26.3', '1.20.1'], '26.3', '1.20.1'),
            pick(['26.3', '1.20.4'], 'tolta', DEFAULT_MC_VERSION.paper)]));""", consts=["DEFAULT_MC_VERSION"])
        self.assertEqual(r, ["1.20.1", "26.3", "26.3", "1.20.4"])

    # I52
    def test_file_operations_name_the_server_of_the_list(self):
        r = self.run_js(["loadDirectoryFiles", "deleteFileManagerItem", "promptRenameItem", "promptCreateNewItem",
                         "unzipArchiveItem", "handleFileManagerUpload"], """
          const urls = [];
          server = (url, o) => { urls.push(url); return reply({ files: [] }); };
          await loadDirectoryFiles('mods');
          active = 'altro';            // il server cambia mentre l'elenco è aperto
          const reload = loadDirectoryFiles; loadDirectoryFiles = () => {};
          await deleteFileManagerItem('a', 'a', false); await promptRenameItem('a', 'a'); await promptCreateNewItem(true);
          await unzipArchiveItem('a.zip');
          posts.length = 4;
          const parse = JSON.parse; JSON.parse = x => x;
          await handleFileManagerUpload({ target: { files: [{ name: 'x.txt' }], value: 'x' } });
          JSON.parse = parse;
          console.log(JSON.stringify([posts.slice(0, 4).map(p => p[1].instance_id), urls.pop()]));""",
                        consts=["currentFileManagerPath", "fileManagerInstanceId", "fileManagerLoadSeq"], state="""
          let currentFileManagerFiles, active = 'primo';
          const fetchActiveInstanceId = async () => active, prompt = () => 'nuovo';
          const renderFileManagerBreadcrumbs = () => {}, renderFileManagerTable = () => {};""")
        self.assertEqual(r[0], ["primo"] * 4)
        self.assertIn("&instance_id=primo", r[1])

    def test_slow_folder_does_not_replace_the_next_one(self):
        r = self.run_js(["loadDirectoryFiles"], """
          let first; const slow = new Promise(r => { first = r; });
          server = url => url.includes('lenta') ? slow : reply({ files: ['veloce'] });
          const a = loadDirectoryFiles('lenta'); await wait(5);
          await loadDirectoryFiles('veloce');
          first(reply({ files: ['lenta'] })); await a;
          console.log(JSON.stringify(currentFileManagerFiles));""",
                        consts=["currentFileManagerPath", "fileManagerInstanceId", "fileManagerLoadSeq"], state="""
          let currentFileManagerFiles;
          const fetchActiveInstanceId = async () => 'x';
          const renderFileManagerBreadcrumbs = () => {}, renderFileManagerTable = () => {};""")
        self.assertEqual(r, ["veloce"])

    # Testi: I45, I46, D13 e messaggi del PC, con il motore vero e il dizionario inglese
    def test_new_texts_are_translated(self):
        code = """
          const window = globalThis; globalThis.navigator || (globalThis.navigator = {});
          globalThis.alert = globalThis.confirm = globalThis.prompt = () => {};
          globalThis.localStorage = { getItem: () => 'en', setItem() {} };
          globalThis.document = { readyState: 'loading', addEventListener() {} };
          globalThis.MutationObserver = class {};
        """ + "\n".join(_read("static", f) for f in ("i18n_it.js", "i18n_en.js", "i18n.js")) + """
          console.log(JSON.stringify([
            t('defaults.espulso_dall_amministratore'), t('defaults.bannato_dall_amministratore'),
            t('msg.mod_disattivata', "Tom & Jerry's.jar"), t('msg.vuoi_estrarre_questo_archivio_zip'),
            t("Impossibile installare la mod: il server Minecraft è in esecuzione e blocca i file .jar. Spegni il server prima di procedere."),
            t("Attendi la fine dell'installazione del server in corso."),
            t("Backup completato in 5s: 10 MB, ma la copia su Google Drive non è riuscita: cartella di Google Drive non raggiungibile"),
            t("Scrivi il percorso completo della cartella in cui installare il server.")]));"""
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "prova.cjs")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run([NODE, path], capture_output=True, text=True, encoding="utf-8", timeout=30)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out[0], "Kicked by the administrator")
        self.assertEqual(out[1], "Banned by the administrator")
        self.assertEqual(out[2], "Mod disabled: Tom & Jerry's.jar")
        self.assertIn("will be replaced", out[3])
        self.assertTrue(out[4].startswith("Unable to install the mod"))
        self.assertTrue(out[5].startswith("Wait for the server installation"))
        self.assertTrue(out[6].endswith("Google Drive folder not reachable"), out[6])
        self.assertNotIn("Scrivi", out[7])


class PanelDic29SourceTest(unittest.TestCase):

    def test_no_code_for_things_that_never_happen(self):
        js = _js()
        for gone in ("error_item", "msg.crash_reports", "s.release_date", "new Notification(", "'v4.9.5'",
                     "'Espulso dall", "<b>Eccezione:</b>", "> oppure <", "ottimizzato.</li>"):
            self.assertNotIn(gone, js)

    # I56
    def test_css_variables_are_defined(self):
        css = _read("static", "style.css") + _read("static", "theme.css")
        everywhere = css + _read("static", "index.html") + _js()
        defined = set(re.findall(r"(--[\w-]+)\s*:", everywhere)) | set(re.findall(r"setProperty\('(--[\w-]+)'", everywhere))
        self.assertEqual(set(re.findall(r"var\((--[\w-]+)\)", css)) - defined, set())

    # I53
    def test_launcher_webview_error_is_translated(self):
        src = _read("Launcher.cs")
        self.assertNotIn("Inizializzazione WebView2 non riuscita", src)
        for key in ("err.webview", "err.webview_browser"):
            self.assertEqual(src.count('{ "%s", "' % key), 6)

    # I54
    def test_installer_does_not_promise_a_cloud_search(self):
        for name in ("Installer.cs", "InstallerI18n.cs"):
            self.assertNotIn("LAN & Cloud", _read(name))
        text = re.search(r"\"(Lascia 'auto' per cercare[^\"]*)\"", _read("Installer.cs")).group(1)
        self.assertIn('new[] { "' + text + '"', _read("InstallerI18n.cs"))


if __name__ == "__main__":
    unittest.main()
