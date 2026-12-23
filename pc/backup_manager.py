"""
Minecraft Server Backup Manager
Performs safe, atomic, verified .zip backups of the Minecraft server to the Desktop.
Ensures zero data corruption by enforcing server STOPPED status before archiving.
Automatically detects and removes previous backups as requested by the user,
and calculates real-time percentage progress (0% - 100%) streamed via WebSockets.
"""

import os
import shutil
import time
import zipfile
import threading
import ctypes
import stat
import sys
import json
import re
from datetime import datetime
from typing import Optional, Dict, Any, Callable, List

FILE_ATTRIBUTE_NORMAL = 0x80

def _make_writable(path: str):
    """Ensures destination file is writable and not blocked by Hidden/System/ReadOnly attributes."""
    if os.path.exists(path):
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            if os.name == "nt":
                attrs = ctypes.windll.kernel32.GetFileAttributesW(path)
                ctypes.windll.kernel32.SetFileAttributesW(path, FILE_ATTRIBUTE_NORMAL)
                return attrs
        except Exception:
            pass
    return None

DISK_FULL_MSG = ("Spazio insufficiente sul Desktop per il backup: libera spazio e riprova. L'ultimo backup "
                 "è rimasto com'era.")


def _is_disk_full(e: BaseException) -> bool:
    """Errore di disco pieno (Windows: 112, Linux: ENOSPC)."""
    import errno
    return isinstance(e, OSError) and (getattr(e, "winerror", None) in (39, 112) or e.errno == errno.ENOSPC)


RESTORE_SPACE_MSG = ("Spazio insufficiente sul disco del server per il ripristino: servono {0} GB, liberi {1} GB. "
                     "Libera spazio e riprova: il mondo non è stato toccato.")


RESTORE_CANCELLED_MSG = "Ripristino annullato: il mondo è tornato com'era prima del ripristino."
RESTORE_CANCELLED_PARTIAL_MSG = ("Ripristino annullato, ma alcuni file non sono tornati com'erano: le versioni di prima "
                                 "sono nella cartella _prima_del_ripristino accanto a quella del server.")


# {0} = quanti file, {1} = i primi nomi, {2} = cartella con le versioni di prima
RESTORE_FAILED_MSG = ("Ripristino non riuscito: {0} file non ripristinati ({1}). Il mondo è tornato com'era prima del "
                      "ripristino. Chiudi i programmi che usano quei file o prova con un altro backup.")
RESTORE_FAILED_PARTIAL_MSG = ("Ripristino non riuscito: {0} file non ripristinati ({1}). Il mondo è in parte del backup e in "
                              "parte di prima: le versioni di prima sono nella cartella {2} accanto a quella del server. "
                              "Ripeti il ripristino prima di avviare il server.")
RESTORE_NO_SAFETY_MSG = ("Ripristino non avviato: non si riesce a creare la cartella {0}, che serve a conservare il mondo di "
                         "adesso. Il mondo non è stato toccato.")
LINK_UNREACHABLE_MSG = "cartella collegata non raggiungibile"


class RestoreSpaceError(Exception):
    """Ripristino non possibile (disco del server troppo pieno, cartella di sicurezza non creabile), controllato prima di
    toccare il mondo."""


class RestoreFilesError(Exception):
    """Uno o più file del backup non letti o non scritti: il mondo va rimesso com'era."""
    def __init__(self, names: List[str], disk_full: bool = False):
        super().__init__(", ".join(names))
        self.names = names
        self.disk_full = disk_full

    def format(self, msg: str, folder: str = "") -> str:
        return msg.format(len(self.names), ", ".join(self.names[:3]) + ("…" if len(self.names) > 3 else ""), folder)


def _tree_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _remove_tree(path: str):
    """Cancella una cartella anche con file in sola lettura (Windows)."""
    def _retry(fn, p, *_):
        _make_writable(p)
        fn(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_retry)
    else:
        shutil.rmtree(path, onerror=_retry)


def _retry_locked(fn, tries: int = 4, delay: float = 0.25):
    """Ripete l'operazione se il file è bloccato per un attimo (antivirus, indicizzazione di Windows)."""
    for attempt in range(tries):
        try:
            return fn()
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(delay)


def _printable(name: str) -> str:
    """Nome di file senza i caratteri che non si possono scrivere in UTF-8 (Windows e Linux li ammettono nei nomi)."""
    return name.encode("utf-8", "replace").decode("utf-8")


def _is_dir_link(path: str) -> bool:
    """Cartella che porta altrove: collegamento simbolico o giunzione di Windows (mklink /J)."""
    return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda _p: False)(path))


def _is_inside(path: str, folder: str) -> bool:
    try:
        return os.path.commonpath([folder, path]) == folder
    except ValueError:   # dischi diversi
        return False


def _walk_server(top: str, keep_dir: Callable[[str], bool], on_error: Optional[Callable[[OSError], None]] = None):
    """Come os.walk, ma entra anche nelle cartelle collegate (mondo su un altro disco): su Linux os.walk le saltava e il
    backup restava senza mondo, senza dirlo. Un collegamento a una cartella che contiene quella in cui si trova non si
    segue: il giro non finirebbe mai. keep_dir(percorso relativo) = False per non entrare in una cartella."""
    chains = {top: (os.path.normcase(os.path.realpath(top)),)}
    for root, dirs, files in os.walk(top, followlinks=True, onerror=on_error):
        chain = chains.pop(root)
        keep = []
        for d in dirs:
            p = os.path.join(root, d)
            if not keep_dir(os.path.relpath(p, top)):
                continue
            if _is_dir_link(p):
                real = os.path.normcase(os.path.realpath(p))
                if any(_is_inside(c, real) for c in chain):
                    continue
                chains[p] = chain + (real,)
            else:
                chains[p] = chain[:-1] + (os.path.join(chain[-1], os.path.normcase(d)),)
            keep.append(d)
        dirs[:] = keep
        yield root, dirs, files


def _remove_empty_dirs(path: str):
    """Toglie le cartelle vuote dentro path e path stessa; quelle con dei file e i collegamenti restano."""
    if _is_dir_link(path) or not os.path.isdir(path):
        return
    try:
        for name in os.listdir(path):
            _remove_empty_dirs(os.path.join(path, name))
        os.rmdir(path)
    except OSError:
        pass


BACKUP_INFO_NAME = "__backup_info.json"
BACKUP_IGNORED_DIRS = {"backups", ".git", "crash-reports", ".cache"}
BACKUP_IGNORED_FILES = {"desktop.ini", "thumbs.db", ".ds_store", "session.lock", "backup_server_mc.zip"}
# Nome dell'unico backup delle versioni fino alla 4.20.2, uguale per tutti i server
LEGACY_BACKUP_FILENAME = "Backup_Server_Mc.zip"
# Backup precedenti tenuti oltre all'ultimo (Backup_<Server>_<data>.zip): se il mondo si rovina e poi parte un
# backup, prima si perdeva l'unica copia buona
KEEP_OLD_BACKUPS = 2
# Cartella accanto a quella del server dove il ripristino sposta i file che sostituisce o toglie
RESTORE_SAFETY_SUFFIX = "_prima_del_ripristino"
# Segno lasciato nella cartella di sicurezza finché il ripristino lavora: se resta (programma chiuso o PC spento a
# metà), il mondo è in parte del backup e in parte di prima
RESTORE_MARKER_NAME = ".ripristino_in_corso"
RESTORE_INTERRUPTED_MSG = ("Ripristino interrotto: il mondo è in parte del backup e in parte di prima. "
                           "Ripeti il ripristino per completarlo prima di avviare il server.")
RESTORE_INTERRUPTED_BACKUP_MSG = ("Ripristino interrotto: il mondo è in parte del backup e in parte di prima. Ripeti il "
                                  "ripristino prima di fare un backup, che altrimenti salverebbe il mondo a metà.")


def _norm_dir(path: Optional[str]) -> str:
    return os.path.normcase(os.path.abspath(path)) if path else ""


def _slug(name: str) -> str:
    """Nome del server utilizzabile in un nome di file (lettere, numeri, - e _)."""
    out = "".join(c if (c.isalnum() or c in "-_") else "_" for c in (name or "").strip())
    out = "_".join(p for p in out.split("_") if p)[:40].strip("_-")
    return out or "Server"


def read_backup_info(path: str) -> Dict[str, Any]:
    """Metadati scritti dentro lo ZIP dal backup ({} se mancano: archivi vecchi o non creati da Voxarium)."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if BACKUP_INFO_NAME in zf.namelist():
                meta = json.loads(zf.read(BACKUP_INFO_NAME).decode("utf-8"))
                return meta if isinstance(meta, dict) else {}
    except Exception:
        pass
    return {}


def _is_excluded_from_backup(rel_path: str, exclude_lod_cache: bool) -> bool:
    """True se il file (percorso relativo alla cartella del server) non viene mai messo nel backup.
    Deve rispecchiare esattamente le regole di _run_backup_worker."""
    parts = [p.lower() for p in rel_path.replace("\\", "/").split("/") if p and p != "."]
    if not parts:
        return True
    dirs, name = parts[:-1], parts[-1]
    if any(d in BACKUP_IGNORED_DIRS for d in dirs):
        return True
    if name in BACKUP_IGNORED_FILES or name.endswith(".lck") or name.endswith(".tmp"):
        return True
    if exclude_lod_cache and (any("distanthorizons" in d for d in dirs) or "distanthorizons" in name):
        return True
    return False

class BackupManager:
    def __init__(self, server_dir: str, desktop_dir: Optional[str] = None):
        self.server_dir = os.path.abspath(server_dir) if server_dir else ""
        if not desktop_dir:
            # Fallback to current user's Desktop
            user_profile = os.environ.get("USERPROFILE", os.path.expanduser("~"))
            desktop_dir = os.path.join(user_profile, "Desktop")
            if not os.path.exists(desktop_dir):
                desktop_dir = user_profile
        self.desktop_dir = os.path.abspath(desktop_dir)
        # Chi usa il backup manager può dire come si chiama il server di una cartella e quanti server ci sono:
        # server_info_cb(server_dir) -> {"id": ..., "name": ..., "servers": n}
        self.server_info_cb: Optional[Callable[[str], Dict[str, Any]]] = None
        self._info_cache: Dict[str, Any] = {}
        # Destinazione del backup in corso: resta quella anche se nel frattempo si cambia server attivo
        self._job_target: Optional[str] = None

        self.is_running: bool = False
        self.cancel_requested: bool = False
        self.lock = threading.RLock()
        self._active_zf: Optional[zipfile.ZipFile] = None
        self._worker_thread: Optional[threading.Thread] = None
        self.exclude_lod_cache: bool = False  # Default: False -> Backup 100% of world and Distant Horizons data
        
        self.cloud_sync_dir: Optional[str] = None
        
        self.progress: Dict[str, Any] = {
            "active": False,
            "percent": 0,
            "processed_mb": 0.0,
            "total_mb": 0.0,
            "current_file": "",
            "files_processed": 0,
            "files_total": 0,
            "status": "In attesa",
            "error": None,
            "target_path": self.target_path,
            "target_filename": self.target_filename,
            "completed_at": None,
            "elapsed_seconds": 0,
            "cloud_synced": False,
            "cloud_error": None
        }
        
        self.progress_subscribers: List[Callable[[Dict[str, Any]], None]] = []

    # ---- Un backup per ogni server ----
    def server_identity(self) -> Dict[str, Any]:
        """Il server di cui si fa il backup ora: id dell'istanza, nome, cartella e quanti server ci sono."""
        info: Dict[str, Any] = {}
        if self.server_info_cb and self.server_dir:
            try:
                info = self.server_info_cb(self.server_dir) or {}
            except Exception:
                info = {}
        name = info.get("name") or (os.path.basename(os.path.normpath(self.server_dir)) if self.server_dir else "")
        return {"server_id": info.get("id") or "", "server_name": name or "Server",
                "server_dir": self.server_dir, "servers": info.get("servers")}

    def _cached_info(self, path: str) -> Dict[str, Any]:
        """read_backup_info con una cache (gli ZIP grandi hanno migliaia di file da elencare)."""
        try:
            st = os.stat(path)
        except OSError:
            return {}
        key = (os.path.normcase(path), st.st_mtime, st.st_size)
        hit = self._info_cache.get(key[0])
        if hit and hit[0] == key:
            return hit[1]
        meta = read_backup_info(path)
        self._info_cache[key[0]] = (key, meta)
        return meta

    def belongs_to_current(self, meta: Dict[str, Any]) -> Optional[bool]:
        """True se il backup è del server attivo, False se è di un altro, None se non si sa (backup vecchio)."""
        return self._belongs(meta, self.server_identity())

    @staticmethod
    def _belongs(meta: Dict[str, Any], ident: Dict[str, Any]) -> Optional[bool]:
        known = False
        if meta.get("server_id") and ident["server_id"]:
            known = True
            if meta["server_id"] == ident["server_id"]:
                return True
        if meta.get("server_dir") and ident["server_dir"]:
            # Stessa cartella = stessi file, anche se il server è stato tolto e aggiunto di nuovo (id nuovo)
            known = True
            if _norm_dir(meta["server_dir"]) == _norm_dir(ident["server_dir"]):
                return True
        return False if known else None

    @property
    def target_filename(self) -> str:
        """Backup_<NomeServer>.zip; se esiste già un file con quel nome di un altro server (due server con lo
        stesso nome) si aggiunge un codice ricavato dal server, così non si sovrascrivono mai a vicenda."""
        if self._job_target:
            return os.path.basename(self._job_target)
        ident = self.server_identity()
        name = f"Backup_{_slug(ident['server_name'])}.zip"
        path = os.path.join(self.desktop_dir, name)
        if name.lower() == LEGACY_BACKUP_FILENAME.lower() or self._name_taken(path, ident):
            name = self._name_with_code(name, ident)
        return name

    def _name_taken(self, path: str, ident: Dict[str, Any]) -> bool:
        """True se quel nome sul Desktop è di un altro server. Contano anche le copie con la data: se dell'altro server
        restavano solo quelle, il nome sembrava libero e la rotazione le cancellava."""
        if os.path.isfile(path):
            return self._belongs(self._cached_info(path), ident) is not True
        owners = [self._belongs(self._cached_info(p), ident) for p in self.old_copies(path)]
        return False in owners and True not in owners

    @staticmethod
    def _name_with_code(name: str, ident: Dict[str, Any]) -> str:
        import hashlib
        code = hashlib.sha1((ident["server_id"] or _norm_dir(ident["server_dir"])).encode("utf-8")).hexdigest()[:6]
        return f"{name[:-4]}_{code}.zip"

    def _job_or_current_identity(self) -> Dict[str, Any]:
        return self._job_identity if self._job_target else self.server_identity()

    def _cloud_target(self) -> str:
        """Copia su Google Drive: stesso nome del Desktop, con il codice del server se là quel nome è di un altro server
        (es. il suo backup sul Desktop non c'è più): prima la sua copia veniva sovrascritta."""
        name = os.path.basename(self.target_path)
        path = os.path.join(self.cloud_sync_dir, name)
        ident = self._job_or_current_identity()
        if os.path.isfile(path) and self._belongs(self._cached_info(path), ident) is False:
            path = os.path.join(self.cloud_sync_dir, self._name_with_code(name, ident))
        return path

    @property
    def target_path(self) -> str:
        return self._job_target or os.path.join(self.desktop_dir, self.target_filename)

    @staticmethod
    def old_copies(target: str) -> List[str]:
        """Copie precedenti di un backup (Backup_<Server>_AAAA-MM-GG_HHMMSS.zip accanto a lui), dalla più recente."""
        folder, name = os.path.split(target)
        pattern = re.compile(re.escape(name[:-4]) + r"_\d{4}-\d{2}-\d{2}_\d{6}\.zip$", re.IGNORECASE)
        try:
            found = [f for f in os.listdir(folder) if pattern.match(f)]
        except OSError:
            return []
        return [os.path.join(folder, f) for f in sorted(found, reverse=True)]

    def _own_old_copies(self, target: str) -> List[str]:
        """Copie precedenti di questo server: solo queste si possono togliere (un altro server può avere lo stesso nome)."""
        ident = self._job_or_current_identity()
        return [p for p in self.old_copies(target) if self._belongs(self._cached_info(p), ident) is True]

    def _put_in_place(self, tmp: str, target: str) -> str:
        """Mette al suo posto il backup appena finito e restituisce dov'è. Quello di prima prende la sua data nel nome;
        delle copie vecchie si tengono le KEEP_OLD_BACKUPS più recenti."""
        for attempt in range(6):
            try:
                if os.path.isfile(target):
                    stamp = datetime.fromtimestamp(os.path.getmtime(target)).strftime("%Y-%m-%d_%H%M%S")
                    os.replace(target, f"{target[:-4]}_{stamp}.zip")
                os.replace(tmp, target)
                break
            except OSError as e:
                print(f"[Backup] {os.path.basename(target)} non sostituito: {e}")
                if attempt < 5:
                    time.sleep(0.5)
        else:
            # Backup di prima aperto da un altro programma (es. il telefono lo sta scaricando): quello nuovo, già
            # completo, si salva con la sua data. Prima si buttava via
            when = time.time()
            while True:
                dated = f"{target[:-4]}_{datetime.fromtimestamp(when).strftime('%Y-%m-%d_%H%M%S')}.zip"
                if not os.path.lexists(dated):
                    break
                when += 1
            os.replace(tmp, dated)
            return dated
        for old in self._own_old_copies(target)[KEEP_OLD_BACKUPS:]:
            try:
                os.remove(old)
            except OSError:
                pass
        return target

    def _make_room(self, needed_bytes: int):
        """Spazio sul Desktop per il backup nuovo: si tolgono le copie vecchie, dalla più vecchia. L'ultimo backup
        resta finché quello nuovo non è completo: prima, con poco spazio, si cancellava subito e se il backup nuovo
        non riusciva (annullato, disco pieno, PC spento) non restava nessun backup.
        Se lo spazio non basterebbe nemmeno senza le copie vecchie, non se ne toglie nessuna."""
        def free():
            try:
                return shutil.disk_usage(self.desktop_dir).free
            except OSError:
                return None
        copies = self._own_old_copies(self.target_path)
        f = free()
        if f is None or f + sum(self._size(p) for p in copies) < needed_bytes:
            return
        for old in reversed(copies):
            f = free()
            if f is None or f >= needed_bytes:
                return
            try:
                os.remove(old)
            except OSError:
                pass

    @staticmethod
    def _size(path: str) -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    def subscribe_progress(self, callback: Callable[[Dict[str, Any]], None]):
        with self.lock:
            if callback not in self.progress_subscribers:
                self.progress_subscribers.append(callback)

    def _notify_subscribers(self):
        snapshot = self.get_status()
        for cb in list(self.progress_subscribers):
            try:
                cb(snapshot)
            except Exception:
                pass

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            st = dict(self.progress)
            if not self.is_running:
                # Finita l'operazione, il file è quello del server attivo (dopo un ripristino o un cambio di server
                # restava il nome dell'archivio usato l'ultima volta, magari di un altro server)
                st["target_path"] = self.target_path
                st["target_filename"] = self.target_filename
            st["existing_backup_exists"] = os.path.exists(self.target_path)
            if st["existing_backup_exists"] and not self.is_running:
                try:
                    st["existing_backup_size_mb"] = round(os.path.getsize(self.target_path) / (1024 * 1024), 1)
                    st["existing_backup_date"] = datetime.fromtimestamp(os.path.getmtime(self.target_path)).strftime("%d/%m/%Y %H:%M:%S")
                except Exception:
                    st["existing_backup_size_mb"] = 0
            st["cloud_sync_dir"] = self.cloud_sync_dir
            return st

    def set_cloud_sync_dir(self, dir_path: Optional[str]):
        with self.lock:
            self.cloud_sync_dir = dir_path

    def start_backup(self, is_server_stopped: bool, exclude_lod_cache: bool = False, copy_to_cloud: bool = False) -> Dict[str, Any]:
        """
        Starts the backup process in a background thread if the server is stopped.
        exclude_lod_cache defaults to False to ensure ALL world data (including Distant Horizons) is backed up.
        copy_to_cloud specifies whether to also mirror the completed backup into the configured Google Drive cloud folder.
        """
        with self.lock:
            if self.is_running:
                return {
                    "status": "error",
                    "message": "Un processo di backup è già in corso. Attendi il completamento o clicca Annulla."
                }

            # Il backup del mondo a metà diventerebbe l'ultimo: ripetendo il ripristino si rimetterebbe quello, e i
            # backup buoni più vecchi verrebbero tolti dai backup successivi
            if self.restore_interrupted():
                return {"status": "error", "message": RESTORE_INTERRUPTED_BACKUP_MSG}

            if not is_server_stopped:
                return {
                    "status": "error",
                    "message": "Il server Minecraft deve essere COMPLETAMENTE SPENTO per effettuare il backup, in modo tale da non rischiare di corrompere i file di gioco."
                }

            if not self.server_dir or not os.path.exists(self.server_dir):
                return {
                    "status": "error",
                    "message": f"Cartella del server Minecraft non configurata o non trovata: {self.server_dir}"
                }

            self._job_target = None
            self._job_identity = self.server_identity()
            self._job_target = os.path.join(self.desktop_dir, self.target_filename)
            self._job_server_dir = self.server_dir
            self.is_running = True
            self.cancel_requested = False
            self.exclude_lod_cache = bool(exclude_lod_cache)
            self.copy_to_cloud = bool(copy_to_cloud)
            self._active_zf = None
            self.progress = {
                "operation": "backup",
                "server_name": self._job_identity["server_name"],
                "active": True,
                "percent": 0,
                "processed_mb": 0.0,
                "total_mb": 0.0,
                "current_file": "Scansione rapida file del server...",
                "files_processed": 0,
                "files_total": 0,
                "speed_mb_s": 0.0,
                "eta_seconds": 0,
                "eta_formatted": "Calcolo in corso...",
                "status": "Inizializzazione scansione...",
                "error": None,
                "target_path": self.target_path,
                "target_filename": self.target_filename,
                "completed_at": None,
                "elapsed_seconds": 0,
                "exclude_lod_cache": self.exclude_lod_cache,
                "copy_to_cloud": self.copy_to_cloud,
                "cloud_synced": False,
                "cloud_error": None
            }
            self._notify_subscribers()

            self._worker_thread = threading.Thread(target=self._run_backup_worker, daemon=True)
            self._worker_thread.start()

            return {
                "status": "success",
                "message": "Backup avviato in background. Monitoraggio percentuale attivo.",
                "target": self.target_path
            }

    def cancel_backup(self, force: bool = False) -> Dict[str, Any]:
        with self.lock:
            if not self.is_running and not self.progress.get("active"):
                return {"status": "error", "message": "Nessun backup attualmente in corso."}
            self.cancel_requested = True
            self.progress["status"] = "Interruzione del backup richiesta dall'utente..."
            self._notify_subscribers()

        if force:
            try:
                if self._active_zf:
                    self._active_zf.close()
            except Exception:
                pass
            t = self._worker_thread
            if t and t.is_alive():
                t.join(timeout=15)
            with self.lock:
                # Un ripristino resta in corso finché il mondo non è tornato com'era, anche oltre i 15 secondi
                if self.progress.get("operation") != "restore" and self._worker_thread is t and t is not None and t.is_alive():
                    # fallback nel caso in cui il thread non risponda
                    self.is_running = False
                    self.progress["active"] = False
                    self.progress["percent"] = 0
                    self.progress["status"] = "Creazione backup annullata e bloccata con successo."
                    self.progress["error"] = "Operazione annullata dall'utente."
                    self._notify_subscribers()

        return {"status": "success", "message": "Richiesta di blocco / annullamento inviata."}

    def _run_backup_worker(self):
        my_target = self._job_target
        try:
            self._run_backup_job(self._job_server_dir)
        finally:
            with self.lock:
                # Solo la propria destinazione: un nuovo backup può essere già partito (is_running torna False
                # prima di qui, e dopo un annullamento forzato anche con questo thread ancora vivo)
                if self._job_target == my_target:
                    self._job_target = None

    def _run_backup_job(self, server_dir: str):
        start_time = time.time()
        # Con la copia su Google Drive la barra è divisa: compressione 0-50%, copia 50-100%
        pct_scale = 0.5 if self._will_copy_to_cloud() else 1.0
        temp_zip_path = self.target_path + ".tmp"
        self._active_zf = None
        
        try:
            # 1. Step: Rimozione residui temporanei (.tmp) di sessioni precedenti
            if os.path.exists(temp_zip_path):
                try:
                    os.remove(temp_zip_path)
                except Exception:
                    pass

            # 2. Step: File collection and size calculation
            with self.lock:
                self.progress["status"] = "Scansione e calcolo dimensione dei file..."
            self._notify_subscribers()

            files_to_pack = []
            total_bytes = 0
            skipped_files = []

            def _unreadable(e: OSError):
                # Cartella che non si legge: prima restava fuori dal backup senza dirlo
                rel = os.path.relpath(e.filename or server_dir, server_dir)
                if rel == ".":
                    raise e
                skipped_files.append(rel.replace('\\', '/'))

            for root, _dirs, files in _walk_server(
                    server_dir, lambda rel: not _is_excluded_from_backup(os.path.join(rel, "_"), self.exclude_lod_cache),
                    _unreadable):
                if self.cancel_requested:
                    raise InterruptedError("Operazione annullata dall'utente.")

                for f in files:
                    if self.cancel_requested:
                        raise InterruptedError("Operazione annullata dall'utente.")
                    full_p = os.path.join(root, f)
                    rel_p = os.path.relpath(full_p, server_dir)
                    if f == self.target_filename or _is_excluded_from_backup(rel_p, self.exclude_lod_cache):
                        continue
                    if _printable(rel_p) != rel_p:
                        # Nome con caratteri non validi: lo ZIP non lo accetta, e uno solo faceva fallire tutto il backup
                        skipped_files.append(rel_p.replace('\\', '/'))
                        continue
                    try:
                        sz = os.path.getsize(full_p)
                        files_to_pack.append((full_p, rel_p, sz))
                        total_bytes += sz
                    except OSError:
                        # Anche un collegamento a un disco non raggiungibile
                        if os.path.lexists(full_p):
                            skipped_files.append(rel_p.replace('\\', '/'))

            total_mb = round(total_bytes / (1024 * 1024), 1)
            total_files = len(files_to_pack)

            with self.lock:
                self.progress["total_mb"] = total_mb
                self.progress["files_total"] = total_files
                self.progress["status"] = f"Creazione archivio ZIP ({total_mb} MB in {total_files} file)..."
            self._notify_subscribers()

            # Se lo spazio su disco non basta per tenere anche i backup vecchi, si tolgono prima le copie più vecchie
            self._make_room(int(total_bytes * 1.05))

            # 3. Step: Stream archive into ZIP using chunked streaming for ultra-responsiveness
            processed_bytes = 0
            processed_files = 0
            last_notify_time = time.time()
            CHUNK_SIZE = 2 * 1024 * 1024  # 2 MB chunk for sub-second cancel responsiveness

            with zipfile.ZipFile(temp_zip_path, 'w', allowZip64=True) as zf:
                self._active_zf = zf

                for full_p, rel_p, sz in files_to_pack:
                    if self.cancel_requested:
                        raise InterruptedError("Operazione annullata dall'utente.")

                    # Determine optimal compression method per file
                    ext = os.path.splitext(rel_p)[1].lower()
                    if ext in ('.mca', '.sqlite', '.sqlite-shm', '.sqlite-wal', '.jar', '.png', '.jpg', '.ogg', '.gz', '.nbt', '.dat', '.zip'):
                        compress_type = zipfile.ZIP_STORED
                    else:
                        compress_type = zipfile.ZIP_DEFLATED

                    try:
                        mtime = time.localtime(os.path.getmtime(full_p))[:6]
                    except Exception:
                        mtime = time.localtime()[:6]
                    # Lo ZIP accetta solo date dal 1980 al 2107: prima un solo file più vecchio (es. estratto da un
                    # archivio con data 0, cioè 1970) faceva fallire tutto il backup
                    if mtime[0] < 1980:
                        mtime = (1980, 1, 1, 0, 0, 0)
                    elif mtime[0] > 2107:
                        mtime = (2107, 12, 31, 23, 59, 58)

                    zinfo = zipfile.ZipInfo(filename=rel_p.replace('\\', '/'), date_time=mtime)
                    zinfo.compress_type = compress_type
                    zinfo.external_attr = 0o644 << 16

                    file_basename = os.path.basename(rel_p)
                    with self.lock:
                        self.progress["current_file"] = file_basename

                    try:
                        with open(full_p, 'rb') as src:
                            with zf.open(zinfo, 'w', force_zip64=True) as dest:
                                while True:
                                    if self.cancel_requested:
                                        raise InterruptedError("Operazione annullata dall'utente.")

                                    chunk = src.read(CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    dest.write(chunk)
                                    processed_bytes += len(chunk)

                                    now = time.time()
                                    if now - last_notify_time >= 0.15:
                                        last_notify_time = now
                                        elapsed_sec = max(0.1, now - start_time)
                                        proc_mb = round(processed_bytes / (1024 * 1024), 1)
                                        speed_mb = round(proc_mb / elapsed_sec, 1)

                                        if total_bytes > 0:
                                            pct = min(99, int((processed_bytes / total_bytes) * 100 * pct_scale))
                                        else:
                                            pct = 99

                                        rem_bytes = max(0, total_bytes - processed_bytes)
                                        if speed_mb > 0 and rem_bytes > 0:
                                            eta_sec = int((rem_bytes / (1024 * 1024)) / speed_mb)
                                            if eta_sec < 60:
                                                eta_fmt = f"{eta_sec}s rimanenti"
                                            elif eta_sec < 3600:
                                                eta_fmt = f"{eta_sec // 60}m {eta_sec % 60}s rimanenti"
                                            else:
                                                h = eta_sec // 3600
                                                m = (eta_sec % 3600) // 60
                                                eta_fmt = f"{h}h {m}m rimanenti"
                                        elif pct >= 99:
                                            eta_sec = 0
                                            eta_fmt = "Quasi finito (finalizzazione)..."
                                        else:
                                            eta_sec = 0
                                            eta_fmt = "Calcolo in corso..."

                                        with self.lock:
                                            self.progress["percent"] = pct
                                            self.progress["processed_mb"] = proc_mb
                                            self.progress["files_processed"] = processed_files
                                            self.progress["speed_mb_s"] = speed_mb
                                            self.progress["eta_seconds"] = eta_sec
                                            self.progress["eta_formatted"] = eta_fmt
                                            self.progress["status"] = f"Compressione in corso: {pct}% ({proc_mb}/{total_mb} MB - {speed_mb} MB/s)"
                                            self.progress["elapsed_seconds"] = int(elapsed_sec)
                                        self._notify_subscribers()

                    except InterruptedError:
                        raise
                    except Exception as fe:
                        if _is_disk_full(fe):
                            raise   # disco pieno: il backup non è completo, non un file da saltare
                        # Non-critical skipped file (e.g. transient log or locked cache file)
                        processed_bytes += sz
                        skipped_files.append(rel_p.replace('\\', '/'))
                        # File che ha smesso di leggersi a metà: la parte già scritta non resta nello ZIP come se
                        # fosse il file intero (prima il ripristino la metteva al posto del file buono)
                        if zf.NameToInfo.get(zinfo.filename) is zinfo:
                            del zf.NameToInfo[zinfo.filename]
                            zf.filelist.remove(zinfo)

                    processed_files += 1

                # Metadati del backup: servono al ripristino per sapere cosa era stato escluso
                if not self.cancel_requested:
                    zf.writestr(BACKUP_INFO_NAME, json.dumps({
                        "format": 2,
                        "created_at": datetime.now().isoformat(timespec="seconds"),
                        # Di quale server è: il ripristino avvisa se lo si vuole estrarre in un altro
                        "server_id": self._job_identity.get("server_id", ""),
                        "server_name": self._job_identity.get("server_name", ""),
                        "server_dir": server_dir,
                        "exclude_lod_cache": bool(self.exclude_lod_cache),
                        "ignored_dirs": sorted(BACKUP_IGNORED_DIRS),
                        "skipped": sorted(skipped_files),
                    }))

            self._active_zf = None

            if self.cancel_requested:
                raise InterruptedError("Operazione annullata dall'utente.")

            # 4. Step: Atomic rename from .tmp to final Backup_<NomeServer>.zip (il precedente resta con la sua data)
            final_path = self._put_in_place(temp_zip_path, self.target_path)

            elapsed = int(time.time() - start_time)
            final_size_mb = round(os.path.getsize(final_path) / (1024 * 1024), 1)

            # 5. Step: Optional Cloud Sync (Google Drive / OneDrive) - ONLY if opt-in checkbox was checked
            cloud_synced = False
            cloud_err = None
            if self._will_copy_to_cloud():
                try:
                    self._copy_to_cloud(final_path, self._cloud_target())
                    cloud_synced = True
                except Exception as ce:
                    cloud_err = str(ce)

            with self.lock:
                self.progress["percent"] = 100
                self.progress["active"] = False
                avg_speed = round(final_size_mb / max(0.1, elapsed), 1)
                self.progress["speed_mb_s"] = avg_speed
                self.progress["eta_seconds"] = 0
                self.progress["eta_formatted"] = "Completato"
                if cloud_synced:
                    status_msg = f"Backup completato in {elapsed}s: {final_size_mb} MB, copiato anche su Google Drive."
                elif cloud_err:
                    status_msg = f"Backup completato in {elapsed}s: {final_size_mb} MB, ma la copia su Google Drive non è riuscita: {cloud_err}"
                else:
                    status_msg = f"Backup completato in {elapsed}s: {final_size_mb} MB."
                if final_path != self.target_path:
                    status_msg += (f" Il backup precedente è aperto in un altro programma: quello nuovo si chiama "
                                   f"{os.path.basename(final_path)}.")
                self.progress["status"] = status_msg
                self.progress["phase"] = "done"
                self.progress["cloud_synced"] = cloud_synced
                self.progress["cloud_error"] = cloud_err
                # File non letti (bloccati o illeggibili) e quindi non salvati: prima non lo diceva nessuno
                self.progress["skipped_files"] = sorted(_printable(f) for f in skipped_files)
                self.progress["completed_at"] = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
                self.progress["processed_mb"] = final_size_mb
                self.progress["elapsed_seconds"] = elapsed
                self.is_running = False
            self._notify_subscribers()

        except InterruptedError:
            self._active_zf = None
            if os.path.exists(temp_zip_path):
                try:
                    os.remove(temp_zip_path)
                except Exception:
                    pass
            with self.lock:
                self.is_running = False
                self.cancel_requested = False
                self.progress["active"] = False
                self.progress["percent"] = 0
                self.progress["speed_mb_s"] = 0
                self.progress["eta_seconds"] = 0
                self.progress["eta_formatted"] = "Annullato"
                self.progress["status"] = "Creazione backup annullata e bloccata con successo."
                self.progress["error"] = "Operazione annullata dall'utente."
            self._notify_subscribers()

        except Exception as e:
            self._active_zf = None
            if os.path.exists(temp_zip_path):
                try:
                    os.remove(temp_zip_path)
                except Exception:
                    pass
            with self.lock:
                self.is_running = False
                self.cancel_requested = False
                self.progress["active"] = False
                if _is_disk_full(e):
                    self.progress["status"] = DISK_FULL_MSG
                    self.progress["error"] = DISK_FULL_MSG
                else:
                    self.progress["status"] = f"Errore durante il backup: {e}"
                    self.progress["error"] = str(e)
            self._notify_subscribers()

    @staticmethod
    def _free_bytes(path: Optional[str]) -> Optional[int]:
        """Spazio libero del disco della cartella (per Google Drive per desktop è lo spazio libero dell'account)."""
        try:
            return shutil.disk_usage(path).free if path and os.path.isdir(path) else None
        except Exception:
            return None

    def estimate_backup(self) -> Dict[str, Any]:
        """Quanto peserà il backup: i file che il backup salverebbe (tutta la cartella del server, con le stesse
        regole di _run_backup_worker), più lo spazio libero sul Desktop e nella cartella di Google Drive."""
        if not self.server_dir or not os.path.isdir(self.server_dir):
            return {"status": "error", "message": "Nessun server collegato."}
        total_bytes = 0
        files = 0
        for root, _dirs, names in _walk_server(
                self.server_dir, lambda rel: not _is_excluded_from_backup(os.path.join(rel, "_"), False)):
            for f in names:
                rel_p = os.path.relpath(os.path.join(root, f), self.server_dir)
                if f == self.target_filename or _is_excluded_from_backup(rel_p, False):
                    continue
                try:
                    total_bytes += os.path.getsize(os.path.join(root, f))
                    files += 1
                except OSError:
                    pass
        cloud_dir = self.cloud_sync_dir
        cloud_ok = bool(cloud_dir) and os.path.isdir(cloud_dir)
        # Solo le copie precedenti si possono togliere se manca spazio: l'ultimo backup resta finché il nuovo non è
        # completo, quindi il suo spazio non conta come libero (prima la stima diceva "ci sta" contando anche quello)
        old_desktop = sum(self._size(p) for p in self._own_old_copies(self.target_path))
        old_cloud = 0
        if cloud_ok:
            old = self._cloud_target()
            old_cloud = os.path.getsize(old) if os.path.isfile(old) else 0
        desk_free = self._free_bytes(self.desktop_dir)
        cloud_free = self._free_bytes(cloud_dir) if cloud_ok else None
        return {
            "status": "success",
            "total_bytes": total_bytes,
            "total_gb": round(total_bytes / (1024 ** 3), 2),
            "files": files,
            "desktop_free_gb": round((desk_free + old_desktop) / (1024 ** 3), 1) if desk_free is not None else None,
            "desktop_fits": desk_free is None or desk_free + old_desktop > total_bytes,
            "cloud_configured": bool(cloud_dir),
            "cloud_available": cloud_ok,
            "cloud_free_gb": round((cloud_free + old_cloud) / (1024 ** 3), 1) if cloud_free is not None else None,
            "cloud_fits": cloud_free is None or cloud_free + old_cloud > total_bytes,
            "cloud_check": self.cloud_backup_check(),
        }

    def _will_copy_to_cloud(self) -> bool:
        return bool(getattr(self, "copy_to_cloud", False) and self.cloud_sync_dir and os.path.isdir(self.cloud_sync_dir))

    def _copy_to_cloud(self, source: str, dest: str):
        """Copia lo ZIP nella cartella di Google Drive a blocchi, con avanzamento (barra 50-100%) e annullabile.
        Scrive prima un file .tmp: la copia vecchia su Drive resta finché quella nuova non è completa."""
        size = os.path.getsize(source)
        total_mb = round(size / (1024 * 1024), 1)
        tmp = dest + ".tmp"
        start = last = time.time()
        done = 0
        with self.lock:
            self.progress["phase"] = "cloud"
            self.progress["current_file"] = os.path.basename(source)
        try:
            with open(source, "rb") as src, open(tmp, "wb") as out:
                while True:
                    if self.cancel_requested:
                        raise InterruptedError("copia annullata dall'utente")
                    chunk = src.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last >= 0.5 or done == size:
                        last = now
                        pct = int(done * 100 / size) if size else 100
                        speed = round(done / (1024 * 1024) / max(0.1, now - start), 1)
                        eta = int((size - done) / (1024 * 1024) / speed) if speed > 0 else 0
                        with self.lock:
                            self.progress["percent"] = min(99, 50 + pct // 2)
                            self.progress["processed_mb"] = round(done / (1024 * 1024), 1)
                            self.progress["total_mb"] = total_mb
                            self.progress["speed_mb_s"] = speed
                            self.progress["eta_seconds"] = eta
                            self.progress["eta_formatted"] = (f"{eta}s rimanenti" if eta < 60 else
                                                              f"{eta // 60}m {eta % 60}s rimanenti" if eta < 3600 else
                                                              f"{eta // 3600}h {(eta % 3600) // 60}m rimanenti")
                            self.progress["status"] = (f"Copia su Google Drive in corso: {pct}% "
                                                       f"({round(done / (1024 * 1024), 1)}/{total_mb} MB - {speed} MB/s)")
                        self._notify_subscribers()
            shutil.copystat(source, tmp)
            os.replace(tmp, dest)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            with self.lock:
                self.cancel_requested = False
            raise

    @staticmethod
    def _safety_dirs(server_root: str) -> List[str]:
        """Cartelle dei ripristini di questo server: <server>_prima_del_ripristino, con _2, _3… se quel nome era occupato."""
        parent, name = os.path.split(server_root + RESTORE_SAFETY_SUFFIX)
        pattern = re.compile(re.escape(os.path.normcase(name)) + r"(_\d+)?$")
        try:
            found = [n for n in os.listdir(parent) if pattern.match(os.path.normcase(n))]
        except OSError:
            return []
        return [os.path.join(parent, n) for n in sorted(found) if os.path.isdir(os.path.join(parent, n))]

    def _restore_marker_path(self) -> str:
        if not self.server_dir:
            return ""
        root = os.path.abspath(self.server_dir)
        for d in self._safety_dirs(root):
            if os.path.isfile(os.path.join(d, RESTORE_MARKER_NAME)):
                return os.path.join(d, RESTORE_MARKER_NAME)
        return os.path.join(root + RESTORE_SAFETY_SUFFIX, RESTORE_MARKER_NAME)

    def restore_interrupted(self) -> bool:
        """True se l'ultimo ripristino di questo server non è arrivato alla fine (programma chiuso, PC spento, errore)."""
        marker = self._restore_marker_path()
        return bool(marker) and os.path.isfile(marker)

    def busy_message(self) -> Optional[str]:
        """Motivo per non avviare il server mentre un backup o un ripristino legge o scrive i suoi file."""
        with self.lock:
            if not self.is_running:
                return RESTORE_INTERRUPTED_MSG if self.restore_interrupted() else None
            restore = self.progress.get("operation") == "restore"
        if restore:
            return "Ripristino in corso: il server si potrà avviare quando sarà finito."
        return "Backup in corso: il server si potrà avviare quando sarà finito."

    def cloud_backup_check(self) -> Optional[Dict[str, Any]]:
        """Confronta la copia su Google Drive con l'ultimo backup sul Desktop. None se va bene o se non si può
        confrontare (nessun backup sul Desktop, Drive non collegato); altrimenti il problema:
        "missing" (su Drive non c'è), "older" (su Drive è più vecchia), "size" (stessa data ma peso diverso)."""
        cloud_dir = self.cloud_sync_dir
        if not cloud_dir or not os.path.isdir(cloud_dir):
            return None
        # Il più recente sul Desktop: può essere una copia con la data, se l'ultimo backup era aperto (_put_in_place)
        found = [p for p in [self.target_path] + self._own_old_copies(self.target_path) if os.path.isfile(p)]
        if not os.path.isfile(self.target_path) or not found:
            return None
        latest = max(found, key=os.path.getmtime)
        desk_mtime = os.path.getmtime(latest)
        desk_size = os.path.getsize(latest)
        info = {
            "desktop_date": datetime.fromtimestamp(desk_mtime).strftime("%d/%m/%Y %H:%M"),
            "desktop_mb": round(desk_size / (1024 * 1024), 1),
        }
        cloud_path = self._cloud_target()
        if not os.path.isfile(cloud_path):
            return dict(info, problem="missing")
        cloud_mtime = os.path.getmtime(cloud_path)
        cloud_size = os.path.getsize(cloud_path)
        info.update({
            "cloud_date": datetime.fromtimestamp(cloud_mtime).strftime("%d/%m/%Y %H:%M"),
            "cloud_mb": round(cloud_size / (1024 * 1024), 1),
        })
        # La copia su Drive conserva la data del file (shutil.copy2): un'ora di margine per gli orologi
        if cloud_mtime < desk_mtime - 3600:
            return dict(info, problem="older")
        if abs(cloud_size - desk_size) > max(1024 * 1024, desk_size * 0.02):
            return dict(info, problem="size")
        return None

    def _backup_entry(self, path: str, location: str, entry_id: str) -> Optional[Dict[str, Any]]:
        try:
            sz = os.path.getsize(path)
            formatted_d = datetime.fromtimestamp(os.path.getmtime(path)).strftime("%d/%m/%Y %H:%M:%S")
        except OSError:
            return None
        meta = self._cached_info(path)
        return {
            "id": entry_id,
            "location": location,
            "location_label": "Desktop" if location == "desktop" else "Google Drive / Cloud",
            "path": path,
            "filename": os.path.basename(path),
            "size_mb": round(sz / (1024 * 1024), 1),
            "date": formatted_d,
            "modified": formatted_d,
            # Di quale server è (None per i backup delle versioni precedenti, che non lo scrivevano)
            "server_name": meta.get("server_name") or None,
            "same_server": self.belongs_to_current(meta),
        }

    @staticmethod
    def _is_our_backup_name(filename: str) -> bool:
        low = filename.lower()
        return low.endswith(".zip") and low.startswith("backup_")

    def list_available_backups(self) -> List[Dict[str, Any]]:
        """Backup sul Desktop (uno per server, più quello unico delle versioni precedenti) e su Google Drive.
        Prima quelli del server attivo."""
        backups = []
        current = os.path.normcase(self.target_path)
        # 1. Desktop: "desktop" resta l'id del backup del server attivo (lo usano le versioni precedenti dell'app)
        try:
            names = sorted(os.listdir(self.desktop_dir)) if os.path.isdir(self.desktop_dir) else []
        except OSError:
            names = []
        for f in names:
            fp = os.path.join(self.desktop_dir, f)
            if not self._is_our_backup_name(f) or not os.path.isfile(fp):
                continue
            # Sul Desktop solo i file creati da Voxarium (con i metadati) o il backup unico delle versioni precedenti
            if f.lower() != LEGACY_BACKUP_FILENAME.lower() and not self._cached_info(fp):
                continue
            is_current = os.path.normcase(fp) == current
            entry = self._backup_entry(fp, "desktop", "desktop" if is_current else f"desktop_{f}")
            if entry:
                backups.append(entry)

        # 2. Cloud sync backups
        if self.cloud_sync_dir and os.path.isdir(self.cloud_sync_dir):
            try:
                for root, dirs, files in os.walk(self.cloud_sync_dir):
                    for f in files:
                        fp = os.path.join(root, f)
                        if not self._is_our_backup_name(f) or not os.path.isfile(fp):
                            continue
                        if f.lower() != LEGACY_BACKUP_FILENAME.lower() and not self._cached_info(fp):
                            continue
                        if os.path.normcase(fp) != current:
                            # Con la sottocartella: due file con lo stesso nome avevano lo stesso id, e "Elimina"
                            # sul più vecchio cancellava il più recente
                            rel = os.path.relpath(fp, self.cloud_sync_dir).replace("\\", "/")
                            entry = self._backup_entry(fp, "cloud", f"cloud_{rel}")
                            if entry:
                                backups.append(entry)
            except Exception:
                pass
        # Prima il server attivo (il suo ultimo backup in cima, poi le copie precedenti dalla più recente), poi i
        # backup vecchi senza nome del server, poi gli altri server
        order = {True: 0, None: 1, False: 2}

        def _mtime(b):
            try:
                return os.path.getmtime(b["path"])
            except OSError:
                return 0.0
        backups.sort(key=lambda b: (order[b["same_server"]], b["location"] != "desktop", b["id"] != "desktop", -_mtime(b)))
        return backups

    def _resolve_known_backup(self, id_or_path: Optional[str]) -> Optional[str]:
        if not id_or_path or id_or_path == "desktop":
            return self.target_path if os.path.exists(self.target_path) else None
        wanted = os.path.normcase(os.path.abspath(id_or_path)) if os.path.isabs(id_or_path) else None
        backups = self.list_available_backups()
        for b in backups:
            if b.get("id") == id_or_path or (wanted and os.path.normcase(os.path.abspath(b["path"])) == wanted):
                return b["path"]
        # Solo il nome del file: vale se ce n'è uno solo (lo stesso nome può stare sul Desktop e su Drive)
        same_name = [b["path"] for b in backups if b.get("filename") == id_or_path]
        return same_name[0] if len(same_name) == 1 else None

    def delete_backup(self, backup_id_or_path: str) -> Dict[str, Any]:
        with self.lock:
            if self.is_running:
                return {"status": "error", "message": "Impossibile eliminare backup mentre un'operazione è in corso."}

        target_path = self._resolve_known_backup(backup_id_or_path)
        if not target_path or not os.path.exists(target_path):
            return {"status": "error", "message": f"File di backup non trovato: {backup_id_or_path}"}

        if not target_path.lower().endswith(".zip"):
            return {"status": "error", "message": "Operazione non consentita: il file selezionato non è un archivio .zip"}

        try:
            os.remove(target_path)
            fname = os.path.basename(target_path)
            return {"status": "success", "message": f"Archivio backup '{fname}' eliminato con successo!"}
        except Exception as e:
            return {"status": "error", "message": f"Errore durante l'eliminazione del backup: {e}"}

    def restore_check(self, src: str) -> Optional[Dict[str, Any]]:
        """None se il backup si può ripristinare nel server attivo senza chiedere; altrimenti l'errore da mostrare
        (code "other_server": è di un altro server; "unknown_server": backup vecchio, con più server non si sa di quale)."""
        meta = self._cached_info(src)
        same = self.belongs_to_current(meta)
        ident = self.server_identity()
        if same is True:
            return None
        if same is None:
            # Con un solo server il backup vecchio non può che essere suo
            if ident.get("servers") is None or ident["servers"] <= 1:
                return None
            return {"status": "error", "code": "unknown_server", "backup_server": None,
                    "current_server": ident["server_name"],
                    "message": (f"Non si sa di quale server sia questo backup (creato con una versione precedente). "
                                f"Il ripristino sostituisce tutti i file del server attivo \"{ident['server_name']}\": "
                                f"conferma dal pannello sul PC se è davvero suo.")}
        other = meta.get("server_name") or "?"
        return {"status": "error", "code": "other_server", "backup_server": other,
                "current_server": ident["server_name"],
                "message": (f"Questo backup è del server \"{other}\", ma il server attivo è \"{ident['server_name']}\". "
                            f"Il ripristino sostituirebbe tutti i suoi file con quelli dell'altro server: "
                            f"attiva prima il server \"{other}\" oppure conferma dal pannello sul PC.")}

    def start_restore(self, is_server_stopped: bool, source_path: Optional[str] = None,
                      confirm_other_server: bool = False) -> Dict[str, Any]:
        with self.lock:
            if self.is_running:
                return {"status": "error", "message": "Un'operazione di backup o ripristino è già in corso."}
            if not is_server_stopped:
                return {"status": "error", "message": "Il server Minecraft deve essere COMPLETAMENTE SPENTO per eseguire il ripristino sicuro."}

            if not self.server_dir or not os.path.exists(self.server_dir):
                return {"status": "error", "message": f"Cartella del server Minecraft non configurata o non trovata: {self.server_dir}"}

            src = self._resolve_known_backup(source_path)
            if not src or not os.path.exists(src):
                return {"status": "error", "message": f"File di backup non trovato: {source_path or self.target_filename}"}

            # Il ripristino cancella i file che non sono nel backup: un backup di un altro server sostituirebbe
            # tutto il server attivo. Si fa solo se l'utente lo conferma.
            check = self.restore_check(src)
            if check and not confirm_other_server:
                return check

            server_root = os.path.abspath(self.server_dir)

            self.is_running = True
            self.cancel_requested = False
            self.progress = {
                "operation": "restore",
                "active": True,
                "percent": 0,
                "processed_mb": 0.0,
                "total_mb": 0.0,
                "current_file": "Apertura archivio di backup...",
                "files_processed": 0,
                "files_total": 0,
                "speed_mb_s": 0.0,
                "eta_seconds": 0,
                "eta_formatted": "Calcolo in corso...",
                "elapsed_seconds": 0,
                "status": "Preparazione al ripristino dell'archivio...",
                "error": None,
                "target_path": src,
                "target_filename": os.path.basename(src),
                "completed_at": None,
                "cloud_synced": False,
                "cloud_error": None
            }
        self._notify_subscribers()

        def _worker():
            start_time = time.time()
            last_notify = time.time()
            done_bytes = 0
            files_done = 0
            undo = []        # (file del server, dove è finito quello di prima o None se non c'era, attributi): per annullare
            made_dirs = []   # cartelle create dal ripristino
            # Il mondo di adesso non si cancella: i file sostituiti o tolti si spostano (sullo stesso disco è immediato)
            # in <server>_prima_del_ripristino accanto alla cartella del server.
            old_safety = self._safety_dirs(server_root)
            # Dopo un ripristino interrotto la cartella di sicurezza ha l'unica copia dei file di prima già sostituiti: si
            # continua con quella
            safety_root = next((d for d in old_safety if os.path.isfile(os.path.join(d, RESTORE_MARKER_NAME))), None)
            resume = safety_root is not None
            if resume:
                old_safety.remove(safety_root)
            else:
                # Nome nuovo se quello di sempre è occupato: la copia del ripristino precedente si toglie solo quando
                # questo è riuscito. Prima si cancellava subito e, se un suo file era aperto, il ripristino proseguiva
                # senza mettere da parte niente
                safety_root = server_root + RESTORE_SAFETY_SUFFIX
                n = 2
                while os.path.lexists(safety_root):
                    safety_root = f"{server_root}{RESTORE_SAFETY_SUFFIX}_{n}"
                    n += 1

            def _clear_marker():
                try:
                    _retry_locked(lambda: os.remove(os.path.join(safety_root, RESTORE_MARKER_NAME)))
                except OSError:
                    pass

            def _file_attrs(path: str):
                """Rende scrivibile il file e restituisce gli attributi di prima (permessi su Linux)."""
                if os.path.islink(path) or not os.path.isfile(path):
                    return None
                mode = stat.S_IMODE(os.stat(path).st_mode)
                attrs = _make_writable(path)
                return attrs if os.name == "nt" else mode

            def _put_attrs(path: str, attrs):
                if attrs in (None, -1, 0xFFFFFFFF):
                    return
                try:
                    if os.name == "nt":
                        ctypes.windll.kernel32.SetFileAttributesW(path, attrs)
                    else:
                        os.chmod(path, attrs)
                except Exception:
                    pass

            def _set_aside(path: str):
                """Mette un file del server nella cartella di sicurezza. Restituisce (dove è finito, spostato): se non è
                stato spostato ma solo copiato, è ancora al suo posto. OSError se non ci riesce: il file non è cambiato."""
                dst = os.path.join(safety_root, os.path.relpath(path, server_root))
                if resume:
                    if os.path.lexists(dst):
                        # Lì c'è già la versione di prima: quella nel server è del ripristino interrotto
                        _retry_locked(lambda: os.remove(path))
                        return dst, True
                    up = os.path.dirname(dst)
                    while not os.path.lexists(up):
                        up = os.path.dirname(up)
                    if not os.path.isdir(up):
                        # Prima al posto della sua cartella c'era un file: questo l'ha creato il ripristino interrotto
                        _retry_locked(lambda: os.remove(path))
                        return None, True
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    _retry_locked(lambda: os.replace(path, dst))
                    return dst, True
                except OSError:
                    # Aperto in un altro programma, o in una cartella collegata su un altro disco. Prima un .tmp: una
                    # copia a metà (disco pieno, PC spento) non deve sembrare il file di prima
                    try:
                        shutil.copy2(path, dst + ".tmp")
                        os.replace(dst + ".tmp", dst)
                    except OSError:
                        _discard(dst + ".tmp")
                        raise
                    return dst, False

            def _discard(path: str):
                try:
                    os.remove(path)
                except OSError:
                    pass

            def _take_away(path: str):
                """Toglie un file dal server tenendolo nella cartella di sicurezza."""
                attrs = _file_attrs(path)
                try:
                    aside, moved = _set_aside(path)
                    if not moved:
                        try:
                            _retry_locked(lambda: os.remove(path))
                        except OSError:
                            _discard(aside)
                            raise
                except OSError:
                    _put_attrs(path, attrs)
                    raise
                undo.append((path, aside, attrs))

            def _ensure_dir(folder: str):
                """Crea le cartelle che mancano. Un file con quel nome si mette da parte (prima il ripristino si fermava
                lì ogni volta e il server restava bloccato); un collegamento non si sostituisce mai con una cartella."""
                p = server_root
                rel = os.path.relpath(folder, server_root)
                for part in ([] if rel == "." else rel.split(os.sep)):
                    p = os.path.join(p, part)
                    if os.path.isdir(p):
                        continue
                    if _is_dir_link(p):
                        raise OSError(f"{p}: {LINK_UNREACHABLE_MSG}")
                    if os.path.lexists(p):
                        _take_away(p)
                    os.mkdir(p)
                    made_dirs.append(p)

            def _put_back() -> bool:
                """Rimette il mondo com'era prima di questo ripristino. False se qualche file non è tornato a posto."""
                ok = True

                def _one(dest, aside, attrs):
                    if aside is None:
                        if os.path.lexists(dest):
                            _make_writable(dest)
                            os.remove(dest)
                        return
                    if os.path.isdir(dest) and not _is_dir_link(dest):
                        _remove_empty_dirs(dest)      # cartella creata al posto di un file
                    elif os.path.isdir(aside) and os.path.lexists(dest):
                        os.remove(dest)               # file creato al posto di una cartella
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    try:
                        os.replace(aside, dest)
                    except OSError:
                        if os.path.isdir(aside):
                            raise
                        shutil.copy2(aside, dest)     # aperto in un altro programma, o su un altro disco
                        _discard(aside)
                    _put_attrs(dest, attrs)

                for dest, aside, attrs in reversed(undo):
                    try:
                        _retry_locked(lambda: _one(dest, aside, attrs))
                    except OSError as re_err:
                        ok = False
                        print(f"[Ripristino] {dest} non rimesso com'era: {re_err}")
                for d in reversed(made_dirs):
                    try:
                        os.rmdir(d)
                    except OSError:
                        pass
                # Dopo un ripristino interrotto si rimettono solo i file toccati adesso: il mondo resta a metà
                if ok and not resume:
                    _clear_marker()
                    _remove_empty_dirs(safety_root)
                return ok and not resume

            def _still_locked(infos) -> List[str]:
                """Altri file del server bloccati, da dire tutti insieme all'utente. Non modifica nulla."""
                names = []
                for i in infos:
                    p = os.path.join(server_root, i.filename)
                    if self.cancel_requested:
                        break
                    if i.is_dir() or not os.path.isfile(p) or not os.access(p, os.W_OK):
                        continue
                    try:
                        with open(p, "r+b"):
                            pass
                    except PermissionError:
                        names.append(i.filename)
                    except OSError:
                        pass
                return names

            def _finish_failed(status: str, error: str, eta: str = ""):
                with self.lock:
                    self.progress["status"] = status
                    self.progress["error"] = error
                    self.progress["active"] = False
                    self.progress["percent"] = 0
                    self.progress["speed_mb_s"] = 0
                    self.progress["eta_seconds"] = 0
                    self.progress["eta_formatted"] = eta
                    self.cancel_requested = False
                    self.is_running = False
                self._notify_subscribers()

            try:
                with zipfile.ZipFile(src, 'r') as zf:
                    infolist = zf.infolist()
                    meta = {}
                    if BACKUP_INFO_NAME in zf.namelist():
                        try:
                            meta = json.loads(zf.read(BACKUP_INFO_NAME).decode("utf-8"))
                        except Exception:
                            meta = {}
                    # Archivi senza metadati (creati prima di questa versione): per sicurezza Distant Horizons
                    # si considera escluso, quindi i suoi file non vengono mai cancellati
                    exclude_lod = bool(meta.get("exclude_lod_cache", True))

                    infolist = [i for i in infolist if i.filename != BACKUP_INFO_NAME]
                    total_bytes = sum(i.file_size for i in infolist if not i.is_dir())
                    files_total = len([i for i in infolist if not i.is_dir()])
                    total_mb = round(total_bytes / (1024 * 1024), 1)

                    with self.lock:
                        self.progress["total_mb"] = total_mb
                        self.progress["files_total"] = files_total
                        self.progress["status"] = f"Avvio estrazione archivio ({total_mb} MB in {files_total} file)..."
                    self._notify_subscribers()

                    # I file di adesso si spostano (non liberano spazio): il disco del server deve contenere tutto il
                    # backup. Prima con poco spazio i file non scritti restavano solo nella cartella di sicurezza e il
                    # ripristino finiva "con successo" con un mondo a metà
                    needed = int(total_bytes * 1.02) + 64 * 1024 * 1024

                    def _free():
                        return self._free_bytes(os.path.dirname(server_root) or server_root)
                    free = _free()
                    if free is not None and free < needed:
                        # La copia del ripristino precedente si toglie prima solo se così lo spazio basta
                        reclaim = sum(_tree_size(d) for d in old_safety)
                        if free + reclaim >= needed:
                            for d in old_safety:
                                try:
                                    _remove_tree(d)
                                except OSError as oe:
                                    print(f"[Ripristino] {d} non tolta: {oe}")
                            free = _free()
                        if free is not None and free < needed:
                            raise RestoreSpaceError(RESTORE_SPACE_MSG.format(round(needed / 1024 ** 3, 1),
                                                                             round(free / 1024 ** 3, 1)))
                    if not resume:
                        try:
                            os.makedirs(safety_root)
                            with open(os.path.join(safety_root, RESTORE_MARKER_NAME), "w", encoding="utf-8") as mf:
                                mf.write(os.path.basename(src))
                        except OSError as se:
                            print(f"[Ripristino] Cartella {safety_root} non creata: {se}")
                            _clear_marker()
                            _remove_empty_dirs(safety_root)
                            raise RestoreSpaceError(RESTORE_NO_SAFETY_MSG.format(os.path.basename(safety_root)))

                    # File che il backup non è riuscito a leggere: non si rimettono (nei backup fatti fino alla
                    # 4.24.0 possono essere nello ZIP tagliati a metà) e quelli del server restano come sono
                    skipped_set = {
                        os.path.normcase(os.path.normpath(p))
                        for p in meta.get("skipped", [])
                    }
                    CHUNK_SIZE = 2 * 1024 * 1024  # 2 MB chunks
                    written = set()
                    for idx, info in enumerate(infolist):
                        if self.cancel_requested:
                            raise InterruptedError("Ripristino annullato dall'utente.")
                        norm_name = os.path.normcase(os.path.normpath(info.filename))
                        if not info.is_dir() and norm_name in skipped_set:
                            continue

                        dest = os.path.abspath(os.path.join(server_root, info.filename))
                        old_attrs = None
                        try:
                            if os.path.commonpath([server_root, dest]) != server_root or (dest == server_root and not info.is_dir()):
                                raise OSError("percorso fuori dalla cartella del server")
                            if info.is_dir():
                                _ensure_dir(dest)
                                continue

                            _ensure_dir(os.path.dirname(dest))
                            aside, moved = None, True
                            if norm_name in written:
                                pass   # nome ripetuto nello ZIP: il file di prima è già da parte, questo è del backup
                            elif os.path.isdir(dest):
                                # Cartella al posto di un file del backup: da parte tutta intera
                                aside = os.path.join(safety_root, os.path.relpath(dest, server_root))
                                if _is_dir_link(dest) or os.path.lexists(aside):
                                    raise OSError("al posto del file c'è una cartella")
                                os.makedirs(os.path.dirname(aside), exist_ok=True)
                                _retry_locked(lambda: os.replace(dest, aside))
                                undo.append((dest, aside, None))
                            else:
                                if os.path.lexists(dest):
                                    old_attrs = _file_attrs(dest)
                                    try:
                                        aside, moved = _set_aside(dest)
                                    except OSError:
                                        _put_attrs(dest, old_attrs)
                                        raise
                                undo.append((dest, aside, old_attrs))
                            try:
                                out_f = _retry_locked(lambda: open(dest, "wb"))
                            except OSError:
                                if not moved:
                                    # Bloccato in scrittura: è ancora quello di prima, non c'è niente da rimettere
                                    undo.pop()
                                    _discard(aside)
                                    _put_attrs(dest, old_attrs)
                                raise
                            written.add(norm_name)
                            with out_f, zf.open(info) as src_f:
                                while True:
                                    if self.cancel_requested:
                                        raise InterruptedError("Ripristino annullato dall'utente.")
                                    chunk = src_f.read(CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    out_f.write(chunk)
                                    done_bytes += len(chunk)
                                    now = time.time()
                                    if now - last_notify >= 0.15:
                                        elapsed = max(0.1, now - start_time)
                                        pct = min(99, int((done_bytes / max(1, total_bytes)) * 100))
                                        speed_mb_s = round((done_bytes / (1024 * 1024)) / elapsed, 1)
                                        rem_bytes = max(0, total_bytes - done_bytes)
                                        rem_sec = int(rem_bytes / max(1, (done_bytes / elapsed)))
                                        mins, secs = divmod(rem_sec, 60)
                                        eta_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"
                                        with self.lock:
                                            self.progress["percent"] = pct
                                            self.progress["processed_mb"] = round(done_bytes / (1024 * 1024), 1)
                                            self.progress["speed_mb_s"] = speed_mb_s
                                            self.progress["eta_seconds"] = rem_sec
                                            self.progress["eta_formatted"] = eta_str
                                            self.progress["elapsed_seconds"] = int(elapsed)
                                            self.progress["files_processed"] = files_done
                                            self.progress["current_file"] = os.path.basename(info.filename)
                                            self.progress["status"] = f"Ripristino in corso: {pct}% ({round(done_bytes / (1024 * 1024), 1)}/{total_mb} MB)"
                                        self._notify_subscribers()
                                        last_notify = now

                            files_done += 1
                            # Restore timestamp
                            if len(info.date_time) >= 6 and info.date_time[0] >= 1980:
                                try:
                                    t = time.mktime(info.date_time + (0, 0, -1))
                                    os.utime(dest, (t, t))
                                except Exception:
                                    pass
                            # Restore file attributes if previously saved
                            if os.name == "nt":
                                _put_attrs(dest, old_attrs)
                        except InterruptedError:
                            raise
                        except Exception as fe:
                            # Un file non ripristinato = mondo misto: ci si ferma e si rimette tutto com'era. Prima si
                            # proseguiva e finiva "con successo", con il server avviabile
                            print(f"[Ripristino] {info.filename} non ripristinato: {fe}")
                            raise RestoreFilesError([info.filename] + _still_locked(infolist[idx + 1:]), _is_disk_full(fe))

                    # Pulizia dei file creati dopo il backup. Si eliminano SOLO i file che il backup avrebbe salvato:
                    # quelli esclusi (backups/, crash-reports/, Distant Horizons se escluso, file di sistema...) non si toccano.
                    backup_file_set = {
                        os.path.normcase(os.path.normpath(i.filename))
                        for i in infolist
                        if not i.is_dir()
                    }
                    backup_dirs = set()
                    for name in backup_file_set:
                        up = os.path.dirname(name)
                        while up and up not in backup_dirs:
                            backup_dirs.add(up)
                            up = os.path.dirname(up)

                    def _clean_dir(rel: str) -> bool:
                        norm = os.path.normcase(rel)
                        if norm in skipped_set or _is_excluded_from_backup(os.path.join(rel, "_"), exclude_lod):
                            return False
                        # Cartella collegata: solo se il backup ne ha i file. I backup vecchi fatti su Linux non ce li
                        # hanno, e si sarebbe tolto tutto il mondo che sta sull'altro disco
                        return norm in backup_dirs or not _is_dir_link(os.path.join(server_root, rel))

                    tree = list(_walk_server(server_root, _clean_dir))
                    not_removed = []
                    for root, dirs, files in tree:
                        for f in files:
                            if self.cancel_requested:
                                raise InterruptedError("Ripristino annullato dall'utente.")
                            full_f = os.path.join(root, f)
                            rel_f = os.path.relpath(full_f, server_root)
                            if _is_excluded_from_backup(rel_f, exclude_lod):
                                continue
                            norm_rel = os.path.normcase(os.path.normpath(rel_f))
                            if norm_rel in backup_file_set or norm_rel in skipped_set or not os.path.lexists(full_f):
                                continue
                            try:
                                _take_away(full_f)
                            except OSError as fe:
                                print(f"[Ripristino] {rel_f} non tolto: {fe}")
                                not_removed.append(rel_f.replace("\\", "/"))
                    if not_removed:
                        raise RestoreFilesError(not_removed)
                    for root, dirs, files in reversed(tree):
                        if self.cancel_requested:
                            raise InterruptedError("Ripristino annullato dall'utente.")
                        if root != server_root and not _is_dir_link(root):
                            try:
                                if not os.listdir(root):
                                    os.rmdir(root)
                            except OSError:
                                pass
                    if self.cancel_requested:
                        raise InterruptedError("Ripristino annullato dall'utente.")

                    _clear_marker()
                    undo.clear()   # da qui il ripristino è riuscito: non si torna più indietro
                    made_dirs.clear()
                    # Si tiene solo l'ultima copia: se si è ripristinato il backup sbagliato, il mondo di prima è lì
                    for d in old_safety:
                        if os.path.isdir(d):
                            try:
                                _remove_tree(d)
                            except OSError as oe:
                                print(f"[Ripristino] {d} non tolta: {oe}")
                    elapsed = max(1, int(time.time() - start_time))
                    final_mb = round(done_bytes / (1024 * 1024), 1)
                    avg_speed = round(final_mb / max(0.1, elapsed), 1)
                    status_text = f"Ripristino completato con successo in {elapsed}s! Mondo ripristinato ({files_done} file, {final_mb} MB)."
                    if skipped_set:
                        status_text += f" (Avviso: {len(skipped_set)} file mancavano già nel backup e sono rimasti come prima)"
                    status_text += f" Il mondo di prima è nella cartella {os.path.basename(safety_root)}."

                    with self.lock:
                        self.is_running = False
                        self.progress["active"] = False
                        self.progress["percent"] = 100
                        self.progress["processed_mb"] = final_mb
                        self.progress["speed_mb_s"] = avg_speed
                        self.progress["eta_seconds"] = 0
                        self.progress["eta_formatted"] = "Completato"
                        self.progress["elapsed_seconds"] = elapsed
                        self.progress["files_processed"] = files_done
                        self.progress["completed_at"] = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
                        self.progress["status"] = status_text
                    self._notify_subscribers()

            except RestoreSpaceError as se:
                _finish_failed(str(se), str(se))
            except InterruptedError:
                with self.lock:
                    self.progress["status"] = "Ripristino annullato e bloccato dall'utente."
                self._notify_subscribers()
                # Il mondo torna com'era: prima restava metà del backup e metà del mondo di prima. is_running resta vero
                # finché i file non sono a posto: prima diventava falso subito e in quei secondi si potevano avviare il
                # server o un altro backup con il mondo ancora a metà
                if _put_back():
                    status = RESTORE_CANCELLED_MSG
                else:
                    status = RESTORE_INTERRUPTED_MSG if resume else RESTORE_CANCELLED_PARTIAL_MSG
                _finish_failed(status, "Operazione annullata dall'utente.", "Annullato")
            except RestoreFilesError as rf:
                if _put_back():
                    if rf.disk_full:
                        # Prima diceva di chiudere i programmi che usano i file: il motivo è lo spazio finito a metà
                        msg = RESTORE_SPACE_MSG.format(round(needed / 1024 ** 3, 1),
                                                       round((_free() or 0) / 1024 ** 3, 1))
                    else:
                        msg = rf.format(RESTORE_FAILED_MSG)
                else:
                    msg = rf.format(RESTORE_FAILED_PARTIAL_MSG, os.path.basename(safety_root))
                _finish_failed(msg, msg)
            except Exception as e:
                # Anche per un errore imprevisto il mondo torna com'era: prima restava a metà e bloccato
                restored = _put_back() if undo or not resume else False
                status = f"Errore nel ripristino: {e}"
                if not restored and os.path.isfile(os.path.join(safety_root, RESTORE_MARKER_NAME)):
                    status += " " + RESTORE_INTERRUPTED_MSG
                _finish_failed(status, str(e) or status)

        t = threading.Thread(target=_worker, daemon=True)
        with self.lock:
            self._worker_thread = t
        t.start()
        return {"status": "success", "message": "Ripristino avviato in background."}
