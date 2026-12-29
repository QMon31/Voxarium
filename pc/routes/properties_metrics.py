"""Proprietà del server (server.properties), grafici delle ultime 24 ore e cartella cloud dei backup."""
from fastapi import HTTPException
from fastapi import Request
import os
import re
from typing import Optional
from fastapi import APIRouter
from pydantic import BaseModel
import instance_manager
from platform_utils import CONFIG_NOT_SAVED_MSG, encode_like, read_text_keep_encoding, write_bytes_atomic

from app import (
    CloudSyncRequest, PropertiesUpdateRequest, backup_mgr, is_safe_server_path, manager,
    minecraft_port_error, request_minecraft_port_sync, verify_admin_access,
)

router = APIRouter()

SERVER_SWITCHED_MSG = "Il server attivo è cambiato: ricarica la pagina prima di salvare."


class InstanceCheckRequest(BaseModel):
    instance_id: Optional[str] = None


class PropertiesSaveRequest(PropertiesUpdateRequest):
    instance_id: Optional[str] = None


def _refuse_if_server_switched(instance_id: Optional[str]):
    """Server attivo diverso da quello mostrato quando il pannello ha letto i dati: prima, cambiando server da un altro
    dispositivo, si salvavano le proprietà di un server sull'altro. Pannelli e app vecchi non mandano instance_id."""
    if instance_id and instance_id != instance_manager.get_active_instance().get("id"):
        raise HTTPException(status_code=409, detail=SERVER_SWITCHED_MSG)


def _read_props_text(path: str) -> str:
    """Testo di server.properties nella codifica del file: prima, letto sempre come UTF-8, un file salvato con quella di
    Windows perdeva le lettere accentate."""
    try:
        return read_text_keep_encoding(path)[0]
    except ValueError:   # non è testo: si mostra quello che si riesce a leggere
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()


def _validate_raw_server_port(raw_text: str):
    """Controlla che un eventuale server-port= nel testo di server.properties sia un numero valido e non una porta riservata."""
    for line in (raw_text or "").splitlines():
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k, v = s.split("=", 1)
            if k.strip() == "server-port":
                try:
                    port_val = int(v.strip())
                except ValueError:
                    raise HTTPException(status_code=400, detail="Porta del server non valida: inserisci un numero tra 1024 e 65535.")
                port_err = minecraft_port_error(port_val)
                if port_err:
                    raise HTTPException(status_code=400, detail=port_err)


# =========================================================
# SERVER.PROPERTIES, 24H METRICS & CLOUD BACKUP CONFIG
# =========================================================
@router.get("/api/server/properties")
def api_get_server_properties(request: Request):
    verify_admin_access(request)
    server_dir = (manager.config.get("server_dir") or "").strip()
    props_path = os.path.join(server_dir, "server.properties") if server_dir else ""
    bak_path = (props_path + ".bak") if props_path else ""
    raw_text = ""
    if props_path and os.path.isfile(props_path):
        try:
            raw_text = _read_props_text(props_path)
        except Exception:
            pass

    props = manager.get_server_properties()
    pvp_rule = manager.pvp_is_gamerule()
    if pvp_rule:
        # Minecraft 1.21.9+: pvp= non c'è più in server.properties. Pannello e app leggono "pvp" da qui: valore vero
        # dal server acceso, altrimenti quello scelto dal pannello (prima mostravano sempre "attivo")
        value = manager.read_gamerules(["pvp"]).get("pvp") if manager.state == "ONLINE" else None
        if value is None:
            value = manager.pvp_choice().get("value", "true") != "false"
        props["pvp"] = "true" if value else "false"
    # Mask rcon.password before returning raw_text / props
    raw_text = re.sub(r"(?m)^(rcon\.password=).*$", r"\1********", raw_text)
    if "rcon.password" in props:
        props["rcon.password"] = "********"

    backup_exists = bool(bak_path and os.path.isfile(bak_path))
    backup_info = {}
    if backup_exists:
        try:
            st = os.stat(bak_path)
            backup_info = {
                "size": st.st_size,
                "mtime": st.st_mtime
            }
        except Exception:
            pass

    return {
        "status": "success",
        "properties": props,
        "raw": raw_text,
        "backup_exists": backup_exists,
        "backup_info": backup_info,
        "server_state": manager.state,
        "pvp_is_gamerule": pvp_rule
    }

@router.post("/api/server/properties/restore-backup")
def api_restore_server_properties_backup(request: Request, req: Optional[InstanceCheckRequest] = None):
    verify_admin_access(request)
    _refuse_if_server_switched(req.instance_id if req else None)
    if backup_mgr.is_running:
        raise HTTPException(status_code=409, detail="Attendi la fine del backup o del ripristino in corso.")
    server_dir = (manager.config.get("server_dir") or "").strip()
    if not server_dir or not os.path.isdir(server_dir):
        raise HTTPException(status_code=400, detail="Nessun server collegato: scegli prima la cartella del server.")
    props_path = os.path.join(server_dir, "server.properties")
    bak_path = props_path + ".bak"
    if not os.path.isfile(bak_path):
        raise HTTPException(status_code=404, detail="Nessun file di backup (server.properties.bak) trovato.")

    try:
        import shutil
        shutil.copy2(bak_path, props_path)
        manager.add_log("[Pannello] File server.properties ripristinato con successo dal backup (.bak).")
        raw_text = _read_props_text(props_path)
        props = manager.get_server_properties()
        manager.remember_server_port(manager.get_server_port())
        request_minecraft_port_sync()
        raw_text = re.sub(r"(?m)^(rcon\.password=).*$", r"\1********", raw_text)
        if "rcon.password" in props:
            props["rcon.password"] = "********"
        return {
            "status": "ok",
            "message": "File server.properties ripristinato dal backup (.bak)!",
            "properties": props,
            "raw": raw_text,
            "needs_restart": manager.state == "ONLINE"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Errore durante il ripristino del backup: {e}")

@router.post("/api/server/properties")
def api_save_server_properties(req: PropertiesSaveRequest, request: Request):
    verify_admin_access(request)
    _refuse_if_server_switched(getattr(req, "instance_id", None))
    if backup_mgr.is_running:
        raise HTTPException(status_code=409, detail="Attendi la fine del backup o del ripristino in corso.")
    server_dir = (manager.config.get("server_dir") or "").strip()
    if not server_dir or not os.path.isdir(server_dir):
        raise HTTPException(status_code=400, detail="Nessun server collegato: scegli prima la cartella del server.")
    props_path = os.path.join(server_dir, "server.properties")

    # Read current actual rcon.password to preserve if masked value '********' is sent back
    current_rcon_pw = ""
    if os.path.isfile(props_path):
        try:
            for line in _read_props_text(props_path).split("\n"):
                if line.strip().startswith("rcon.password="):
                    current_rcon_pw = line.strip().split("=", 1)[1]
                    break
        except Exception:
            pass

    if req.raw is not None:
        _validate_raw_server_port(req.raw)
        try:
            write_content = req.raw
            if "rcon.password=********" in write_content:
                write_content = re.sub(
                    r"(?m)^rcon\.password=\*{8}[ \t]*(\r?)$",
                    lambda m: f"rcon.password={current_rcon_pw}{m.group(1)}",
                    write_content,
                )
            if os.path.isfile(props_path):
                import shutil
                shutil.copy2(props_path, props_path + ".bak")
            write_bytes_atomic(props_path, encode_like(props_path, write_content))
            manager.remember_server_port(manager.get_server_port())
            request_minecraft_port_sync()
            manager.add_log("[Pannello] File server.properties modificato direttamente in modalità testo (creato backup server.properties.bak).")
            return {"status": "ok", "message": "File salvato con successo!", "needs_restart": manager.state == "ONLINE"}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Errore scrittura: {e}")

    if req.properties is not None:
        props_to_save = dict(req.properties)
        if "server-port" in props_to_save:
            try:
                prop_port = int(str(props_to_save["server-port"]).strip())
            except ValueError:
                raise HTTPException(status_code=400, detail="Porta del server non valida: inserisci un numero tra 1024 e 65535.")
            port_err = minecraft_port_error(prop_port)
            if port_err:
                raise HTTPException(status_code=400, detail=port_err)
        if props_to_save.get("rcon.password") == "********":
            props_to_save["rcon.password"] = current_rcon_pw
        res = manager.save_server_properties(props_to_save)
        if res.get("status") == "error":
            raise HTTPException(status_code=400, detail=res.get("message"))
        manager.remember_server_port(manager.get_server_port())
        request_minecraft_port_sync()
        res["status"] = "ok"
        return res

    raise HTTPException(status_code=400, detail="Dati non forniti")

@router.get("/api/metrics/history-24h")
def api_get_metrics_24h(request: Request):
    verify_admin_access(request)
    with manager.lock:
        hist = list(manager.metrics_history_24h)
        peak_ram = max((d.get("mc_ram_gb", 0) for d in hist), default=0.0)
        peak_cpu = max((d.get("host_cpu", 0) for d in hist), default=0.0)
        peak_players = max((d.get("players", 0) for d in hist), default=0)
        tps_list = [d.get("tps", 0) for d in hist if d.get("tps", 0) > 0]
        avg_tps = round(sum(tps_list) / len(tps_list), 1) if tps_list else 20.0

        return {
            "status": "success",
            "history": hist,
            "total_snapshots": len(hist),
            "summary": {
                "peak_ram_gb": peak_ram,
                "peak_cpu_percent": peak_cpu,
                "peak_players": peak_players,
                "avg_tps": avg_tps
            }
        }

@router.post("/api/metrics/reset-24h")
def api_reset_metrics_24h(request: Request):
    verify_admin_access(request)
    with manager.lock:
        manager.metrics_history_24h.clear()
        manager._last_24h_snapshot_time = 0.0
    manager.add_log("[Pannello] Storico metriche 24 ore azzerato.")
    return {"status": "success", "message": "Storico metriche 24h azzerato con successo"}

@router.get("/api/backup/cloud-config")
def api_get_backup_cloud_config(request: Request):
    verify_admin_access(request)
    return {
        "cloud_sync_dir": manager.config.get("cloud_backup_dir", "")
    }

@router.get("/api/backup/detect-cloud-drives")
def api_detect_cloud_drives(request: Request):
    verify_admin_access(request)
    candidates = []
    # 1. Google Drive Virtual Drive (G:)
    for g_path in [r"G:\Il mio Drive", r"G:\My Drive", r"G:"]:
        if os.path.exists(g_path):
            candidates.append({
                "type": "google_drive",
                "name": "Google Drive (G:)",
                "recommended_path": os.path.join(g_path, "Backup Minecraft")
            })
            break

    # 2. Local Google Drive folder in userprofile
    user_home = os.path.expanduser("~")
    for local_g in [os.path.join(user_home, "Google Drive"), os.path.join(user_home, "GoogleDrive")]:
        if os.path.exists(local_g):
            candidates.append({
                "type": "google_drive",
                "name": "Google Drive (Cartella Locale)",
                "recommended_path": os.path.join(local_g, "Backup Minecraft")
            })
            break

    # 3. OneDrive
    onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer") or os.path.join(user_home, "OneDrive")
    if onedrive and os.path.exists(onedrive):
        candidates.append({
            "type": "onedrive",
            "name": "Microsoft OneDrive",
            "recommended_path": os.path.join(onedrive, "Backup Minecraft")
        })

    return {
        "status": "success",
        "found": len(candidates) > 0,
        "drives": candidates
    }

@router.post("/api/backup/cloud-config")
def api_set_backup_cloud_config(req: CloudSyncRequest, request: Request):
    verify_admin_access(request)
    target = req.cloud_sync_dir.strip() if req.cloud_sync_dir and req.cloud_sync_dir.strip() else ""
    if target:
        if not is_safe_server_path(target):
            raise HTTPException(status_code=400, detail="Percorso cartella non consentito per motivi di sicurezza.")
        try:
            os.makedirs(target, exist_ok=True)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Impossibile creare o accedere alla cartella cloud specificata: {e}")
    manager.config["cloud_backup_dir"] = target
    saved = manager.save_config()
    backup_mgr.set_cloud_sync_dir(target if target else None)
    if not saved:
        raise HTTPException(status_code=507, detail=CONFIG_NOT_SAVED_MSG)
    return {"status": "success", "cloud_sync_dir": target}
