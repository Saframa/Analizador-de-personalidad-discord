"""
Backend API local para la Interfaz Gráfica de Escritorio (Electron).
Provee endpoints REST para métricas de hardware, control de demonios,
estadísticas agregadas, gestión de perfiles, chat y síntesis de voz.
"""

from contextlib import asynccontextmanager
import datetime
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

# Prevenir interferencias de wandb y forzar UTF-8 en stdout/stderr en Windows
os.environ["WANDB_MODE"] = "disabled"
os.environ["WANDB_SILENT"] = "true"
os.environ["PYTHONIOENCODING"] = "utf-8"

if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from fastapi import FastAPI, File, HTTPException, UploadFile, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
import psutil
import requests

# Asegurar importación de módulos core
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(CURRENT_DIR)
ROOT_DIR = os.path.abspath(os.path.join(BASE_DIR, "..", ".."))
STORAGE_DIR = os.path.join(ROOT_DIR, "storage")
AVATARS_DIR = os.path.join(STORAGE_DIR, "profiles", "avatars")

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from collections import deque
from core.contracts.models import UserProfile
from core.twin.chat_session import DigitalTwinChat
from core.db import sync_all, ProfilerRepository
from core.session_reconciler import is_session_active

logger = logging.getLogger("api_server")

DB_PATH = os.path.join(STORAGE_DIR, "profiler.db")
repo = ProfilerRepository(DB_PATH)

# Instancias compartidas en memoria
_chat_sessions: Dict[str, DigitalTwinChat] = {}
_voice_cloner: Optional[Any] = None
_background_job_status: Dict[str, Any] = {
    "is_running": False,
    "current_task": None,
    "last_run": None,
    "logs": [],
}
_recent_pipeline_logs: deque = deque(maxlen=300)


def _append_pipeline_log(text: str):
    clean = text.strip()
    if clean:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        _recent_pipeline_logs.append(f"[{ts}] {clean}")


def get_voice_cloner() -> Any:
    """Carga diferida (lazy) del motor TTS para arranque instantáneo del backend (<1s)."""
    global _voice_cloner
    if _voice_cloner is None:
        logger.info("Inicializando motor de síntesis de voz (TTS)...")
        from core.tts.cloner import get_voice_cloner as _factory_get_voice_cloner
        _voice_cloner = _factory_get_voice_cloner()
    return _voice_cloner


def get_hardware_metrics() -> Dict[str, Any]:
    """Obtiene métricas de CPU, RAM del sistema y GPU NVIDIA RTX 4070."""
    cpu_percent = psutil.cpu_percent(interval=None)
    ram = psutil.virtual_memory()

    gpu_metrics = {
        "available": False,
        "name": "NVIDIA GeForce RTX 4070",
        "utilization_percent": 0,
        "vram_used_mb": 0,
        "vram_total_mb": 12288,
        "temperature_c": 0,
    }

    try:
        cmd = ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,name", "--format=csv,noheader,nounits"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
        if res.returncode == 0 and res.stdout.strip():
            parts = [p.strip() for p in res.stdout.strip().split(",")]
            if len(parts) >= 4:
                gpu_metrics["available"] = True
                gpu_metrics["utilization_percent"] = int(parts[0])
                gpu_metrics["vram_used_mb"] = int(parts[1])
                gpu_metrics["vram_total_mb"] = int(parts[2])
                gpu_metrics["temperature_c"] = int(parts[3])
                if len(parts) >= 5:
                    gpu_metrics["name"] = parts[4]
    except Exception:
        pass

    return {
        "cpu_percent": cpu_percent,
        "ram_used_gb": round(ram.used / (1024**3), 2),
        "ram_total_gb": round(ram.total / (1024**3), 2),
        "ram_percent": ram.percent,
        "gpu": gpu_metrics,
    }


def get_daemons_status() -> Dict[str, Any]:
    """Verifica si el bot de Discord y el vigilante de IA están en ejecución."""
    recorder_running = False
    recorder_pid = None
    watcher_running = False
    watcher_pid = None

    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or []).lower()
            # Grabador de Discord (node index.js en voice-recorder)
            if ("voice-recorder" in cmd or ("dist" in cmd and "index.js" in cmd)) and "server.py" not in cmd:
                recorder_running = True
                recorder_pid = proc.info["pid"]
            # Vigilante autónomo (main.py watch)
            if "main.py" in cmd and "watch" in cmd:
                watcher_running = True
                watcher_pid = proc.info["pid"]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    # Chequear lock file si el proceso fue lanzado externamente
    for lock_name in [".watcher.pid", "watch.pid"]:
        lock_file = os.path.join(STORAGE_DIR, lock_name)
        if not watcher_running and os.path.exists(lock_file):
            try:
                with open(lock_file, "r") as f:
                    saved_pid = int(f.read().strip())
                    if psutil.pid_exists(saved_pid):
                        watcher_running = True
                        watcher_pid = saved_pid
                        break
            except Exception:
                pass

    # Contar sesiones pendientes
    raw_dir = os.path.join(STORAGE_DIR, "raw_sessions")
    pending_count = 0
    if os.path.exists(raw_dir):
        for s in os.listdir(raw_dir):
            if s.startswith("."):
                continue
            sp = os.path.join(raw_dir, s)
            if os.path.isdir(sp):
                if is_session_active(sp):
                    continue
                tf = os.path.join(sp, "transcript.json")
                ad = os.path.join(sp, "audio")
                pf = os.path.join(ad, ".purged") if os.path.exists(ad) else None
                if not os.path.exists(tf) or (ad and os.path.exists(ad) and not os.path.exists(pf)):
                    pending_count += 1

    # Calcular próximo procesamiento automático (Rolling Sessions)
    next_processing_info = {
        "is_automatic": recorder_running and watcher_running,
        "is_recording": recorder_running,
        "is_watching": watcher_running,
        "active_session_id": None,
        "seconds_remaining": None,
        "elapsed_seconds": None,
        "total_interval_seconds": 900,
        "status_text": "Servicios detenidos" if not recorder_running and not watcher_running else "En espera de llamada",
    }

    if os.path.exists(raw_dir):
        candidates = sorted([
            s for s in os.listdir(raw_dir)
            if not s.startswith(".") and os.path.isdir(os.path.join(raw_dir, s))
        ])
        if candidates:
            latest_sid = candidates[-1]
            latest_path = os.path.join(raw_dir, latest_sid)
            meta_path = os.path.join(latest_path, "session_metadata.json")
            has_meta = os.path.exists(meta_path)
            
            is_active = is_session_active(latest_path) or (recorder_running and not has_meta)
            if not is_active and has_meta:
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        m_data = json.load(f)
                    if not m_data.get("ended_at"):
                        is_active = True
                except Exception:
                    pass

            if is_active and recorder_running:
                active_session_id = latest_sid
                try:
                    start_dt = datetime.datetime.strptime(latest_sid, "%Y-%m-%d_%H-%M-%S")
                    now_dt = datetime.datetime.now()
                    elapsed = max(0.0, (now_dt - start_dt).total_seconds())
                except Exception:
                    elapsed = max(0.0, time.time() - os.path.getmtime(latest_path))

                total_interval = 900  # 15 minutos
                remaining = max(0, int(total_interval - elapsed))

                if _background_job_status["is_running"]:
                    status_text = "Procesando lote en segundo plano..."
                elif not watcher_running:
                    status_text = "Vigilante pausado (se procesará al activarlo)"
                else:
                    mins = remaining // 60
                    secs = remaining % 60
                    status_text = f"Próximo procesamiento en {mins:02d}:{secs:02d}"

                next_processing_info = {
                    "is_automatic": recorder_running and watcher_running,
                    "is_recording": recorder_running,
                    "is_watching": watcher_running,
                    "active_session_id": active_session_id,
                    "seconds_remaining": remaining,
                    "elapsed_seconds": int(elapsed),
                    "total_interval_seconds": total_interval,
                    "status_text": status_text,
                }
            elif _background_job_status["is_running"]:
                next_processing_info = {
                    "is_automatic": False,
                    "is_recording": recorder_running,
                    "is_watching": watcher_running,
                    "active_session_id": None,
                    "seconds_remaining": 0,
                    "elapsed_seconds": 0,
                    "total_interval_seconds": 900,
                    "status_text": "Procesando lote manual en GPU...",
                }
            elif pending_count > 0 and watcher_running:
                next_processing_info = {
                    "is_automatic": True,
                    "is_recording": recorder_running,
                    "is_watching": watcher_running,
                    "active_session_id": None,
                    "seconds_remaining": 5,
                    "elapsed_seconds": 0,
                    "total_interval_seconds": 900,
                    "status_text": f"Procesando {pending_count} sesiones acumuladas...",
                }
            elif recorder_running and not watcher_running:
                next_processing_info["status_text"] = "Grabando (Vigilante pausado)"
            elif watcher_running and not recorder_running:
                next_processing_info["status_text"] = "Vigilante activo (Grabador pausado)"

    watcher_live_file = os.path.join(STORAGE_DIR, ".pipeline_status.json")
    is_watcher_processing = False
    watcher_live_data = None
    if os.path.exists(watcher_live_file):
        try:
            with open(watcher_live_file, "r", encoding="utf-8") as wf:
                w_info = json.load(wf)
            if time.time() - w_info.get("timestamp", 0) < 180 and w_info.get("is_running"):
                is_watcher_processing = True
                watcher_live_data = w_info
        except Exception:
            pass

    is_busy = _background_job_status["is_running"] or is_watcher_processing
    active_job = dict(_background_job_status)
    if is_watcher_processing and not _background_job_status["is_running"]:
        active_job["is_running"] = True
        active_job["current_task"] = watcher_live_data.get("current_task")
        active_job["session_id"] = watcher_live_data.get("session_id")
        active_job["stage"] = watcher_live_data.get("stage")
        active_job["progress_percent"] = watcher_live_data.get("progress_percent", 50)
        active_job["trigger"] = "watcher"

    return {
        "recorder": {
            "active": recorder_running,
            "pid": recorder_pid,
        },
        "watcher": {
            "active": watcher_running,
            "pid": watcher_pid,
        },
        "pending_sessions_count": pending_count,
        "is_processing_batch": is_busy,
        "active_job": active_job,
        "next_processing": next_processing_info,
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(AVATARS_DIR, exist_ok=True)
    # Sincronizar automáticamente el almacenamiento hacia SQLite en el arranque
    try:
        sync_all(STORAGE_DIR, DB_PATH)
        logger.info("Base de datos SQLite sincronizada exitosamente.")
    except Exception as e:
        logger.error(f"Error sincronizando base de datos SQLite: {e}")
    yield
    # Limpieza al cerrar
    global _voice_cloner
    if _voice_cloner is not None:
        _voice_cloner.release()
        _voice_cloner = None


app = FastAPI(title="Discord AI Profiler Local API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==============================================================================
# 1. Endpoints de Estado de Hardware y Demonios
# ==============================================================================

@app.get("/api/status")
def get_system_status():
    """Retorna estado completo de hardware, VRAM y procesos en ejecución."""
    return {
        "timestamp": time.time(),
        "hardware": get_hardware_metrics(),
        "daemons": get_daemons_status(),
        "background_job": _background_job_status,
    }


@app.post("/api/daemon/recorder/toggle")
def toggle_recorder():
    """Inicia o detiene el proceso grabador de Discord de forma limpia."""
    status = get_daemons_status()["recorder"]
    if status["active"]:
        stop_file = os.path.join(STORAGE_DIR, ".recorder_stop")
        try:
            with open(stop_file, "w", encoding="utf-8") as f:
                f.write("stop")
            p = psutil.Process(status["pid"])
            # Esperar hasta 4s a que el bot cierre streams de audio y notifique a Discord
            try:
                p.wait(timeout=4)
            except psutil.TimeoutExpired:
                # Si excede el tiempo, forzar detención de seguridad
                for child in p.children(recursive=True):
                    try:
                        child.terminate()
                    except Exception:
                        pass
                p.terminate()
                p.wait(timeout=2)
            return {"status": "stopped", "message": "Grabador de Discord desconectado y detenido limpiamente."}
        except Exception as e:
            return {"status": "error", "message": str(e)}
        finally:
            if os.path.exists(stop_file):
                try:
                    os.remove(stop_file)
                except Exception:
                    pass
    else:
        # Iniciar grabador
        recorder_dir = os.path.abspath(os.path.join(ROOT_DIR, "services", "voice-recorder"))
        entrypoint = os.path.join(recorder_dir, "dist", "src", "index.js")
        if not os.path.exists(entrypoint):
            raise HTTPException(status_code=500, detail="dist/src/index.js no existe. Compila con npm run build.")
        try:
            log_path = os.path.join(STORAGE_DIR, "recorder.log")
            log_file = open(log_path, "a", encoding="utf-8")
            node_bin = shutil.which("node") or "node"
            proc = subprocess.Popen(
                [node_bin, os.path.join("dist", "src", "index.js")],
                cwd=recorder_dir,
                stdout=log_file,
                stderr=log_file,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            )
            time.sleep(0.5)
            return {"status": "started", "message": f"Grabador de Discord iniciado (PID {proc.pid})."}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))


class DiscordJoinPayload(BaseModel):
    channel_id: str


@app.get("/api/discord/channels")
def get_discord_channels():
    """Consulta en tiempo real la lista de canales de voz desde el bot de Discord."""
    rec_status = get_daemons_status()["recorder"]

    # 1. Si el bot está activo, consultar IPC HTTP local (puerto 5055)
    if rec_status["active"]:
        try:
            r = requests.get("http://127.0.0.1:5055/channels", timeout=1.5)
            if r.status_code == 200:
                data = r.json()
                data["bot_active"] = True
                return data
        except Exception:
            pass

    # 2. Respaldo: leer caché local en disco (.discord_channels.json)
    cache_path = os.path.join(STORAGE_DIR, ".discord_channels.json")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                data["bot_active"] = rec_status["active"]
                return data
        except Exception:
            pass

    return {
        "bot_active": rec_status["active"],
        "connected_channel_id": None,
        "is_recording": False,
        "min_users_required": 2,
        "guilds": [],
        "message": "Inicia el grabador de Discord para consultar los canales de voz en vivo." if not rec_status["active"] else "Conectando con el bot de Discord..."
    }


@app.post("/api/discord/join")
def join_discord_channel(payload: DiscordJoinPayload):
    """Conecta manualmente el bot al canal de voz indicado."""
    rec_status = get_daemons_status()["recorder"]
    if not rec_status["active"]:
        raise HTTPException(
            status_code=400,
            detail="El grabador de Discord está detenido. Inicia el grabador en Hardware antes de conectar el bot."
        )

    try:
        r = requests.post(
            "http://127.0.0.1:5055/join",
            json={"channelId": payload.channel_id},
            timeout=10.0
        )
        data = r.json()
        if r.status_code != 200:
            raise HTTPException(
                status_code=r.status_code,
                detail=data.get("message") or data.get("error") or "Error al conectar al canal"
            )
        return data
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"No se pudo comunicar con el bot de Discord: {e}")


@app.post("/api/discord/leave")
def leave_discord_channel():
    """Desconecta manualmente el bot del canal de voz actual."""
    rec_status = get_daemons_status()["recorder"]
    if not rec_status["active"]:
        return {"success": True, "message": "El grabador de Discord ya está detenido."}

    try:
        r = requests.post("http://127.0.0.1:5055/leave", timeout=5.0)
        data = r.json()
        return data
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"No se pudo comunicar con el bot de Discord: {e}")


@app.post("/api/daemon/watcher/toggle")
def toggle_watcher():
    """Inicia o detiene el proceso vigilante de IA."""
    status = get_daemons_status()["watcher"]
    if status["active"]:
        try:
            p = psutil.Process(status["pid"])
            for child in p.children(recursive=True):
                try:
                    child.terminate()
                except Exception:
                    pass
            p.terminate()
            p.wait(timeout=3)
            for lock_name in [".watcher.pid", "watch.pid"]:
                lock_file = os.path.join(STORAGE_DIR, lock_name)
                if os.path.exists(lock_file):
                    try:
                        os.remove(lock_file)
                    except Exception:
                        pass
            _append_pipeline_log("⏹️ [VIGILANTE] Vigilante de IA continuo pausado.")
            return {"status": "stopped", "message": "Vigilante de IA detenido."}
        except Exception as e:
            return {"status": "error", "message": str(e)}
    else:
        try:
            for lock_name in [".watcher.pid", "watch.pid"]:
                lock_file = os.path.join(STORAGE_DIR, lock_name)
                if os.path.exists(lock_file):
                    try:
                        os.remove(lock_file)
                    except Exception:
                        pass

            logs_dir = os.path.join(STORAGE_DIR, "logs")
            os.makedirs(logs_dir, exist_ok=True)
            log_file = open(os.path.join(logs_dir, "watcher.log"), "a", encoding="utf-8")
            proc = subprocess.Popen(
                [sys.executable, "-u", "main.py", "watch", "--storage-dir", STORAGE_DIR],
                cwd=BASE_DIR,
                stdout=log_file,
                stderr=log_file,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            )
            time.sleep(0.5)
            _append_pipeline_log(f"👀 [VIGILANTE] Vigilante de IA continuo iniciado (PID {proc.pid}).")
            return {"status": "started", "message": f"Vigilante de IA iniciado en segundo plano (PID {proc.pid})."}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))


def _run_batch_process():
    global _background_job_status
    _background_job_status["is_running"] = True
    _background_job_status["current_task"] = "Iniciando pipeline de IA en GPU..."
    _background_job_status["stage"] = "init"
    _background_job_status["session_id"] = None
    _background_job_status["progress_percent"] = 5
    _background_job_status["started_at"] = time.time()
    _background_job_status["error"] = None
    _append_pipeline_log("🚀 [PIPELINE] Iniciando procesamiento por lotes en segundo plano...")

    logs_dir = os.path.join(STORAGE_DIR, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    pipe_log_path = os.path.join(logs_dir, "pipeline.log")

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    try:
        cmd = [sys.executable, "-u", "main.py", "process-all"]
        proc = subprocess.Popen(
            cmd,
            cwd=BASE_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )

        with open(pipe_log_path, "a", encoding="utf-8", errors="replace") as f:
            for line in proc.stdout:
                clean_line = line.strip()
                if clean_line:
                    _append_pipeline_log(clean_line)
                    f.write(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {clean_line}\n")
                    f.flush()

                    m_sid = re.search(r'\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}', clean_line)
                    if m_sid and ("PROCESANDO SESION:" in clean_line or "[1/5]" in clean_line):
                        sid = m_sid.group(0)
                        _background_job_status["session_id"] = sid
                        _background_job_status["stage"] = "init"
                        _background_job_status["current_task"] = f"Validando metadatos de sesión: {sid}"
                        _background_job_status["progress_percent"] = 15
                    elif "[2/5]" in clean_line or "Silero VAD" in clean_line:
                        _background_job_status["stage"] = "vad"
                        _background_job_status["current_task"] = "Detectando intervalos de voz con Silero VAD..."
                        _background_job_status["progress_percent"] = 30
                    elif "[3/5]" in clean_line or "faster-whisper" in clean_line or "Transcribiendo a" in clean_line:
                        _background_job_status["stage"] = "stt"
                        if "Transcribiendo a" in clean_line:
                            user_mention = clean_line.split("Transcribiendo a")[-1].strip()
                            _background_job_status["current_task"] = f"Transcribiendo en CUDA a {user_mention}..."
                        else:
                            _background_job_status["current_task"] = "Transcribiendo audio con faster-whisper en CUDA..."
                        _background_job_status["progress_percent"] = 60
                    elif "[4/5]" in clean_line or "cronol" in clean_line.lower() or "solapamiento" in clean_line.lower():
                        _background_job_status["stage"] = "overlap"
                        _background_job_status["current_task"] = "Calculando dinámicas y solapamientos de habla (Contrato B)..."
                        _background_job_status["progress_percent"] = 75
                    elif "[5/5]" in clean_line or "curando muestras" in clean_line.lower():
                        _background_job_status["stage"] = "curation"
                        _background_job_status["current_task"] = "Curando muestras limpias de voz para clonación TTS..."
                        _background_job_status["progress_percent"] = 85
                    elif "perfil" in clean_line.lower() or "gemini" in clean_line.lower():
                        _background_job_status["stage"] = "profiling"
                        _background_job_status["current_task"] = "Sintetizando perfiles psicológicos con Gemini 2.5 Flash..."
                        _background_job_status["progress_percent"] = 92
                    elif "sqlite" in clean_line.lower() or "sincroniz" in clean_line.lower():
                        _background_job_status["stage"] = "sync"
                        _background_job_status["current_task"] = "Sincronizando base de datos SQLite..."
                        _background_job_status["progress_percent"] = 97
                    elif "COMPLETADA" in clean_line or "exitosamente" in clean_line.lower():
                        _background_job_status["stage"] = "completed"
                        _background_job_status["current_task"] = "¡Sesión procesada y sincronizada exitosamente!"
                        _background_job_status["progress_percent"] = 100

        proc.wait()
        try:
            sync_all(STORAGE_DIR, DB_PATH)
        except Exception:
            pass
        _background_job_status["last_run"] = {
            "success": proc.returncode == 0,
            "exit_code": proc.returncode,
            "finished_at": time.time(),
        }
        if proc.returncode == 0:
            _append_pipeline_log("✅ [PIPELINE] Procesamiento por lotes finalizado exitosamente.")
            _background_job_status["stage"] = "completed"
            _background_job_status["current_task"] = "¡Lote completado con éxito!"
            _background_job_status["progress_percent"] = 100
        else:
            _append_pipeline_log(f"⚠️ [PIPELINE] Finalizó con código de salida {proc.returncode}.")
            _background_job_status["stage"] = "failed"
            _background_job_status["error"] = f"Código de salida: {proc.returncode}"
    except Exception as e:
        _append_pipeline_log(f"🚨 [PIPELINE ERROR] {e}")
        _background_job_status["last_run"] = {
            "success": False,
            "error": str(e),
            "finished_at": time.time(),
        }
        _background_job_status["stage"] = "failed"
        _background_job_status["error"] = str(e)
    finally:
        _background_job_status["is_running"] = False
        _background_job_status["current_task"] = None


@app.post("/api/daemon/process-all")
def trigger_process_all(background_tasks: BackgroundTasks):
    """Dispara el procesamiento en lote en segundo plano de todas las sesiones acumuladas."""
    if _background_job_status["is_running"]:
        return {"status": "busy", "message": "Ya hay un proceso en lote ejecutándose en la GPU."}

    background_tasks.add_task(_run_batch_process)
    return {"status": "accepted", "message": "Procesamiento en lote iniciado en la GPU."}


@app.get("/api/pipeline/logs")
def get_pipeline_logs(tail: int = 150):
    """Retorna las líneas de log más recientes del pipeline y el estado de ejecución."""
    global _recent_pipeline_logs
    if not _recent_pipeline_logs:
        log_path = os.path.join(STORAGE_DIR, "logs", "pipeline.log")
        if os.path.exists(log_path):
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    lines = [l.strip() for l in f.readlines()[-tail:] if l.strip()]
                    for l in lines:
                        _recent_pipeline_logs.append(l)
            except Exception:
                pass

    watcher_live_file = os.path.join(STORAGE_DIR, ".pipeline_status.json")
    if not _background_job_status["is_running"] and os.path.exists(watcher_live_file):
        try:
            with open(watcher_live_file, "r", encoding="utf-8") as wf:
                w_info = json.load(wf)
            if time.time() - w_info.get("timestamp", 0) < 180 and w_info.get("is_running"):
                w_log_path = os.path.join(STORAGE_DIR, "logs", "watcher.log")
                w_logs = []
                if os.path.exists(w_log_path):
                    with open(w_log_path, "r", encoding="utf-8", errors="replace") as wf_log:
                        w_logs = [l.strip() for l in wf_log.readlines()[-tail:] if l.strip()]
                return {
                    "is_running": True,
                    "current_task": w_info.get("current_task"),
                    "session_id": w_info.get("session_id"),
                    "stage": w_info.get("stage"),
                    "progress_percent": w_info.get("progress_percent", 50),
                    "started_at": w_info.get("timestamp"),
                    "last_run": _background_job_status["last_run"],
                    "logs": w_logs if w_logs else logs_list,
                    "count": len(w_logs) if w_logs else len(logs_list),
                    "trigger": "watcher",
                }
        except Exception:
            pass

    logs_list = list(_recent_pipeline_logs)
    if tail and tail > 0:
        logs_list = logs_list[-tail:]

    return {
        "is_running": _background_job_status["is_running"],
        "current_task": _background_job_status["current_task"],
        "session_id": _background_job_status.get("session_id"),
        "stage": _background_job_status.get("stage"),
        "progress_percent": _background_job_status.get("progress_percent", 0),
        "started_at": _background_job_status.get("started_at"),
        "last_run": _background_job_status["last_run"],
        "logs": logs_list,
        "count": len(logs_list),
    }


@app.post("/api/pipeline/logs/clear")
def clear_pipeline_logs():
    """Limpia el búfer en memoria de logs."""
    _recent_pipeline_logs.clear()
    return {"status": "ok", "message": "Logs en memoria limpiados."}


def get_all_profile_paths() -> List[str]:
    """Retorna todas las rutas a archivos de perfil existentes en storage."""
    profiles_dir = os.path.join(STORAGE_DIR, "profiles")
    paths = []
    if not os.path.exists(profiles_dir):
        return paths
    for entry in os.listdir(profiles_dir):
        full_p = os.path.join(profiles_dir, entry)
        if os.path.isdir(full_p) and entry != "avatars":
            sub_pf = os.path.join(full_p, "profile.json")
            if os.path.exists(sub_pf):
                paths.append(sub_pf)
        elif entry.endswith(".json") and not entry.startswith("."):
            paths.append(full_p)
    return paths


def find_profile_path(user_id_or_name: str) -> Optional[str]:
    """Busca el archivo de perfil por ID, username, display_name o apodo."""
    target = user_id_or_name.lower().strip()
    
    # 1. Búsqueda directa por directorio o archivo
    p1 = os.path.join(STORAGE_DIR, "profiles", user_id_or_name, "profile.json")
    if os.path.exists(p1):
        return p1
    p2 = os.path.join(STORAGE_DIR, "profiles", f"{user_id_or_name}.json")
    if os.path.exists(p2):
        return p2

    # 2. Búsqueda en el contenido de cada perfil
    for pf in get_all_profile_paths():
        try:
            with open(pf, "r", encoding="utf-8") as f:
                d = json.load(f)
                uid = str(d.get("user_id", "")).lower()
                uname = str(d.get("username", "")).lower()
                dname = str(d.get("display_name", "") or "").lower()
                nicks = [str(n).lower() for n in d.get("nicknames", [])]
                if target in (uid, uname, dname) or target in nicks:
                    return pf
        except Exception:
            pass
    return None


# ==============================================================================
# 2. Endpoints de Estadísticas Globales y Resumen
# ==============================================================================

@app.get("/api/stats/global")
def get_global_stats():
    """Genera estadísticas consolidadas a partir de la base de datos SQLite."""
    return repo.get_global_stats()


@app.get("/api/stats/social-graph")
def get_social_graph():
    """Retorna la red de interacciones, afinidad y conexiones sociales entre usuarios."""
    return repo.get_social_graph()


# ==============================================================================
# 3. Endpoints de Usuarios, Fichas y Vocabulario
# ==============================================================================

@app.get("/api/users")
def list_users():
    """Lista todos los perfiles de usuario disponibles desde SQLite."""
    return repo.list_users()


@app.get("/api/users/{user_id}")
def get_user_detail(user_id: str):
    """Devuelve la ficha técnica psicológica y sociolingüística completa de un usuario desde SQLite."""
    detail = repo.get_user_detail(user_id)
    if not detail:
        raise HTTPException(status_code=404, detail=f"Usuario {user_id} no encontrado")
    return detail


class UserUpdateRequest(BaseModel):
    display_name: Optional[str] = None
    nicknames: Optional[List[str]] = None
    notes: Optional[List[str]] = None
    role: Optional[str] = None
    humor: Optional[str] = None
    likes: Optional[List[str]] = None
    dislikes: Optional[List[str]] = None


@app.post("/api/users/{user_id}")
def update_user_profile(user_id: str, payload: UserUpdateRequest):
    """Actualiza apodos, notas de contexto, rol, gustos o nombre visible en SQLite y disco."""
    ok = repo.update_user_metadata(
        user_id=user_id,
        display_name=payload.display_name,
        nicknames=payload.nicknames,
        role=payload.role,
        humor=payload.humor,
        likes=payload.likes,
        dislikes=payload.dislikes,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    # Sincronizar archivo en disco si existe
    profile_path = find_profile_path(user_id)
    if profile_path and os.path.exists(profile_path):
        try:
            with open(profile_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if payload.display_name is not None:
                data["display_name"] = payload.display_name.strip()
            if payload.nicknames is not None:
                data["nicknames"] = [n.strip() for n in payload.nicknames if n.strip()]
            if payload.role is not None:
                if "group_role" not in data:
                    data["group_role"] = {}
                data["group_role"]["primary_role"] = payload.role.strip()
            if payload.humor is not None:
                if "communication_style" not in data:
                    data["communication_style"] = {}
                data["communication_style"]["humor_type"] = payload.humor.strip()
            if payload.likes is not None or payload.dislikes is not None:
                if "preferences" not in data or not isinstance(data["preferences"], dict):
                    data["preferences"] = {"likes": [], "dislikes": []}
                from core.profiler.preference_cleaner import clean_preferences_dict
                t_l = payload.likes if payload.likes is not None else data["preferences"].get("likes", [])
                t_d = payload.dislikes if payload.dislikes is not None else data["preferences"].get("dislikes", [])
                cl, cd = clean_preferences_dict(t_l, t_d)
                data["preferences"]["likes"] = cl
                data["preferences"]["dislikes"] = cd
            with open(profile_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    return {"status": "success", "user_id": user_id}


@app.post("/api/users/{user_id}/avatar")
async def upload_user_avatar(user_id: str, file: UploadFile = File(...)):
    """Guarda una foto personalizada para el usuario de manera persistente."""
    os.makedirs(AVATARS_DIR, exist_ok=True)
    target_path = os.path.join(AVATARS_DIR, f"{user_id}.png")

    try:
        content = await file.read()
        with open(target_path, "wb") as f:
            f.write(content)
        return {
            "status": "success",
            "avatar_url": f"/api/users/{user_id}/avatar?t={int(time.time())}",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"No se pudo guardar la imagen: {e}")


@app.get("/api/users/{user_id}/avatar")
def get_user_avatar(user_id: str):
    """Devuelve la imagen de avatar del usuario."""
    avatar_path = os.path.join(AVATARS_DIR, f"{user_id}.png")
    if not os.path.exists(avatar_path):
        raise HTTPException(status_code=404, detail="Avatar no encontrado")
    return FileResponse(avatar_path, media_type="image/png")


# ==============================================================================
# 4. Endpoints de Chat con el Gemelo Digital
# ==============================================================================

class ChatMessageRequest(BaseModel):
    message: str
    backend: Optional[str] = "auto"  # "auto", "gemini", o "llama"
    interlocutor_id: Optional[str] = None  # Quién le escribe al gemelo (ID o username)


def _load_profile(path: str) -> UserProfile:
    with open(path, "r", encoding="utf-8") as f:
        return UserProfile.model_validate_json(f.read())


@app.post("/api/chat/{user_id}")
def send_chat_message(user_id: str, payload: ChatMessageRequest):
    """Envía un mensaje al Gemelo Digital del amigo y devuelve su respuesta conversacional limpia."""
    global _chat_sessions

    # Cargar perfil
    profile_path = find_profile_path(user_id)
    if not profile_path or not os.path.exists(profile_path):
        raise HTTPException(status_code=404, detail="Perfil de usuario no encontrado")

    try:
        profile = _load_profile(profile_path)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error validando perfil: {e}")

    interlocutor = None
    if payload.interlocutor_id:
        interlocutor_path = find_profile_path(payload.interlocutor_id)
        if interlocutor_path and os.path.exists(interlocutor_path):
            try:
                interlocutor = _load_profile(interlocutor_path)
            except Exception:
                interlocutor = None

    session_key = f"{user_id}_{payload.backend}_{payload.interlocutor_id or ''}"
    profile_mtime = os.path.getmtime(profile_path)
    existing = _chat_sessions.get(session_key)
    # Si el perfil se actualizó desde que arrancó la charla, recompilar el gemelo conservando el historial
    if existing is None or getattr(existing, "profile_mtime", None) != profile_mtime:
        chat = DigitalTwinChat(
            profile=profile,
            base_storage_dir=STORAGE_DIR,
            backend=payload.backend,
            interlocutor=interlocutor,
        )
        chat.profile_mtime = profile_mtime
        if existing is not None:
            chat.history = existing.history
        _chat_sessions[session_key] = chat

    chat = _chat_sessions[session_key]
    reply = chat.send_message(payload.message)

    return {
        "user_id": user_id,
        "reply": reply,
        "response": reply,
        "model_used": getattr(chat, "backend_used", payload.backend),
        "history": chat.history,
    }


@app.post("/api/chat/{user_id}/clear")
def clear_chat_history(user_id: str):
    """Reinicia la conversación con el gemelo digital."""
    global _chat_sessions
    keys_to_delete = [k for k in _chat_sessions.keys() if k.startswith(f"{user_id}_")]
    for k in keys_to_delete:
        del _chat_sessions[k]
    return {"status": "cleared", "user_id": user_id}


# ==============================================================================
# 5. Endpoint de Síntesis de Voz (TTS)
# ==============================================================================

class TTSRequest(BaseModel):
    text: str


@app.post("/api/tts/{user_id}")
def synthesize_speech(user_id: str, payload: TTSRequest):
    """Sintetiza una frase con la voz clonada del amigo usando VoiceStudio o F5-TTS."""
    clean_text = (payload.text or "").strip()
    if not clean_text:
        raise HTTPException(status_code=400, detail="El texto a sintetizar no puede estar vacío.")

    cloner = get_voice_cloner()
    output_dir = os.path.join(STORAGE_DIR, "twin_outputs", user_id)
    os.makedirs(output_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    out_path = os.path.join(output_dir, f"gui_reply_{ts}.wav")

    try:
        wav_file = cloner.clone_for_user(
            user_id=user_id,
            target_text=clean_text,
            base_storage_dir=STORAGE_DIR,
            output_path=out_path,
        )
        return FileResponse(wav_file, media_type="audio/wav")
    except Exception as e:
        logger.error(f"Error en síntesis TTS para usuario {user_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error en síntesis TTS: {e}")


if __name__ == "__main__":
    import uvicorn
    try:
        uvicorn.run(app, host="127.0.0.1", port=8000, log_level="info")
    except OSError as e:
        if getattr(e, "winerror", None) == 10048 or "10048" in str(e):
            logger.critical("Puerto 8000 en uso por otro proceso o socket retenido por el sistema.")
        else:
            logger.critical(f"Error de socket al iniciar servidor: {e}")
        sys.exit(1)
    except Exception as e:
        logger.critical(f"Error inesperado al iniciar servidor: {e}")
        sys.exit(1)
