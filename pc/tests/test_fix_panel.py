"""Correzioni del pannello web: le funzioni vere di static/app.js eseguite in Node con pagina e PC simulati.
Senza Node le prove che lo richiedono si saltano."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")

# Pagina minima: elementi creati al volo, messaggi raccolti in "toasts", risposte del PC decise da ogni prova
HARNESS = r"""
const els = {}, toasts = [], posts = [];
function el(id) {
  return els[id] || (els[id] = { id, value: '', style: {}, dataset: {}, textContent: '', innerHTML: '',
    classList: { contains: () => ACTIVE.includes(id), add() {}, remove() {} }, click() { clicked.push(this.href); }, remove() {} });
}
let ACTIVE = [];
const clicked = [];
const document = { getElementById: el, createElement: () => ({ style: {}, click() { clicked.push(this.href); }, remove() {} }),
  body: { appendChild() {} }, querySelectorAll: () => [] };
const window = { innerWidth: 1200, Notification: null };
const t = (k, ...a) => k + (a.length ? ':' + a.join('|') : '');
const th = t;
const escapeHtml = x => x;
const showToast = (m, l) => toasts.push(l + ' ' + m);
const alert = m => toasts.push('alert ' + m);
const confirm = () => true;
const syncModalScrollLock = () => {}, closeAllDropdowns = () => {}, updateConfigFileStats = () => {}, restartServer = () => {};
const reply = (o, status = 200) => ({ ok: status < 400, status, statusText: '', json: async () => o, clone() { return this; },
  headers: { get: () => null } });
let server = () => reply({});
const fetch = async (url, o) => {
  if (o && o.body) posts.push([url, JSON.parse(o.body)]);
  return server(url, o);
};
const localStorage = { getItem: () => null, setItem() {} };
"""


def _js():
    with open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8") as fh:
        return fh.read()


def _function(src, name):
    m = re.search(r"^(?:async )?function " + name + r"\(.*?^\}", src, re.M | re.S)
    if not m:
        raise AssertionError(f"funzione {name} non trovata in app.js")
    return m.group(0)


@unittest.skipUnless(NODE, "Node non installato")
class PanelBehaviourTest(unittest.TestCase):

    def run_js(self, functions, state, body):
        src = _js()
        code = "\n".join([HARNESS, state, *(_function(src, f) for f in functions),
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

    CONFIG = ["setConfigEditorReady", "fetchActiveInstanceId", "onConfigFileSelected", "saveCurrentConfigFile",
              "restoreConfigFileBackup"]
    CONFIG_STATE = ("let currentSelectedConfigFile = '', configFileReady = false, configFileInstanceId, configFileSeq = 0;"
                    "let currentInstancesData = { instances: [] };")

    def test_config_file_not_read_cannot_be_saved(self):
        for failure in ("return reply({ status: 'error', message: 'Errore lettura file' });",
                        "throw new Error('Failed to fetch');", "return reply({ detail: 'x' }, 500);"):
            out = self.run_js(self.CONFIG, self.CONFIG_STATE, """
                server = (u, o) => { if (u === '/api/instances') return reply({ active_instance: { id: 'A' } }); %s };
                await onConfigFileSelected('config/x.toml');
                await saveCurrentConfigFile();
                console.log(JSON.stringify({ posts, text: el('config-editor-textarea').value,
                  disabled: el('btn-config-editor-save').disabled, msg: el('config-editor-status-msg').textContent }));
            """ % failure)
            self.assertEqual(out["posts"], [])
            self.assertEqual(out["text"], "")
            self.assertTrue(out["disabled"])
            self.assertTrue(out["msg"].startswith("msg.file_non_letto"))

    def test_config_file_write_and_restore_errors_are_not_success(self):
        out = self.run_js(self.CONFIG, self.CONFIG_STATE, """
            server = (u, o) => {
              if (u === '/api/instances') return reply({ active_instance: { id: 'A' } });
              if (o) return reply({ status: 'error', message: 'Permission denied' });
              return reply({ status: 'success', content: 'a=1' });
            };
            await onConfigFileSelected('config/x.toml');
            await saveCurrentConfigFile();
            await restoreConfigFileBackup();
            console.log(JSON.stringify({ posts, toasts, text: el('config-editor-textarea').value,
              disabled: el('btn-config-editor-save').disabled }));
        """)
        self.assertEqual(out["posts"][0][1], {"path": "config/x.toml", "content": "a=1", "instance_id": "A"})
        self.assertEqual(out["posts"][1][1]["instance_id"], "A")
        self.assertEqual(len(out["toasts"]), 2)
        for toast in out["toasts"]:
            self.assertTrue(toast.startswith("error ") and "Permission denied" in toast, toast)
        self.assertEqual(out["text"], "a=1")
        self.assertFalse(out["disabled"])

    EDITOR = ["fetchActiveInstanceId", "openFileForEditing", "saveActiveFileManagerFile"]
    EDITOR_STATE = ("let activeEditingFilePath = null, activeEditingInstanceId, fileEditorSeq = 0;"
                    "let currentInstancesData = { instances: [] };")

    def test_file_too_big_is_not_emptied(self):
        out = self.run_js(self.EDITOR, self.EDITOR_STATE, """
            server = u => u.startsWith('/api/files/read') ? reply({ detail: 'File troppo grande' }, 400) : reply({});
            await openFileForEditing('logs/big.log', 'big.log');
            await saveActiveFileManagerFile();
            console.log(JSON.stringify({ posts, disabled: el('btn-fm-editor-save').disabled }));
        """)
        self.assertEqual(out, {"posts": [], "disabled": True})

    def test_slow_answer_does_not_end_in_the_next_file(self):
        out = self.run_js(self.EDITOR, self.EDITOR_STATE, """
            let release;
            server = (u, o) => {
              if (u === '/api/instances') return reply({ active_instance: { id: 'S1' } });
              if (u.includes('A.txt')) return new Promise(r => { release = () => r(reply({ content: 'CONTENUTO A' })); });
              return reply({ content: 'contenuto b' });
            };
            const slow = openFileForEditing('A.txt', 'A.txt');
            await new Promise(r => setTimeout(r, 20));
            await openFileForEditing('B.txt', 'B.txt');
            release();
            await slow;
            await saveActiveFileManagerFile();
            console.log(JSON.stringify(posts));
        """)
        self.assertEqual(out, [["/api/files/save", {"subpath": "B.txt", "content": "contenuto b", "instance_id": "S1"}]])

    PROPS = ["fetchActiveInstanceId", "propSelectFromFile", "propSelectToFile", "getInputVal", "saveServerProperties",
             "saveRawProperties", "loadServerProperties", "reloadAfterServerChange", "switchInstance"]
    PROPS_STATE = r"""
        const PROP_NUMERIC_VALUES = { difficulty: ['peaceful', 'easy', 'normal', 'hard'],
          gamemode: ['survival', 'creative', 'adventure', 'spectator'] };
        let currentServerProperties = {}, propertiesLoaded = false, propertiesInstanceId, propertiesLoadSeq = 0;
        let isPropertiesRawMode = false, serverChangeCount = 0, currentFileManagerPath = 'x', currentSelectedConfigFile = '';
        let availableModUpdates = {}, availableModUpdatesCount = 0, currentStoreResults = [], currentStoreInstalledList = [];
        let currentStoreActiveView = 'catalog', modsLoads = 0;
        let currentInstancesData = { active_instance_id: 'A', instances: [{ id: 'A' }] };
        const getCheckboxVal = () => 'true', syncModUpdateBadges = () => {}, fetchStatusHttp = async () => {};
        const loadInstancesList = async () => {}, loadModsList = () => { modsLoads++; };
        const populatePropertiesForm = p => {
          el('prop-level-name').value = p['level-name'];
          el('prop-difficulty').value = propSelectFromFile('difficulty', p.difficulty);
          el('prop-gamemode').value = propSelectFromFile('gamemode', p.gamemode);
          el('prop-server-port').value = p['server-port']; el('prop-max-players').value = '20'; el('prop-rcon-port').value = '25575';
        };
        let active = 'A';
        const files = { A: { 'level-name': 'mondoA', 'server-port': '25565', difficulty: '1', gamemode: '1', pack: 'A' },
                        B: { 'level-name': 'mondoB', 'server-port': '25570', difficulty: 'hard', gamemode: 'survival', pack: 'B' } };
        let readable = true;
        server = (u, o) => {
          if (u === '/api/instances/switch') { active = JSON.parse(o.body).instance_id; return reply({ message: 'ok' }); }
          if (u === '/api/instances') return reply({ active_instance: { id: active } });
          if (u === '/api/server/properties' && !o) return readable ? reply({ properties: { ...files[active] }, raw: 'x' }) : reply({}, 500);
          return reply({ status: 'ok' });
        };
    """

    def test_switching_server_reloads_the_open_properties(self):
        out = self.run_js(self.PROPS, self.PROPS_STATE, """
            ACTIVE = ['tab-properties'];
            await loadServerProperties();
            await switchInstance('B');
            await new Promise(r => setTimeout(r, 30));
            await saveServerProperties();
            const saved = posts.find(p => p[0] === '/api/server/properties')[1];
            console.log(JSON.stringify({ level: saved.properties['level-name'], pack: saved.properties.pack,
              id: saved.instance_id, modsLoads, path: currentFileManagerPath }));
        """)
        self.assertEqual(out, {"level": "mondoB", "pack": "B", "id": "B", "modsLoads": 1, "path": ""})

    def test_switch_with_unreadable_properties_blocks_saving(self):
        out = self.run_js(self.PROPS, self.PROPS_STATE, """
            ACTIVE = ['tab-properties'];
            await loadServerProperties();
            readable = false;
            await switchInstance('B');
            await new Promise(r => setTimeout(r, 30));
            await saveServerProperties();
            await saveRawProperties();
            console.log(JSON.stringify(posts.filter(p => p[0] === '/api/server/properties')));
        """)
        self.assertEqual(out, [])

    def test_numeric_difficulty_and_gamemode_are_kept(self):
        out = self.run_js(self.PROPS, self.PROPS_STATE, """
            await loadServerProperties();
            const shown = [el('prop-difficulty').value, el('prop-gamemode').value];
            await saveServerProperties();
            el('prop-gamemode').value = 'adventure';
            await saveServerProperties();
            console.log(JSON.stringify({ shown, saved: posts.map(p => [p[1].properties.difficulty, p[1].properties.gamemode]) }));
        """)
        self.assertEqual(out["shown"], ["easy", "creative"])
        self.assertEqual(out["saved"], [["1", "1"], ["1", "2"]])

    BACKUP = ["shortList", "backupWarnings", "renderRestoreEnd", "notifyBackupEnd"]
    BACKUP_STATE = "let backupWatching = false, lastNotifiedBackup = ''; const formatSizeHuman = x => x + ' MB';"

    def test_backup_end_is_notified_once_and_with_warnings(self):
        out = self.run_js(self.BACKUP, self.BACKUP_STATE, """
            const b = { operation: 'backup', percent: 100, completed_at: 'x', processed_mb: 5, cloud_error: 'disco pieno', skipped_files: ['a.dat'] };
            notifyBackupEnd(b, true);            // pagina appena aperta: nessun messaggio
            backupWatching = true;
            notifyBackupEnd(b, true);
            backupWatching = true;
            notifyBackupEnd(b, true);
            console.log(JSON.stringify(toasts));
        """)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("warning "))
        self.assertIn("disco pieno", out[0])
        self.assertIn("a.dat", out[0])

    def test_failed_restore_shows_the_error_from_the_pc(self):
        out = self.run_js(self.BACKUP, self.BACKUP_STATE, """
            backupWatching = true;
            const b = { operation: 'restore', percent: 60, completed_at: null, error: '3 file non leggibili' };
            renderRestoreEnd(b, false);
            notifyBackupEnd(b, false);
            console.log(JSON.stringify({ toasts, title: el('restore-status-title').textContent, d: el('restore-files-stat').textContent }));
        """)
        self.assertEqual(out["title"], "msg.ripristino_non_riuscito")
        self.assertEqual(out["d"], "3 file non leggibili")
        self.assertEqual(out["toasts"], ["error msg.errore_ripristino:3 file non leggibili"])

    def test_download_uses_ticket_with_fallback(self):
        out = self.run_js(["downloadBackup"], "const old = []; const startManagedDownload = u => old.push(u);", """
            server = () => reply({ ticket: 'abc' });
            await downloadBackup('cloud_x', 'x.zip', '/vecchio');
            server = () => reply({ detail: 'Not Found' }, 404);
            await downloadBackup('cloud_x', 'x.zip', '/vecchio');
            server = () => reply({ detail: 'no' }, 403);
            await downloadBackup('cloud_x', 'x.zip', '/vecchio');
            console.log(JSON.stringify({ posts: posts[0], clicked, old, errors: toasts.filter(x => x.startsWith('error')).length }));
        """)
        self.assertEqual(out, {"posts": ["/api/backup/download-ticket", {"id": "cloud_x"}],
                               "clicked": ["/api/backup/download-item?ticket=abc"], "old": ["/vecchio"], "errors": 1})

    def test_second_download_can_still_be_stopped(self):
        out = self.run_js(["startManagedDownload", "abortManagedDownload"], "let activeDownloadAbortController = null;", """
            server = (u, o) => new Promise((r, j) => o.signal.addEventListener('abort', () => {
              const e = new Error('x'); e.name = 'AbortError'; j(e); }));
            console.log = (l => (...a) => { if (!String(a[0]).startsWith('Download')) l(...a); })(console.log);
            startManagedDownload('1', '1.zip');
            startManagedDownload('2', '2.zip');
            await new Promise(r => setTimeout(r, 50));
            console.log(JSON.stringify(!!activeDownloadAbortController));
            process.exit(0);
        """)
        self.assertTrue(out)


class PanelSourceTest(unittest.TestCase):

    def test_chat_history_does_not_count_as_unread(self):
        js = _js()
        self.assertEqual(len(re.findall(r"renderChatMessage\([^)]*, true\)", js)), 1)
        self.assertNotIn("forEach(renderChatMessage)", js)   # forEach passa anche l'indice: varrebbe "nuovo"

    def test_settings_do_not_open_without_the_real_values(self):
        body = _function(_js(), "openSettingsModal")
        self.assertLess(body.index("if (!configRead)"), body.index("openModal('modal-settings')"))

    def test_closing_the_installer_keeps_following_it(self):
        self.assertNotIn("clearInterval", _function(_js(), "closeForgeInstallerModal"))


if __name__ == "__main__":
    unittest.main()
